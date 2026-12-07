"""Tests for relay prompt generation, JSON extraction/repair, and tool result formatting."""

import json
from pathlib import Path

from win_gemini_cli.models import ExecutionContext, ToolCall, ToolCallOutcome
from win_gemini_cli.protocol import (
    PROTOCOL_VERSION,
    USER_TASK_HEADER,
    _is_outbound_relay_text,
    build_bootstrap_prompt,
    is_relay_prompt,
    format_parse_error,
    format_tool_results,
    parse_relay_message,
)
from win_gemini_cli.tools import get_all_tools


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


def test_bootstrap_without_task_lists_tools_and_has_a_valid_example(tmp_path: Path):
    tools = get_all_tools()
    prompt = build_bootstrap_prompt(tools, _ctx(tmp_path), task="  ")
    assert prompt.endswith("Ask the user what they would like to do.")
    assert "Gemini Neon" not in prompt
    for spec in tools:
        entry = next(line for line in prompt.splitlines() if line.startswith(f"- `{spec.name}("))
        assert f"[{spec.risk.value}]" in entry
        assert all(f"{param}: " in entry for param in spec.parameters)

    for message in (prompt, format_parse_error("missing comma")):
        example = message.split("```json\n", 1)[1].split("\n```", 1)[0]
        assert json.loads(example)["protocol"] == PROTOCOL_VERSION
        parsed = parse_relay_message(example)
        assert parsed.tool_calls == [ToolCall(id="call_1", tool="fs_list", args={"path": "."})]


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
    assert 'Keep `"session": "repo-3f9a"` in every block.' in prompt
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
