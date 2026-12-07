"""Relay prompt generation, inbound JSON extraction/repair, and tool result formatting."""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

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
# Any message chatcode sends, under either name.
_RELAY_PROMPT_RE = re.compile(
    r"(?:CHATCODE RELAY|WIN-GEMINI-RELAY) BOOTSTRAP"
    r"|\[(?:WINDOWS TOOL RESULT|RELAY PARSE ERROR|BROWSER ELEMENT) \| (?:chatcode|win-gemini)-relay/v1\]"
)
_USER_TASK_RE = re.compile(r"\s*\[USER TASK \| (?:chatcode|win-gemini)-relay/v1\]")


def is_relay_prompt(text: str) -> bool:
    """Whether ``text`` contains a message chatcode sends to the chat: the startup prompt, a tool result and so on."""
    return bool(_RELAY_PROMPT_RE.search(text))



def _tool_call_example(session: str | None = None) -> str:
    """A complete tool-call block, carrying this terminal's session tag when it has one."""
    payload: dict[str, Any] = {"protocol": PROTOCOL_VERSION}
    if session:
        payload["session"] = session
    payload["tool_calls"] = [{"tool": "fs_list", "args": {"path": "."}}]
    return "```json\n" + json.dumps(payload) + "\n```"


MAX_SINGLE_TOOL_CHARS = 12_000
MAX_TOTAL_RESULT_CHARS = 28_000

_FENCED_BLOCK_RE = re.compile(r"```([a-zA-Z0-9_-]*)\s*\n(.*?)```", re.DOTALL)
_TRAILING_COMMA_RE = re.compile(r",(\s*[}\]])")


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    kept = text[:limit]
    omitted = len(text) - limit
    return (
        f"{kept}\n\n[TRUNCATED: showed {limit} of {len(text)} chars ({omitted} omitted). "
        "Use line ranges, filters, or narrower paths to inspect the rest.]"
    )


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


def _try_parse_json(candidate: str) -> tuple[dict[str, Any] | None, list[str], str | None]:
    """Attempt strict JSON parsing, falling back to safe trailing-comma and Windows-backslash repair."""
    warnings: list[str] = []
    stripped = candidate.strip()
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            return parsed, warnings, None
        return None, warnings, "Expected top-level JSON object."
    except json.JSONDecodeError as orig_err:
        repaired = _TRAILING_COMMA_RE.sub(r"\1", stripped)
        repaired = _escape_invalid_backslashes(repaired)
        if repaired != stripped:
            try:
                parsed = json.loads(repaired)
                if isinstance(parsed, dict):
                    warnings.append(
                        "Repaired non-standard JSON (unescaped Windows backslashes or trailing commas)."
                    )
                    return parsed, warnings, None
            except json.JSONDecodeError:
                pass
        return None, warnings, f"Invalid JSON: {orig_err.msg} (line {orig_err.lineno}, col {orig_err.colno})"


def _is_outbound_relay_text(text: str) -> bool:
    """Detect text generated by this CLI itself so the watcher never self-triggers."""
    if _USER_TASK_RE.match(text) or is_relay_prompt(text):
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


def _normalize_tool_calls(raw_calls: Any) -> tuple[list[ToolCall], str | None]:
    if not isinstance(raw_calls, list):
        return [], "'tool_calls' must be a JSON array."

    calls: list[ToolCall] = []
    for idx, item in enumerate(raw_calls, start=1):
        if not isinstance(item, dict):
            return [], f"tool_calls[{idx - 1}] must be an object."
        tool_name = item.get("tool") or item.get("name")
        if not isinstance(tool_name, str) or not tool_name.strip():
            return [], f"tool_calls[{idx - 1}] is missing a non-empty 'tool' name."
        raw_args = item.get("args")
        if raw_args is None:
            raw_args = item.get("arguments")
        if raw_args is None:
            raw_args = item.get("params")
        if raw_args is None:
            args: dict[str, Any] = {}
        elif isinstance(raw_args, dict):
            args = raw_args
        else:
            return [], f"tool_calls[{idx - 1}].args must be a JSON object."

        call_id = item.get("id")
        if not isinstance(call_id, str) or not call_id.strip():
            call_id = f"call_{idx}"

        calls.append(ToolCall(id=call_id.strip(), tool=tool_name.strip(), args=args))
    return calls, None


def parse_relay_message(text: str) -> ParsedRelayMessage:
    """Parse clipboard content copied from Gemini Neon into structured tool calls or final answer."""
    if not text or not text.strip():
        return ParsedRelayMessage(kind="ignored")

    if _is_outbound_relay_text(text):
        return ParsedRelayMessage(kind="ignored")

    candidates: list[str] = []
    for lang, body in _FENCED_BLOCK_RE.findall(text):
        lang_norm = lang.strip().lower()
        body_s = body.strip()
        if lang_norm in {"json", "jsonc", "neon-tool", "tool", ""} and body_s.startswith("{"):
            candidates.append(body_s)

    stripped = text.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        candidates.append(stripped)

    for obj in _extract_balanced_json_objects(text):
        if obj not in candidates:
            candidates.append(obj)

    if not candidates:
        if _looks_like_relay_intent(text):
            return ParsedRelayMessage(
                kind="parse_error",
                error="Detected relay markers but could not find a complete JSON object.",
            )
        return ParsedRelayMessage(kind="ignored")

    # Prefer candidates that explicitly look like relay payloads.
    prioritized = sorted(
        candidates,
        key=lambda c: (
            '"tool_calls"' in c or '"final_answer"' in c or any(name in c for name in PROTOCOL_NAMES),
            '"tool"' in c,
            len(c),
        ),
        reverse=True,
    )

    last_error: str | None = None
    for cand in prioritized:
        obj, warnings, err = _try_parse_json(cand)
        if obj is None:
            if _looks_like_relay_intent(cand):
                last_error = err
            continue

        has_protocol = obj.get("protocol") in PROTOCOL_NAMES
        has_tool_calls = "tool_calls" in obj
        has_final = "final_answer" in obj
        if not (has_protocol or has_tool_calls or has_final):
            continue

        thought = obj.get("thought") or obj.get("note")
        if thought is not None and not isinstance(thought, str):
            thought = str(thought)
        session = obj.get("session")
        session = session.strip() if isinstance(session, str) and session.strip() else None

        if has_tool_calls and obj["tool_calls"] is not None:
            calls, norm_err = _normalize_tool_calls(obj["tool_calls"])
            if norm_err:
                return ParsedRelayMessage(kind="parse_error", error=norm_err, raw_json=cand, session=session)
            if calls:
                return ParsedRelayMessage(
                    kind="tool_calls",
                    thought=thought,
                    tool_calls=calls,
                    warnings=warnings,
                    raw_json=cand,
                    session=session,
                )

        if has_final and obj["final_answer"] is not None:
            return ParsedRelayMessage(
                kind="final_answer",
                thought=thought,
                final_answer=str(obj["final_answer"]),
                warnings=warnings,
                raw_json=cand,
                session=session,
            )

        if has_protocol:
            return ParsedRelayMessage(
                kind="parse_error",
                error="Relay JSON had 'protocol' but neither non-empty 'tool_calls' nor 'final_answer'.",
                raw_json=cand,
                session=session,
            )

    if last_error:
        return ParsedRelayMessage(kind="parse_error", error=last_error)
    return ParsedRelayMessage(kind="ignored")


def format_tool_catalog(tools: list[ToolSpec]) -> str:
    """Render concise tool specifications directly from the live ToolSpec registry."""
    lines: list[str] = []
    for spec in tools:
        params = ", ".join(f"{name}: {detail}" for name, detail in spec.parameters.items())
        lines.append(f"- `{spec.name}({params})` [{spec.risk.value}] {spec.description}")
    return "\n".join(lines)


def build_bootstrap_prompt(
    tools: list[ToolSpec],
    ctx: ExecutionContext,
    task: str | None = None,
) -> str:
    """Build the relay instructions, tool catalog, and optional first task."""
    task = (task or "").strip()
    task_section = f"## Task\n{task}" if task else "Ask the user what they would like to do."
    session_line = (
        f'\nKeep `"session": "{ctx.session_tag}"` in every block. It tells this terminal that the calls are for it.'
        if ctx.session_tag else ""
    )
    return f"""{BOOTSTRAP_HEADER}
Windows working directory: `{ctx.cwd.as_posix()}` | Shell: `{ctx.default_shell}`

To use a Windows tool, send one fenced JSON block like this and wait for the result.
{_tool_call_example(ctx.session_tag)}{session_line}
Use forward slashes in paths. Batch up to 6 independent [read] calls. Wait for results before dependent steps.
Request destructive actions only when the user explicitly asks. The terminal handles approvals.
Base claims about local state on tool results. Never describe an image you cannot see: if a preview is missing, say so and ask the user to paste it.
Answer or ask for clarification in Markdown when no tool call is needed.

## Tools
{format_tool_catalog(tools)}

{task_section}"""


def format_tool_results(
    outcomes: list[ToolCallOutcome],
    ctx: ExecutionContext,
    user_note: str | None = None,
) -> str:
    """Format one or more executed tool outcomes into a compact paste-back block for Neon."""
    now_str = datetime.now().strftime("%H:%M:%S")
    cwd_posix = ctx.cwd.as_posix()

    session = f" | session: {ctx.session_tag}" if ctx.session_tag else ""
    sections: list[str] = [
        TOOL_RESULT_HEADER,
        f"cwd: `{cwd_posix}`{session} | time: {now_str} | calls: {len(outcomes)}",
    ]

    if user_note and user_note.strip():
        sections.append(f"user_note: {user_note.strip()}")

    per_tool_budget = max(2500, MAX_TOTAL_RESULT_CHARS // max(1, len(outcomes)))
    per_tool_limit = min(MAX_SINGLE_TOOL_CHARS, per_tool_budget)

    all_artifacts: list[str] = []
    for item in outcomes:
        status_label = item.status.upper()
        body = _truncate(item.output.strip() or "(no output)", per_tool_limit)
        sections.append(
            f"### {item.call.id}: `{item.call.tool}` -> {status_label} ({item.duration_ms}ms)\n"
            f"```text\n{body}\n```"
        )
        all_artifacts.extend(item.artifacts)

    if all_artifacts:
        artifact_lines = "\n".join(f"- `{Path(p).as_posix()}`" for p in all_artifacts)
        sections.append(
            "### Saved Artifacts\n"
            f"{artifact_lines}\n"
            "(Use image_view to see a saved screenshot. Each image_view preview should be attached to this message as an "
            "image. If one is not attached, say so and ask the user to paste it. Never describe an image you cannot see.)"
        )

    joined = "\n\n".join(sections)
    return _truncate(joined, MAX_TOTAL_RESULT_CHARS)


def format_parse_error(error: str, session: str | None = None) -> str:
    """Format a compact self-correction message when Neon emits malformed relay JSON."""
    return (
        f"{PARSE_ERROR_HEADER}\n"
        f"{error}\n"
        "Resend the intended calls in one fenced JSON block like this. Use forward slashes in paths.\n"
        f"{_tool_call_example(session)}"
    )
