"""Tests for relay prompt generation, JSON extraction/repair, and tool result formatting."""

import json
import os
import re
from pathlib import Path

from win_gemini_cli.models import ExecutionContext, ToolCall, ToolCallOutcome

from win_gemini_cli.protocol import (
    BOOTSTRAP_HEADER,
    MAX_SINGLE_TOOL_CHARS,
    MAX_TEXT_ATTACH_BYTES,
    MAX_TOTAL_RESULT_CHARS,
    PROMPT_TOOLS,
    PROTOCOL_VERSION,
    RECONNECT_HEADER,
    SESSION_CHANGE_HEADER,
    TOOL_ALIASES,
    TOOL_RESULT_HEADER,
    USER_TASK_HEADER,
    _is_outbound_relay_text,
    build_bootstrap_prompt,
    is_relay_prompt,
    format_parse_error,
    format_session_change,
    format_tool_results,
    parse_relay_message,
    prepare_tool_results,
    prune_overflow_files,
)
from win_gemini_cli.tools import get_all_tools, get_tool_map


def _ctx(tmp_path: Path) -> ExecutionContext:
    return ExecutionContext(
        cwd=tmp_path,
        captures_dir=tmp_path / ".relay_captures",
        session_dir=tmp_path / ".relay_logs",
    )


def test_parse_fenced_json_inside_prose():
    reply = """Sure, let me inspect that folder first.

```json
{
  "protocol": "chatcode-relay/v1",
  "thought": "Listing workspace files",
  "tool_calls": [
    {"id": "c1", "tool": "fs_list", "args": {"path": "C:/Users/Admin"}}
  ]
}
```

Waiting for results."""
    parsed = parse_relay_message(reply)
    assert parsed.kind == "tool_calls"
    assert parsed.thought == "Listing workspace files"
    assert len(parsed.tool_calls) == 1
    assert parsed.tool_calls[0].id == "c1"
    assert parsed.tool_calls[0].tool == "fs_list"
    assert parsed.tool_calls[0].args == {"path": "C:/Users/Admin"}


def test_parse_raw_json_copy_code_and_aliases():
    raw = '{"tool_calls": [{"name": "win_system_info"}, {"name": "fs_read", "arguments": {"path": "README.md"}}]}'
    parsed = parse_relay_message(raw)
    assert parsed.kind == "tool_calls"
    assert len(parsed.tool_calls) == 2
    assert parsed.tool_calls[0].id == "call_1"
    assert parsed.tool_calls[0].tool == "win_system_info"
    assert parsed.tool_calls[0].args == {}
    assert parsed.tool_calls[1].id == "call_2"
    assert parsed.tool_calls[1].args == {"path": "README.md"}


def test_parse_repairs_unescaped_windows_backslashes_and_trailing_commas():
    raw = """```json
{
  "protocol": "chatcode-relay/v1",
  "tool_calls": [
    {"id": "c1", "tool": "fs_list", "args": {"path": "C:\\Users\\Admin\\Desktop",},},
  ],
}
```"""
    # Force single-backslash case like C:\Users\Admin\Desktop
    raw = raw.replace("\\\\", "\\")
    parsed = parse_relay_message(raw)
    assert parsed.kind == "tool_calls"
    assert parsed.tool_calls[0].args["path"] == r"C:\Users\Admin\Desktop"
    assert parsed.warnings


def test_parse_final_answer_and_plain_text_ignored():
    fin = parse_relay_message('{"protocol": "chatcode-relay/v1", "final_answer": "All done!"}')
    assert fin.kind == "final_answer"
    assert fin.final_answer == "All done!"

    plain = parse_relay_message("Here is a random sentence copied from a webpage.")
    assert plain.kind == "ignored"


def test_parse_error_for_broken_relay_json():
    broken = '```json\n{"protocol": "chatcode-relay/v1", "tool_calls": [ broken }\n```'
    parsed = parse_relay_message(broken)
    assert parsed.kind == "parse_error"
    assert parsed.error is not None


def test_bootstrap_is_short_and_its_tools_and_example_are_real(tmp_path: Path):
    tools = get_tool_map()
    prompt = build_bootstrap_prompt(list(tools.values()), _ctx(tmp_path), task="  ")
    assert prompt.endswith("Ask the user what they would like to do.")
    assert len(prompt) < 2000  # the chatbot knows PowerShell: the prompt only says how to reach it
    listed = [line for line in prompt.splitlines() if line.startswith("- ") and "(" in line.split(":")[0]]
    assert len(listed) == len(PROMPT_TOOLS)
    for name, args, _ in PROMPT_TOOLS:
        # Each tool shown is one of chatcode's, by its name or an alias, with arguments it takes.
        spec = tools[TOOL_ALIASES.get(name, name)]
        assert all(arg in spec.parameters for arg in filter(None, args.split(", "))), name

    for message in (prompt, format_parse_error("missing comma")):
        example = message.split("```json\n", 1)[1].split("\n```", 1)[0]
        assert json.loads(example)["protocol"] == PROTOCOL_VERSION
        parsed = parse_relay_message(example)
        assert parsed.tool_calls == [ToolCall(id="call_1", tool="win_powershell", args={"command": "Get-ChildItem"})]


def test_testing_adds_one_compact_workflow_and_one_signature_per_tool(tmp_path: Path):
    tools = get_tool_map()
    ctx = _ctx(tmp_path)
    ordinary = build_bootstrap_prompt(list(tools.values()), ctx, task="Verify checkout")
    ctx.test_loop = True
    testing = build_bootstrap_prompt(list(tools.values()), ctx, task="Verify checkout")
    # Compare with the same task and folder so their lengths don't affect the budget.
    assert 0 < len(testing) - len(ordinary) < 1000
    assert testing.count("final_answer") == 1 and "final_answer" not in ordinary
    assert tools["playwright_test"].parameters["steps"] in testing
    signatures = [line[2:].split(")", 1)[0] for line in testing.splitlines() if line.startswith("- ") and "(" in line]
    names = []
    for signature in signatures:
        name, args = signature.split("(", 1)
        names.append(name)
        spec = tools[TOOL_ALIASES.get(name, name)]
        assert all(arg in spec.parameters for arg in filter(None, args.split(", ")))
    assert len(names) == len(set(names))
    for name in ("test_app_start", "test_app_status", "test_app_stop", "playwright_test"):
        assert name in names and name not in ordinary
    for name in ("win_input", "win_ui", "win_windows_list"):
        assert name in names and name in ordinary


def test_outbound_messages_are_never_retriggered(tmp_path: Path):
    ctx = _ctx(tmp_path)
    bootstrap = build_bootstrap_prompt(get_all_tools(), ctx, task="Check disk space")
    assert bootstrap.endswith("## Task\nCheck disk space")
    assert parse_relay_message(bootstrap).kind == "ignored"

    followup = f'{USER_TASK_HEADER}\nExplain this example: {{"tool_calls": [{{"tool": "fs_list"}}]}}'
    assert parse_relay_message(followup).kind == "ignored"

    outcomes = [
        ToolCallOutcome(
            call=ToolCall(id="c1", tool="fs_list", args={}),
            status="ok",
            duration_ms=12,
            output="DIR foo\nFILE bar.txt",
            artifacts=[str(tmp_path / "screen.png")],
        )
    ]
    res_block = format_tool_results(outcomes, ctx)
    assert PROTOCOL_VERSION in res_block
    assert "Saved Artifacts" in res_block
    assert parse_relay_message(res_block).kind == "ignored"

    err_block = format_parse_error("bad json")
    assert parse_relay_message(err_block).kind == "ignored"


def test_the_session_tag_travels_in_the_prompt_results_and_tool_calls(tmp_path: Path):
    ctx = _ctx(tmp_path)
    ctx.session_tag = "repo-3f9a"
    prompt = build_bootstrap_prompt(get_all_tools(), ctx)
    assert '- Keep `"session": "repo-3f9a"` in every block.' in prompt
    for message in (prompt, format_parse_error("missing comma", "repo-3f9a")):
        example = message.split("```json\n", 1)[1].split("\n```", 1)[0]
        parsed = parse_relay_message(example)
        assert parsed.kind == "tool_calls" and parsed.session == "repo-3f9a"

    outcome = ToolCallOutcome(call=ToolCall(id="c1", tool="fs_list"), status="ok", duration_ms=1, output="x")
    assert "| session: repo-3f9a |" in format_tool_results([outcome], ctx)

    # Without a tag (--print-prompt from an old build, or a test), nothing mentions sessions.
    ctx.session_tag = None
    assert '"session"' not in build_bootstrap_prompt(get_all_tools(), ctx)
    assert "| session:" not in format_tool_results([outcome], ctx)


def test_a_linked_chat_is_told_it_works_with_this_terminal_now(tmp_path: Path):
    ctx = _ctx(tmp_path)
    ctx.session_tag = "repo-3f9a"
    relink = build_bootstrap_prompt(get_all_tools(), ctx, task="Carry on", relink=True)
    first, second = relink.splitlines()[:2]
    assert first == RECONNECT_HEADER and second.startswith("This conversation is now linked to chatcode")
    assert "such as another session tag, follow these instructions" in second
    assert '- Keep `"session": "repo-3f9a"` in every block.' in relink and relink.endswith("## Task\nCarry on")
    assert BOOTSTRAP_HEADER not in relink

    change = format_session_change(ctx)
    assert change.startswith(f"{SESSION_CHANGE_HEADER}\nThis conversation now works with the chatcode terminal in the "
                             f"folder `{tmp_path.as_posix()}`.")
    example = change.split("```json\n", 1)[1].split("\n```", 1)[0]
    assert parse_relay_message(example).session == "repo-3f9a"

    # chatcode's own messages: never run, also when the clipboard watch sees them.
    for message in (relink, change):
        assert is_relay_prompt(message) and _is_outbound_relay_text(message)
        assert parse_relay_message(message).kind == "ignored"


def test_parser_reads_the_session_tag_of_each_reply_kind():
    calls = '{"protocol": "chatcode-relay/v1", "session": " repo-3f9a ", "tool_calls": [{"tool": "fs_list"}]}'
    assert parse_relay_message(calls).session == "repo-3f9a"
    answer = '{"protocol": "chatcode-relay/v1", "session": "repo-3f9a", "final_answer": "Done."}'
    assert parse_relay_message(answer).session == "repo-3f9a"
    bad = '{"protocol": "chatcode-relay/v1", "session": "repo-3f9a", "tool_calls": "fs_list"}'
    assert parse_relay_message(bad).kind == "parse_error" and parse_relay_message(bad).session == "repo-3f9a"
    for odd in ('""', "42", "null", '["repo-3f9a"]'):
        untagged = f'{{"session": {odd}, "tool_calls": [{{"tool": "fs_list"}}]}}'
        assert parse_relay_message(untagged).session is None


def test_messages_carry_the_chatcode_name_and_the_old_gemini_name_is_still_read(tmp_path):
    prompt = build_bootstrap_prompt(get_all_tools(), _ctx(tmp_path))
    assert prompt.startswith("# CHATCODE RELAY BOOTSTRAP (v1)") and PROTOCOL_VERSION == "chatcode-relay/v1"
    assert "gemini" not in prompt.lower()
    # A chat started before the rename still writes the old name, and its messages are still chatcode's own.
    old_call = '{"protocol": "win-gemini-relay/v1", "tool_calls": [{"id": "c1", "tool": "fs_list", "args": {}}]}'
    parsed = parse_relay_message(old_call)
    assert parsed.kind == "tool_calls" and parsed.tool_calls[0].tool == "fs_list"
    for text in ("# WIN-GEMINI-RELAY BOOTSTRAP (v1)\nYou can call tools.", "[WINDOWS TOOL RESULT | win-gemini-relay/v1]\n...",
                 "[WINDOWS TOOL RESULT | chatcode-relay/v1]\n...", prompt):
        assert is_relay_prompt(text) and _is_outbound_relay_text(text)
    assert _is_outbound_relay_text("[USER TASK | win-gemini-relay/v1]\ncwd: `D:/x`\n\nList the files.")
    assert not is_relay_prompt("Here are the files you asked for.")


def _calls(text: str, **kwargs) -> list[tuple[str, str, dict]]:
    parsed = parse_relay_message(text, **kwargs)
    assert parsed.kind == "tool_calls", parsed
    return [(call.id, call.tool, call.args) for call in parsed.tool_calls]


def test_parser_reads_the_tool_and_argument_names_chatbots_use():
    reply = r'''```json
{"tool_calls": [
  {"tool": "shell", "args": {"cmd": "git status"}},
  {"name": "functions.read_file", "arguments": "{\"file_path\": \"README.md\", \"start\": 3}"},
  {"type": "function", "function": {"name": "str_replace", "arguments": {"path": "a.py", "old_string": "x", "new_string": "y"}}},
  {"tool": "PowerShell", "command": "Get-ChildItem"},
  {"tool": "run", "args": "npm test"},
  {"tool": "fs_edit", "args": {"path": "b.py", "old_text": "keep", "old_string": "also given"}}
]}
```'''
    assert _calls(reply) == [
        ("call_1", "win_powershell", {"command": "git status"}),
        ("call_2", "fs_read", {"path": "README.md", "start_line": 3}),
        ("call_3", "fs_edit", {"path": "a.py", "old_text": "x", "new_text": "y"}),
        ("call_4", "win_powershell", {"command": "Get-ChildItem"}),
        ("call_5", "win_powershell", {"command": "npm test"}),
        # Both names given: chatcode's own counts, and the other is passed on as it is.
        ("call_6", "fs_edit", {"path": "b.py", "old_text": "keep", "old_string": "also given"}),
    ]


def test_calls_without_the_relay_wrapper_count_in_code_blocks_only():
    assert _calls('```json\n{"tool": "shell", "args": {"command": "dir"}}\n```') == [
        ("call_1", "win_powershell", {"command": "dir"})]
    assert _calls('Here:\n```\n[{"tool": "fs_read", "args": {"path": "a.txt"}}, {"tool": "git_status"}]\n```') == [
        ("call_1", "fs_read", {"path": "a.txt"}), ("call_2", "git_status", {})]
    assert _calls('{"tool": "shell", "args": {"command": "dir"}}')  # a code block copied on its own
    # JSON in prose may be an example, and JSON that names no tool of chatcode's is something else.
    assert parse_relay_message('For example, {"tool": "shell", "args": {"command": "dir"}} lists it.').kind == "ignored"
    assert parse_relay_message('```json\n{"name": "my-app", "version": "1.0.0"}\n```').kind == "ignored"
    assert parse_relay_message('```json\n[{"name": "Ada"}, {"name": "Linus"}]\n```').kind == "ignored"


def test_the_calls_of_several_code_blocks_in_one_answer_run_together():
    reply = ('First the status:\n```json\n{"protocol": "chatcode-relay/v1", "session": "s-1", "tool_calls": '
             '[{"tool": "shell", "args": {"command": "git status"}}]}\n```\nThen the file:\n```json\n'
             '{"tool_calls": [{"tool": "fs_read", "args": {"path": "a.txt"}}, {"tool": "shell", "args": {"command": "git status"}}]}\n```')
    parsed = parse_relay_message(reply)
    assert parsed.session == "s-1"
    # Each call once, and each with an id of its own.
    assert _calls(reply) == [("call_1", "win_powershell", {"command": "git status"}), ("call_2", "fs_read", {"path": "a.txt"})]


def test_parser_repairs_json_as_chat_pages_and_models_mangle_it():
    # A non-breaking space from a rendered page, a comment, Python's True and a line break inside a string.
    mangled = ('```json\n{\u00a0"tool_calls": [ // write it\n {"tool": "fs_write", "args": {"path": "a.txt", '
               '"content": "line 1\nline 2", "overwrite": True}}]}\n```')
    assert _calls(mangled) == [("call_1", "fs_write", {"path": "a.txt", "content": "line 1\nline 2", "overwrite": True})]
    assert parse_relay_message(mangled).warnings
    # Curly quotes, as a page may show them; but those inside a string stay.
    assert _calls('{\u201ctool_calls\u201d: [{\u201ctool\u201d: \u201cshell\u201d, \u201cargs\u201d: {\u201ccommand\u201d: \u201cdir\u201d}}]}') == [
        ("call_1", "win_powershell", {"command": "dir"})]
    quoted = '{"tool_calls": [{"tool": "fs_write", "args": {"path": "a.txt", "content": "He said \u201chi\u201d",},}]}'
    assert _calls(quoted)[0][2]["content"] == "He said \u201chi\u201d"
    # A URL is not a comment.
    assert _calls('{"tool_calls": [{"tool": "web_fetch", "args": {"url": "http://localhost:3000/x"}}]}')[0][2] == {
        "url": "http://localhost:3000/x"}


def test_copied_text_with_non_ascii_words_outside_strings_does_not_crash():
    # Braces in copied code or prose, with a non-ASCII letter outside any JSON string, once crashed the repair.
    for text in ("{\n  'ﬁ': 'fi'\n}", "see {\n  été: 1 }", "$m = @{ Größe = 1 }",
                 "```json\n{\n  имя: 1\n}\n```"):
        assert parse_relay_message(text).kind in ("ignored", "parse_error")
    # Python literals are still repaired next to a non-ASCII word.
    reply = '{"tool_calls": [{"tool": "fs_write", "args": {"path": "é.txt", "content": "x", "overwrite": True}}]}'
    assert _calls(reply) == [("call_1", "fs_write", {"path": "é.txt", "content": "x", "overwrite": True})]


def test_a_reply_that_quotes_a_chatcode_header_still_runs_its_calls():
    reply = ('Thanks for the [WINDOWS TOOL RESULT | chatcode-relay/v1] message. Next:\n'
             '```json\n{"tool_calls": [{"tool": "shell", "args": {"command": "dir"}}]}\n```')
    assert _calls(reply) == [("call_1", "win_powershell", {"command": "dir"})]
    # chatcode's own messages start with their header, and are never run from the clipboard...
    own = f"{TOOL_RESULT_HEADER}\n{reply}"
    assert parse_relay_message(own).kind == "ignored"
    # ...but an answer read from the chat page is the chat's, whatever it quotes.
    assert _calls(own, from_chat=True)


def _extract_overflow_path(formatted: str) -> Path:
    match = re.search(r"Full output saved to `([^`]+\.txt)`", formatted)
    assert match is not None, f"Expected overflow file path in:\n{formatted[-500:]}"
    return Path(match.group(1))


def test_oversized_single_tool_output_spills_full_text_to_session_dir(tmp_path: Path):
    ctx = _ctx(tmp_path)
    lines = [f"line {i:04d}: {'x' * 70}" for i in range(400)]
    full_output = "\n".join(lines) + "\n"
    assert len(full_output) > MAX_SINGLE_TOOL_CHARS

    outcome = ToolCallOutcome(
        call=ToolCall(id="call_7", tool="win_powershell", args={"command": "Get-Content big.log"}),
        status="ok",
        duration_ms=42,
        output=full_output,
    )
    formatted = format_tool_results([outcome], ctx)

    assert len(formatted) <= MAX_TOTAL_RESULT_CHARS
    assert "[OUTPUT OVERFLOW:" in formatted
    assert all(tool in formatted for tool in ("fs_read", "fs_search"))
    assert "line 0000:" in formatted and "line 0399:" in formatted
    assert "line 0010:" not in formatted and len(formatted) < 1400
    assert parse_relay_message(formatted).kind == "ignored"

    spill_path = _extract_overflow_path(formatted)
    assert spill_path.parent == ctx.session_dir
    assert spill_path.name.startswith("tool_output_call_7_win_powershell_")
    assert spill_path.suffix == ".txt"
    assert spill_path.read_text(encoding="utf-8") == full_output


def test_batch_total_overflow_spills_combined_results_and_closes_fence(tmp_path: Path):
    ctx = _ctx(tmp_path)
    # The first call overflows individually and the whole batch also exceeds MAX_TOTAL_RESULT_CHARS.
    outcomes = [
        ToolCallOutcome(
            call=ToolCall(id=f"c{i}", tool="fs_read", args={}),
            status="ok",
            duration_ms=5,
            output=f"chunk-{i}-" + ("a" * 2300),
        )
        for i in range(1, 15)
    ]
    outcomes[0].output = ("é" * 8000) + "\r\nmissing from preview\n" + ("z" * 8000)
    formatted, attachment = prepare_tool_results(outcomes, ctx, attachment_budget=MAX_TEXT_ATTACH_BYTES)

    assert len(formatted) <= MAX_TOTAL_RESULT_CHARS
    assert formatted.count("[OUTPUT OVERFLOW:") == 1
    assert formatted.count("```") % 2 == 0
    assert all(f"### {item.call.id}:" in formatted for item in outcomes)
    spill_path = _extract_overflow_path(formatted)
    assert attachment == spill_path and list(ctx.session_dir.glob("*.txt")) == [attachment]
    assert spill_path.parent == ctx.session_dir
    assert spill_path.name.startswith("tool_results_")
    spilled_text = spill_path.read_bytes().decode("utf-8")
    assert all(item.output in spilled_text for item in outcomes)
    assert "missing from preview" not in formatted
    assert "[OUTPUT OVERFLOW:" not in spilled_text


def test_batch_crossing_only_the_total_limit_attaches_one_file(tmp_path):
    ctx = _ctx(tmp_path)
    calls = [ToolCallOutcome(ToolCall(f"c{i}", "shell"), "ok", 1, str(i) + "x" * 2350) for i in range(12)]
    inline, attachment = prepare_tool_results(calls[:-1], ctx, attachment_budget=MAX_TEXT_ATTACH_BYTES)
    assert attachment is None and calls[0].output in inline
    assert not list(ctx.session_dir.glob("*.txt"))

    preview, attachment = prepare_tool_results(calls, ctx, attachment_budget=MAX_TEXT_ATTACH_BYTES)
    assert attachment == _extract_overflow_path(preview)
    assert list(ctx.session_dir.glob("*.txt")) == [attachment]
    saved = attachment.read_text(encoding="utf-8")
    assert all(call.output in saved for call in calls)
    assert calls[0].output not in preview


def test_overflow_falls_back_to_temp_dir_when_session_dir_unwritable(tmp_path: Path):
    blocker = tmp_path / "not_a_directory"
    blocker.write_text("file blocking mkdir", encoding="utf-8")
    ctx = ExecutionContext(cwd=tmp_path, captures_dir=tmp_path / "caps", session_dir=blocker)

    full_output = "Z" * (MAX_SINGLE_TOOL_CHARS + 500)
    outcome = ToolCallOutcome(
        call=ToolCall(id="c1", tool="fs_search", args={}),
        status="ok",
        duration_ms=10,
        output=full_output,
    )
    formatted = format_tool_results([outcome], ctx)
    spill_path = _extract_overflow_path(formatted)
    try:
        assert spill_path.exists()
        assert spill_path.parent.name == "chatcode_overflow"
        assert spill_path.read_text(encoding="utf-8") == full_output
    finally:
        spill_path.unlink(missing_ok=True)


def test_overflow_degrades_gracefully_if_all_writes_fail(tmp_path: Path, monkeypatch):
    import win_gemini_cli.protocol as proto

    monkeypatch.setattr(proto, "_write_overflow_text", lambda *a, **kw: None)
    ctx = _ctx(tmp_path)
    full_output = "Q" * (MAX_SINGLE_TOOL_CHARS + 500)
    outcome = ToolCallOutcome(
        call=ToolCall(id="c1", tool="win_powershell", args={}),
        status="ok",
        duration_ms=10,
        output=full_output,
    )
    formatted = format_tool_results([outcome], ctx)
    assert len(formatted) <= MAX_TOTAL_RESULT_CHARS
    assert "[TRUNCATED:" in formatted
    assert "file_attach" not in formatted


def test_automatic_spill_attachment_respects_byte_limit_and_text_validation(tmp_path, monkeypatch):
    import win_gemini_cli.protocol as proto

    ctx = _ctx(tmp_path)
    content = "é" * (MAX_SINGLE_TOOL_CHARS + 1)
    size = len(content.encode("utf-8"))
    outcome = ToolCallOutcome(ToolCall("c1", "shell"), "ok", 1, content)
    monkeypatch.setattr(proto, "MAX_TEXT_ATTACH_BYTES", size)
    formatted, attachment = prepare_tool_results([outcome], ctx, attachment_budget=size)
    assert attachment == _extract_overflow_path(formatted)
    for ineligible in (content + "é", content[:-1] + "\x00"):
        outcome.output = ineligible
        formatted, attachment = prepare_tool_results([outcome], ctx, attachment_budget=size + 10)
        assert attachment is None and "fs_read" in formatted and "fs_search" in formatted
        assert "\x00" not in formatted
        assert _extract_overflow_path(formatted).read_bytes() == ineligible.encode("utf-8")


def test_prune_overflow_files_removes_expired_and_excess_but_keeps_jsonl(tmp_path: Path):
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()

    now = 1_800_000_000.0
    keep_jsonl = logs_dir / "relay_20261201_100000.jsonl"
    keep_jsonl.write_text('{"event":"keep"}\n', encoding="utf-8")
    os.utime(keep_jsonl, (now - 30 * 86400, now - 30 * 86400))

    unrelated = logs_dir / "notes.txt"
    unrelated.write_text("do not touch", encoding="utf-8")
    os.utime(unrelated, (now - 30 * 86400, now - 30 * 86400))

    expired = logs_dir / "tool_output_c1_fs_read_20261201_100000_aaaaaaaa.txt"
    expired.write_text("old", encoding="utf-8")
    os.utime(expired, (now - 8 * 86400, now - 8 * 86400))

    older_recent = logs_dir / "tool_results_20261210_100000_bbbbbbbb.txt"
    older_recent.write_text("x" * 60, encoding="utf-8")
    os.utime(older_recent, (now - 120, now - 120))

    newest_recent = logs_dir / "tool_output_c2_shell_20261210_100100_cccccccc.txt"
    newest_recent.write_text("y" * 60, encoding="utf-8")
    os.utime(newest_recent, (now - 10, now - 10))

    deleted = prune_overflow_files(
        logs_dir,
        max_age_seconds=7 * 86400,
        max_files=5,
        max_bytes=100,
        include_temp_dir=False,
        now=now,
    )

    assert deleted == 2
    assert not expired.exists()
    assert not older_recent.exists()
    assert newest_recent.exists()
    assert keep_jsonl.exists()
    assert unrelated.exists()


def test_overflow_write_automatically_prunes_old_spill_files(tmp_path: Path):
    ctx = _ctx(tmp_path)
    ctx.session_dir.mkdir(parents=True, exist_ok=True)

    stale = ctx.session_dir / "tool_output_old_fs_read_20200101_000000_deadbeef.txt"
    stale.write_text("stale spill", encoding="utf-8")
    os.utime(stale, (1_500_000_000.0, 1_500_000_000.0))

    outcome = ToolCallOutcome(
        call=ToolCall(id="c1", tool="fs_read", args={}),
        status="ok",
        duration_ms=5,
        output="M" * (MAX_SINGLE_TOOL_CHARS + 200),
    )
    format_tool_results([outcome], ctx)

    assert not stale.exists()


def test_overflow_head_and_tail_slicing_preserves_full_spill(tmp_path: Path):
    ctx = _ctx(tmp_path)
    head_marker = "HEAD_START_MARKER_12345"
    tail_marker = "TAIL_END_MARKER_98765"
    content = f"{head_marker}\n" + ("middle-line-data\n" * 2500) + f"{tail_marker}\n"
    outcome = ToolCallOutcome(
        call=ToolCall(id="c1", tool="shell", args={}),
        status="ok",
        duration_ms=12,
        output=content,
    )

    formatted = format_tool_results([outcome], ctx)
    assert len(formatted) <= MAX_TOTAL_RESULT_CHARS
    assert head_marker in formatted
    assert tail_marker in formatted
    assert "omitted via head+tail" in formatted

    match = re.search(r"Full output saved to `([^`]+)`", formatted)
    assert match is not None
    spill_path = Path(match.group(1))
    assert spill_path.is_file()
    assert spill_path.read_text(encoding="utf-8") == content
