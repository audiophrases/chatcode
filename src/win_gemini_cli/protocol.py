"""Relay prompt generation, inbound JSON extraction/repair, and tool result formatting."""

from __future__ import annotations

import json
import re
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from .overview import folder_overview
from .models import (
    ExecutionContext,
    ParsedRelayMessage,
    ToolCall,
    ToolCallOutcome,
    ToolSpec,
)

PROTOCOL_VERSION = "chatcode-relay/v1"
# The name from when chatcode worked only with Gemini. A chat started then still writes it, so it is still read.
LEGACY_PROTOCOL_VERSION = "win-gemini-relay/v1"
PROTOCOL_NAMES = (PROTOCOL_VERSION, LEGACY_PROTOCOL_VERSION)
BOOTSTRAP_HEADER = "# CHATCODE RELAY BOOTSTRAP (v1)"
USER_TASK_HEADER = f"[USER TASK | {PROTOCOL_VERSION}]"
TOOL_RESULT_HEADER = f"[WINDOWS TOOL RESULT | {PROTOCOL_VERSION}]"
PARSE_ERROR_HEADER = f"[RELAY PARSE ERROR | {PROTOCOL_VERSION}]"
BROWSER_ELEMENT_HEADER = f"[BROWSER ELEMENT | {PROTOCOL_VERSION}]"
# The startup prompt for a conversation the user linked to chatcode, sent with their next message, and the note that
# asks a chat set up for another session to use this terminal's tag.
RECONNECT_HEADER = f"[CHATCODE RECONNECT | {PROTOCOL_VERSION}]"
SESSION_CHANGE_HEADER = f"[SESSION CHANGE | {PROTOCOL_VERSION}]"
# Any message chatcode sends, under either name.
_RELAY_PROMPT_RE = re.compile(
    r"(?:CHATCODE RELAY|WIN-GEMINI-RELAY) BOOTSTRAP"
    r"|\[(?:WINDOWS TOOL RESULT|RELAY PARSE ERROR|BROWSER ELEMENT|CHATCODE RECONNECT|SESSION CHANGE)"
    r" \| (?:chatcode|win-gemini)-relay/v1\]"
)
# One of those messages itself, as chatcode copies it: its header comes first.
_OWN_MESSAGE_RE = re.compile(r"\s*(?:#\s*)?(?:" + _RELAY_PROMPT_RE.pattern + ")")
_USER_TASK_RE = re.compile(r"\s*\[USER TASK \| (?:chatcode|win-gemini)-relay/v1\]")


def is_relay_prompt(text: str) -> bool:
    """Whether ``text`` contains a message chatcode sends to the chat: the startup prompt, a tool result and so on."""
    return bool(_RELAY_PROMPT_RE.search(text))



def _tool_call_example(session: str | None = None) -> str:
    """A complete tool-call block, carrying this terminal's session tag when it has one."""
    payload: dict[str, Any] = {"protocol": PROTOCOL_VERSION}
    if session:
        payload["session"] = session
    payload["tool_calls"] = [{"tool": "shell", "args": {"command": "Get-ChildItem"}}]
    return "```json\n" + json.dumps(payload) + "\n```"


# The tools the startup prompt shows, with the arguments worth knowing. A chatbot already knows PowerShell, so `shell`
# does most of the work; the others do what a shell does badly (edits the user can review) or cannot do (seeing
# the screen, pages open in Chrome). Every tool still runs when a chat asks for it by name.
PROMPT_TOOLS: tuple[tuple[str, str, str], ...] = (
    ("shell", "command, timeout_sec", "run PowerShell"),
    ("fs_read", "path, start_line, end_line", "read a line range"),
    ("fs_edit", "path, old_text, new_text, replace_all", "replace exact text"),
    ("fs_write", "path, content", "create or overwrite a file"),
    ("win_screenshot", "hwnd, title_contains, attach", "capture desktop or window. Use attach=true to share"),
    ("image_view", "path, page", "view an image or PDF page"),
    ("document_read", "path, page", "read PDF or slide text"),
    ("browser_tabs", "", "list Chrome tabs"),
    ("browser_query", "selector, tab_id", "find elements"),
    ("browser_inspect", "selector, tab_id", "inspect HTML and CSS"),
    ("web_fetch", "url", "read a web page"),
    ("file_attach", "path", "request a whole text file, including saved tool output"),
)

_TEST_PROMPT_TOOLS = (
    ("test_app_start", "name, command", "launch a background PowerShell command"),
    ("test_app_status", "name", "read status and logs"),
    ("test_app_stop", "name", "stop the app and its children"),
    ("win_windows_list", "filter", "find window handles"),
    ("win_ui", "hwnd, action, id, name, value", "list, invoke or set_value. Select by id or exact name"),
)

# Tool names chatbots reach for, and the chatcode tool each one means.
TOOL_ALIASES: dict[str, str] = {
    **dict.fromkeys(("shell", "powershell", "pwsh", "terminal", "run", "run_command", "run_shell", "run_terminal_cmd",
                     "execute", "execute_command", "shell_command", "bash"), "win_powershell"),
    "cmd": "win_cmd",
    **dict.fromkeys(("read_file", "read", "view_file", "open_file"), "fs_read"),
    **dict.fromkeys(("write_file", "create_file", "write", "save_file"), "fs_write"),
    **dict.fromkeys(("edit_file", "edit", "str_replace", "replace_in_file", "apply_edit"), "fs_edit"),
    **dict.fromkeys(("list_dir", "list_directory", "list_files", "ls"), "fs_list"),
    **dict.fromkeys(("search", "search_files", "grep"), "fs_search"),
    **dict.fromkeys(("screenshot", "take_screenshot"), "win_screenshot"),
    **dict.fromkeys(("view_image", "open_image"), "image_view"),
    **dict.fromkeys(("fetch", "fetch_url", "http_get"), "web_fetch"),
    **dict.fromkeys(("attach_file", "upload_file"), "file_attach"),
}
_SHELL_TOOLS = {"win_powershell", "win_cmd"}
_PATH_ALIASES = dict.fromkeys(("file", "file_path", "filepath", "filename", "file_name"), "path")
# Argument names chatbots use for chatcode's own, per tool.
ARG_ALIASES: dict[str, dict[str, str]] = {
    **dict.fromkeys(_SHELL_TOOLS, {
        **dict.fromkeys(("cmd", "script", "code", "command_line", "commandline", "input"), "command"),
        **dict.fromkeys(("timeout", "timeout_s", "timeout_seconds"), "timeout_sec"),
        **dict.fromkeys(("working_directory", "workdir", "working_dir", "directory", "dir"), "cwd"),
    }),
    "fs_read": {**_PATH_ALIASES, "start": "start_line", "end": "end_line", "from_line": "start_line", "to_line": "end_line"},
    "fs_write": {**_PATH_ALIASES, **dict.fromkeys(("text", "contents", "data", "file_text", "body"), "content")},
    "fs_edit": {**_PATH_ALIASES,
                **dict.fromkeys(("old_string", "old_str", "old", "search", "find", "original"), "old_text"),
                **dict.fromkeys(("new_string", "new_str", "new", "replace", "replacement", "updated"), "new_text")},
    "fs_list": {**dict.fromkeys(("dir", "directory", "folder"), "path")},
    "fs_search": {"pattern": "query", "text": "query", **dict.fromkeys(("dir", "directory", "folder"), "path")},
    "image_view": dict(_PATH_ALIASES),
    "document_read": dict(_PATH_ALIASES),
    "file_attach": dict(_PATH_ALIASES),
    "web_fetch": {"link": "url", "href": "url"},
}


MAX_SINGLE_TOOL_CHARS = 12_000
MAX_TOTAL_RESULT_CHARS = 28_000
MAX_TEXT_ATTACH_BYTES = 5 * 1024 * 1024
OVERFLOW_MAX_AGE_SECONDS = 7 * 24 * 60 * 60
OVERFLOW_MAX_FILES = 200
OVERFLOW_MAX_BYTES = 100 * 1024 * 1024

_FENCED_BLOCK_RE = re.compile(r"```([a-zA-Z0-9_-]*)\s*\n(.*?)```", re.DOTALL)
_TRAILING_COMMA_RE = re.compile(r",(\s*[}\]])")


_SAFE_FILENAME_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_OVERFLOW_FILE_PREFIXES = ("tool_output_", "tool_results_")


def _safe_filename_part(value: str, fallback: str = "tool") -> str:
    cleaned = _SAFE_FILENAME_RE.sub("_", value).strip("_")
    return cleaned[:48] or fallback


def _overflow_fallback_dir() -> Path:
    return Path(tempfile.gettempdir()) / "chatcode_overflow"


def prune_overflow_files(
    session_dir: Path | None = None,
    *,
    max_age_seconds: float | None = OVERFLOW_MAX_AGE_SECONDS,
    max_files: int | None = OVERFLOW_MAX_FILES,
    max_bytes: int | None = OVERFLOW_MAX_BYTES,
    include_temp_dir: bool = True,
    now: float | None = None,
) -> int:
    """Remove expired or excess tool-overflow .txt spill files while leaving session .jsonl logs untouched."""
    candidates: list[Path] = []
    if session_dir is not None:
        candidates.append(session_dir)
    if include_temp_dir:
        candidates.append(_overflow_fallback_dir())

    seen: set[str] = set()
    directories: list[Path] = []
    for directory in candidates:
        try:
            key = str(directory.resolve()).lower()
        except OSError:
            key = str(directory).lower()
        if key not in seen:
            seen.add(key)
            directories.append(directory)

    current_time = datetime.now().timestamp() if now is None else now
    deleted = 0

    for directory in directories:
        try:
            if not directory.is_dir():
                continue
            entries: list[tuple[float, Path, int]] = []
            for entry in directory.iterdir():
                name = entry.name
                if not (name.startswith(_OVERFLOW_FILE_PREFIXES) and name.endswith(".txt")):
                    continue
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    stat = entry.stat()
                except OSError:
                    continue
                entries.append((stat.st_mtime, entry, stat.st_size))
        except OSError:
            continue

        entries.sort(key=lambda item: (item[0], item[1].name), reverse=True)
        kept_count = 0
        kept_bytes = 0
        for mtime, path, size in entries:
            expired = max_age_seconds is not None and (current_time - mtime) > max_age_seconds
            over_count = max_files is not None and kept_count >= max_files
            over_bytes = max_bytes is not None and kept_count > 0 and (kept_bytes + size) > max_bytes
            if expired or over_count or over_bytes:
                try:
                    path.unlink(missing_ok=True)
                    deleted += 1
                except OSError:
                    pass
                continue
            kept_count += 1
            kept_bytes += size

    return deleted


def _write_overflow_text(content: str, session_dir: Path | None, *, prefix: str) -> tuple[Path, int] | None:
    """Save the complete UTF-8 output and return its path and size in bytes."""
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    token = uuid4().hex[:8]
    filename = f"{prefix}_{stamp}_{token}.txt"

    candidates: list[Path] = []
    if session_dir is not None:
        candidates.append(session_dir)
    candidates.append(_overflow_fallback_dir())

    for directory in candidates:
        try:
            directory.mkdir(parents=True, exist_ok=True)
            target = directory / filename
            size = target.write_bytes(content.encode("utf-8", errors="replace"))
            prune_overflow_files(directory, include_temp_dir=False)
            return target, size
        except OSError:
            continue
    return None


def _head_tail_slice(text: str, budget: int) -> tuple[str, int]:
    """Slice ``text`` into a head (~65%) and tail (~35%) around a marker within ``budget``."""
    if budget <= 0 or not text:
        return "", len(text)
    if len(text) <= budget:
        return text, 0
    marker_fmt = "\n... [omitted {n} chars] ...\n"
    reserve = len(marker_fmt.format(n=len(text)))
    if budget <= reserve + 16:
        return text[:budget], max(0, len(text) - budget)
    usable = budget - reserve
    head_len = max(1, int(usable * 0.65))
    tail_len = max(1, usable - head_len)
    if head_len + tail_len >= len(text):
        head_len = max(1, len(text) // 2)
        tail_len = max(0, len(text) - head_len - 1)
    omitted = max(0, len(text) - head_len - tail_len)
    marker = marker_fmt.format(n=omitted)
    while head_len + len(marker) + tail_len > budget and (head_len > 1 or tail_len > 0):
        if tail_len > 0 and (tail_len >= head_len or head_len <= 1):
            tail_len -= 1
        elif head_len > 1:
            head_len -= 1
        omitted = max(0, len(text) - head_len - tail_len)
        marker = marker_fmt.format(n=omitted)
    head = text[:head_len]
    tail = text[-tail_len:] if tail_len > 0 else ""
    return f"{head}{marker}{tail}", omitted


def _spill_or_truncate(
    text: str,
    limit: int,
    *,
    full_text: str | None = None,
    session_dir: Path | None = None,
    prefix: str = "tool_output",
    close_fence_if_open: bool = False,
) -> str:
    """Keep ``text`` within ``limit`` chars, spilling full output to a .txt file on overflow."""
    raw_full = text if full_text is None else full_text
    if len(text) <= limit and len(raw_full) <= limit:
        return text

    total_chars = len(raw_full)
    total_lines = len(raw_full.splitlines())
    spill = _write_overflow_text(raw_full, session_dir, prefix=prefix)
    if spill is not None:
        path, size = spill
        if size > MAX_TEXT_ATTACH_BYTES:
            attachment_hint = "This file exceeds the attachment size limit."
        elif "\x00" in raw_full:
            attachment_hint = "This file contains NUL bytes and cannot be attached as text."
        else:
            attachment_hint = "To request the full .txt, call file_attach with this path."
        followup = (
            f"Full output saved to `{path.as_posix()}`. {attachment_hint} "
            "For an excerpt, use fs_read (start_line/end_line or offset/limit) or fs_search."
        )

    def _build_notice(shown_chars: int, omitted_chars: int, fenced_text: str) -> str:
        fence = "\n```" if (close_fence_if_open and fenced_text.count("```") % 2 == 1) else ""
        if spill is not None:
            return (
                f"{fence}\n\n[OUTPUT OVERFLOW: showed {shown_chars} of {total_chars} chars "
                f"({omitted_chars} omitted via head+tail; {total_lines} lines total). {followup}]"
            )
        return (
            f"{fence}\n\n[TRUNCATED: showed {shown_chars} of {total_chars} chars "
            f"({omitted_chars} omitted via head+tail). Use line ranges, filters, or narrower paths "
            "to inspect the rest.]"
        )

    extra_omitted = max(0, total_chars - len(text))
    worst_notice = _build_notice(len(text), len(text) + extra_omitted, text)
    budget = max(0, limit - len(worst_notice))
    sliced, slice_omitted = _head_tail_slice(text, budget)
    omitted = slice_omitted + extra_omitted
    notice = _build_notice(len(sliced), omitted, sliced)
    result = f"{sliced}{notice}"
    if len(result) > limit:
        budget = max(0, limit - len(notice))
        sliced, slice_omitted = _head_tail_slice(text, budget)
        omitted = slice_omitted + extra_omitted
        notice = _build_notice(len(sliced), omitted, sliced)
        result = f"{sliced}{notice}"
        if len(result) > limit:
            result = result[:limit]
    return result


def _escape_invalid_backslashes(raw: str) -> str:
    """Escape backslashes inside JSON strings that are not valid JSON escape sequences."""
    out: list[str] = []
    in_string = False
    i = 0
    n = len(raw)
    valid_escapes = {'"', "\\", "/", "b", "f", "n", "r", "t"}

    while i < n:
        ch = raw[i]
        if not in_string:
            if ch == '"':
                in_string = True
            out.append(ch)
            i += 1
            continue

        if ch == '"':
            in_string = False
            out.append(ch)
            i += 1
            continue

        if ch == "\\":
            if i + 1 >= n:
                out.append("\\\\")
                i += 1
                continue
            nxt = raw[i + 1]
            if nxt in valid_escapes:
                out.append(ch)
                out.append(nxt)
                i += 2
                continue
            if nxt == "u" and i + 5 < n and all(c in "0123456789abcdefABCDEF" for c in raw[i + 2 : i + 6]):
                out.append(raw[i : i + 6])
                i += 6
                continue
            # Invalid escape like \U, \A, \D, \W in unescaped Windows path
            out.append("\\\\")
            i += 1
            continue

        out.append(ch)
        i += 1

    return "".join(out)


def _extract_balanced_json_objects(text: str) -> list[str]:
    """Find top-level balanced {...} JSON object substrings in arbitrary prose."""
    objects: list[str] = []
    depth = 0
    start: int | None = None
    in_string = False
    escaped = False

    for idx, ch in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue

        if ch == '"':
            in_string = True
            continue

        if ch == "{":
            if depth == 0:
                start = idx
            depth += 1
        elif ch == "}" and depth > 0:
            depth -= 1
            if depth == 0 and start is not None:
                objects.append(text[start : idx + 1])
                start = None

    return objects


_PYTHON_LITERALS = {"True": "true", "False": "false", "None": "null"}
# Unicode-aware like str.isalpha(), so a word starting with é, ß or ﬁ outside a string still matches.
_WORD_RE = re.compile(r"\w+")


def _clean_outside_strings(raw: str) -> str:
    """Drop // and /* */ comments, and turn Python's True, False and None into JSON, outside JSON strings."""
    out: list[str] = []
    i, n, in_string = 0, len(raw), False
    while i < n:
        ch = raw[i]
        if in_string:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(raw[i + 1])
                i += 1
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
        elif raw.startswith("//", i):
            end = raw.find("\n", i)
            i = n if end < 0 else end
            continue
        elif raw.startswith("/*", i):
            end = raw.find("*/", i + 2)
            i = n if end < 0 else end + 2
            continue
        elif ch.isalpha() and (i == 0 or not (raw[i - 1].isalnum() or raw[i - 1] == "_")):
            word = _WORD_RE.match(raw, i).group(0)
            out.append(_PYTHON_LITERALS.get(word, word))
            i += len(word)
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _try_parse_json(candidate: str) -> tuple[Any, list[str], str | None]:
    """Parse a JSON object or array, repairing what chat pages and models commonly get wrong.

    Repairs, only when strict parsing fails: curly quotes and non-breaking spaces from a rendered page, comments,
    Python's True/False/None, trailing commas, unescaped Windows backslashes, and line breaks inside strings.
    """
    warnings: list[str] = []
    stripped = candidate.strip()
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError as orig_err:
        plain = stripped.replace(" ", " ").replace("​", "").replace("﻿", "")
        # Curly quotes last: inside a string they may be the text itself.
        curly = plain.replace("“", '"').replace("”", '"').replace("„", '"')
        for variant in dict.fromkeys((plain, curly)):
            repaired = _escape_invalid_backslashes(_TRAILING_COMMA_RE.sub(r"\1", _clean_outside_strings(variant)))
            try:
                parsed = json.loads(repaired, strict=False)  # strict=False: raw line breaks inside strings
                break
            except json.JSONDecodeError:
                continue
        else:
            return None, warnings, f"Invalid JSON: {orig_err.msg} (line {orig_err.lineno}, col {orig_err.colno})"
        warnings.append("Repaired non-standard JSON (such as unescaped Windows backslashes or trailing commas).")
    if isinstance(parsed, (dict, list)):
        return parsed, warnings, None
    return None, warnings, "Expected a JSON object."


def _is_outbound_relay_text(text: str) -> bool:
    """Detect text generated by this CLI itself so the watcher never self-triggers.

    chatcode's messages start with their header. A reply that only quotes one, further down, is still the chat's.
    """
    if _USER_TASK_RE.match(text) or _OWN_MESSAGE_RE.match(text):
        return True
    if '"type": "tool_results"' in text or '"type":"tool_results"' in text:
        return True
    return False


def _looks_like_relay_intent(text: str) -> bool:
    lowered = text.lower()
    return (
        '"tool_calls"' in lowered
        or "'tool_calls'" in lowered
        or any(name in lowered for name in PROTOCOL_NAMES)
        or '"final_answer"' in lowered
    )


def _canonical_tool(name: str) -> str:
    """chatcode's name for a tool as a chat calls it: `shell` is win_powershell, `functions.fs_read` is fs_read."""
    name = name.strip().lower()
    for prefix in ("functions.", "function.", "tools.", "default_api."):
        if name.startswith(prefix):
            name = name[len(prefix):]
    return TOOL_ALIASES.get(name, name)


def _canonical_args(tool: str, args: dict[str, Any]) -> dict[str, Any]:
    """The arguments under chatcode's names for them (`file_path` is `path`), unless the chat gave both."""
    aliases = ARG_ALIASES.get(tool, {})
    return {(aliases[key] if key in aliases and aliases[key] not in args else key): value for key, value in args.items()}


# Keys of a call itself, rather than arguments written beside the tool's name.
_CALL_KEYS = {"tool", "name", "tool_name", "id", "type", "function", "recipient_name"}
_ARGS_KEYS = ("args", "arguments", "params", "parameters", "input")


def _call_name(item: dict[str, Any]) -> Any:
    if isinstance(item.get("function"), dict):  # OpenAI: {"type": "function", "function": {"name", "arguments"}}
        return item["function"].get("name")
    return item.get("tool") or item.get("name") or item.get("tool_name")


def _is_bare_call(item: Any) -> bool:
    """A single call written without the relay wrapper: {"tool": "shell", "args": {...}}, naming a chatcode tool."""
    from .tools import get_tool_map  # here: the tools import this module

    name = _call_name(item) if isinstance(item, dict) else None
    return isinstance(name, str) and _canonical_tool(name) in get_tool_map()


def _normalize_tool_calls(raw_calls: Any) -> tuple[list[ToolCall], str | None]:
    if isinstance(raw_calls, dict):
        raw_calls = [raw_calls]  # one call, without the array around it
    if not isinstance(raw_calls, list):
        return [], "'tool_calls' must be a JSON array."

    calls: list[ToolCall] = []
    for idx, item in enumerate(raw_calls, start=1):
        if not isinstance(item, dict):
            return [], f"tool_calls[{idx - 1}] must be an object."
        if isinstance(item.get("function"), dict):
            item = {**item["function"], "id": item.get("id")}
        tool_name = _call_name(item)
        if not isinstance(tool_name, str) or not tool_name.strip():
            return [], f"tool_calls[{idx - 1}] is missing a non-empty 'tool' name."
        tool = _canonical_tool(tool_name)
        raw_args = next((item[key] for key in _ARGS_KEYS if item.get(key) is not None), None)
        if raw_args is None:
            # The arguments written beside the tool's name: {"tool": "shell", "command": "dir"}.
            raw_args = {key: value for key, value in item.items() if key not in _CALL_KEYS}
        if isinstance(raw_args, str):
            # Arguments as a JSON string (OpenAI's format), or a shell's command on its own.
            parsed = _try_parse_json(raw_args)[0] if raw_args.strip().startswith("{") else None
            if isinstance(parsed, dict):
                raw_args = parsed
            elif tool in _SHELL_TOOLS:
                raw_args = {"command": raw_args}
        if not isinstance(raw_args, dict):
            return [], f"tool_calls[{idx - 1}].args must be a JSON object."

        call_id = item.get("id")
        if not isinstance(call_id, str) or not call_id.strip():
            call_id = f"call_{idx}"

        calls.append(ToolCall(id=call_id.strip(), tool=tool, args=_canonical_args(tool, raw_args)))
    return calls, None


def _relay_message(candidate: str, *, bare_calls: bool) -> ParsedRelayMessage | None:
    """The relay message in one JSON candidate, or None if it is some other JSON.

    ``bare_calls`` also reads calls written without the relay wrapper (a call object, or an array of them). Only code
    blocks get that: JSON quoted in prose may be an example.
    """
    obj, warnings, err = _try_parse_json(candidate)
    if obj is None:
        return ParsedRelayMessage(kind="parse_error", error=err) if _looks_like_relay_intent(candidate) else None

    thought = session = None
    if isinstance(obj, list):
        if not (bare_calls and obj and all(_is_bare_call(item) for item in obj)):
            return None
        raw_calls, has_protocol, has_final = obj, False, False
    else:
        raw_calls = next((obj[key] for key in ("tool_calls", "calls", "tool_call") if obj.get(key) is not None), None)
        has_protocol = obj.get("protocol") in PROTOCOL_NAMES
        has_final = obj.get("final_answer") is not None
        if raw_calls is None and not has_final and bare_calls and _is_bare_call(obj):
            raw_calls = [obj]
        if not (has_protocol or raw_calls is not None or has_final or "tool_calls" in obj):
            return None
        thought = obj.get("thought") or obj.get("note")
        if thought is not None and not isinstance(thought, str):
            thought = str(thought)
        session = obj.get("session")
        session = session.strip() if isinstance(session, str) and session.strip() else None

    if raw_calls is not None:
        calls, norm_err = _normalize_tool_calls(raw_calls)
        if norm_err:
            return ParsedRelayMessage(kind="parse_error", error=norm_err, raw_json=candidate, session=session)
        if calls:
            return ParsedRelayMessage(kind="tool_calls", thought=thought, tool_calls=calls, warnings=warnings,
                                      raw_json=candidate, session=session)
    if has_final:
        return ParsedRelayMessage(kind="final_answer", thought=thought, final_answer=str(obj["final_answer"]),
                                  warnings=warnings, raw_json=candidate, session=session)
    if has_protocol:
        return ParsedRelayMessage(
            kind="parse_error",
            error="Relay JSON had 'protocol' but neither non-empty 'tool_calls' nor 'final_answer'.",
            raw_json=candidate,
            session=session,
        )
    return None


def _merged(messages: list[ParsedRelayMessage]) -> ParsedRelayMessage:
    """The tool calls of several code blocks in one reply, as one batch: each call once, with ids of its own."""
    if len(messages) == 1:
        return messages[0]
    calls: list[ToolCall] = []
    seen: set[tuple[str, str]] = set()
    for message in messages:
        for call in message.tool_calls:
            key = (call.tool, json.dumps(call.args, sort_keys=True, default=str))
            if key in seen:
                continue  # the same call shown twice
            seen.add(key)
            if any(call.id == other.id for other in calls):
                call = ToolCall(id=f"call_{len(calls) + 1}", tool=call.tool, args=call.args)
            calls.append(call)
    return ParsedRelayMessage(
        kind="tool_calls",
        thought=next((m.thought for m in messages if m.thought), None),
        tool_calls=calls,
        warnings=[warning for m in messages for warning in m.warnings],
        raw_json="\n".join(m.raw_json or "" for m in messages),
        session=next((m.session for m in messages if m.session), None),
    )


_JSON_FENCE_LANGS = {"json", "jsonc", "json5", "neon-tool", "tool", ""}


def parse_relay_message(text: str, *, from_chat: bool = False) -> ParsedRelayMessage:
    """Read the tool calls (or final answer) in a reply from the chat.

    Code blocks come first, in order, and all their tool calls run as one batch. Then JSON written in the prose.
    ``from_chat`` says the text is the chat's own answer (read from the page), so quoting one of chatcode's messages
    in it does not make it one; text from the clipboard may be chatcode's own message, and is then ignored.
    """
    if not text or not text.strip():
        return ParsedRelayMessage(kind="ignored")

    if not from_chat and _is_outbound_relay_text(text):
        return ParsedRelayMessage(kind="ignored")

    blocks = [body.strip() for lang, body in _FENCED_BLOCK_RE.findall(text)
              if lang.strip().lower() in _JSON_FENCE_LANGS and body.strip()[:1] in ("{", "[")]
    stripped = text.strip()
    if stripped[:1] in ("{", "[") and stripped[-1:] in ("}", "]") and stripped not in blocks:
        blocks.append(stripped)  # a code block copied on its own
    found = [message for message in (_relay_message(block, bare_calls=True) for block in blocks) if message]
    with_calls = [message for message in found if message.kind == "tool_calls"]
    if with_calls:
        return _merged(with_calls)
    answer = next((message for message in found if message.kind == "final_answer"), None)
    if answer is not None:
        return answer

    # JSON written in the prose: the one that looks most like a relay message.
    prose = [obj for obj in _extract_balanced_json_objects(text) if obj.strip() not in blocks]
    prose.sort(key=lambda c: ('"tool_calls"' in c or '"final_answer"' in c or any(name in c for name in PROTOCOL_NAMES),
                              '"tool"' in c, len(c)), reverse=True)
    error = next((message for message in found if message.kind == "parse_error"), None)
    for candidate in prose:
        message = _relay_message(candidate, bare_calls=False)
        if message is None:
            continue
        if message.kind != "parse_error":
            return message
        error = error or message
    if error is not None:
        return error
    if not blocks and not prose and _looks_like_relay_intent(text):
        return ParsedRelayMessage(
            kind="parse_error",
            error="Detected relay markers but could not find a complete JSON object.",
        )
    return ParsedRelayMessage(kind="ignored")


def build_bootstrap_prompt(
    tools: list[ToolSpec],
    ctx: ExecutionContext,
    task: str | None = None,
    *,
    relink: bool = False,
) -> str:
    """Build the relay instructions, the short tool list, and the optional first task.

    It stays short: the chatbot already knows PowerShell, so it needs the format, a few rules and the tools that do
    what a shell cannot do well (PROMPT_TOOLS). ``relink`` words it for a conversation that is already under way,
    which the user linked to this terminal: what it says overrides what earlier messages said about chatcode.
    """
    task = (task or "").strip()
    task_section = f"## Task\n{task}" if task else "Ask the user what they would like to do."
    available = {spec.name: spec for spec in tools}
    catalog = PROMPT_TOOLS + _TEST_PROMPT_TOOLS if ctx.test_loop else PROMPT_TOOLS
    tool_lines = "\n".join(
        f"- {name}({args}) - {what}" for name, args, what in catalog if TOOL_ALIASES.get(name, name) in available
    )
    workflow = "When no tool is needed, just answer."
    if ctx.test_loop:
        workflow = ("Implement the change, launch the app and test the requested flow. Run the project's tests and "
                    "check screenshots against the visual criteria. Fix failures and repeat the checks with fresh captures. "
                    "Stop apps you started. Return JSON with `final_answer` giving evidence for each criterion or the blocker.")
        if browser := available.get("playwright_test"):
            tool_lines += f"\n- {browser.name}({', '.join(browser.parameters)}) - steps are {browser.parameters['steps']}"
    overview = folder_overview(ctx.cwd)
    session_rule = (
        f'- Keep `"session": "{ctx.session_tag}"` in every block.\n'
        if ctx.session_tag else ""
    )
    where = f"in the folder `{ctx.cwd.as_posix()}`, with PowerShell ({ctx.default_shell})"
    opening = (f"{RECONNECT_HEADER}\nThis conversation is now linked to chatcode: from here on it can use a Windows PC "
               f"{where}. Where earlier messages say otherwise, such as another session tag, follow these instructions."
               if relink else f"{BOOTSTRAP_HEADER}\nThis chat can use a Windows PC through chatcode, {where}.")
    return f"""{opening}{overview and chr(10) + overview}

Send tool calls in a JSON block and wait for results. Batch independent calls.
{_tool_call_example(ctx.session_tag)}
{session_rule}- Edit files with fs_edit or fs_write for review. Use / in paths. Delete or overwrite only as requested.
- Base findings on tool results. Report missing images.

{workflow}

Tools
{tool_lines}

{task_section}"""


def format_tool_results(
    outcomes: list[ToolCallOutcome],
    ctx: ExecutionContext | None,
    user_note: str | None = None,
) -> str:
    """Format one or more executed tool outcomes into a compact paste-back block for Neon."""
    now_str = datetime.now().strftime("%H:%M:%S")
    cwd_posix = ctx.cwd.as_posix() if ctx is not None else Path.cwd().as_posix()
    session_dir = ctx.session_dir if ctx is not None else None

    session = f" | session: {ctx.session_tag}" if (ctx is not None and ctx.session_tag) else ""
    sections = [f"{TOOL_RESULT_HEADER}\n\ncwd: `{cwd_posix}`{session} | time: {now_str} | calls: {len(outcomes)}"]

    if user_note and user_note.strip():
        sections.append(f"\n\nuser_note: {user_note.strip()}")
    full_sections = sections.copy()

    per_tool_budget = max(2500, MAX_TOTAL_RESULT_CHARS // max(1, len(outcomes)))
    per_tool_limit = min(MAX_SINGLE_TOOL_CHARS, per_tool_budget)

    all_artifacts: list[str] = []
    for item in outcomes:
        status_label = item.status.upper()
        raw_output = item.output.strip() or "(no output)"
        full_output = item.output or raw_output
        call_prefix = f"tool_output_{_safe_filename_part(item.call.id, 'call')}_{_safe_filename_part(item.call.tool, 'tool')}"
        body = _spill_or_truncate(
            raw_output,
            per_tool_limit,
            full_text=full_output,
            session_dir=session_dir,
            prefix=call_prefix,
        )
        heading = f"\n\n### {item.call.id}: `{item.call.tool}` -> {status_label} ({item.duration_ms}ms)\n```text\n"
        sections.extend((heading, body, "\n```"))
        full_sections.extend((heading, full_output, "\n```"))
        all_artifacts.extend(item.artifacts)

    if all_artifacts:
        artifact_lines = "\n".join(f"- `{Path(p).as_posix()}`" for p in all_artifacts)
        previews = [Path(p).name for item in outcomes for p in item.previews]
        evidence = "Preview order: " + ", ".join(previews) if previews else "Use image_view to see a saved screenshot."
        artifacts = f"\n\n### Saved Artifacts\n{artifact_lines}\n{evidence}"
        sections.append(artifacts)
        full_sections.append(artifacts)

    joined = "".join(sections)
    if len(joined) <= MAX_TOTAL_RESULT_CHARS:
        return joined
    return _spill_or_truncate(
        joined,
        MAX_TOTAL_RESULT_CHARS,
        full_text="".join(full_sections),
        session_dir=session_dir,
        prefix="tool_results",
        close_fence_if_open=True,
    )


def format_session_change(ctx: ExecutionContext) -> str:
    """Ask a chat that tags its tool calls for another session to use this terminal's tag from now on."""
    return (
        f"{SESSION_CHANGE_HEADER}\n"
        f"This conversation now works with the chatcode terminal in the folder `{ctx.cwd.as_posix()}`. Put "
        f'`"session": "{ctx.session_tag}"` in every tool-call block from here on, and send your last tool calls '
        "again with it.\n"
        f"{_tool_call_example(ctx.session_tag)}"
    )


def format_parse_error(error: str, session: str | None = None) -> str:
    """Format a compact self-correction message when Neon emits malformed relay JSON."""
    return (
        f"{PARSE_ERROR_HEADER}\n"
        f"{error}\n"
        "Resend the intended calls in one fenced JSON block like this. Use forward slashes in paths.\n"
        f"{_tool_call_example(session)}"
    )
