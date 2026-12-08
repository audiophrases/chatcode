"""Interactive Windows Terminal UI and clipboard relay loop for web chats."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
import webbrowser
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from rich import box
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from . import __version__, chat_targets, clipboard
from .autopilot import DEFAULT_MAX_AUTO_TURNS, PROGRESS_SILENCE_SEC, ChatAutopilot, reply_to_relay_text
from .bridge import (
    BRIDGE_PORT_COUNT,
    DEFAULT_BRIDGE_PORT,
    DEFAULT_EXTENSION_ID,
    BridgeError,
    BrowserBridge,
    extension_origin,
)
from .chat_log import ChatLog
from .chat_targets import ChatTarget
from .models import ApprovalMode, ExecutionContext, RiskLevel, ToolCall, ToolCallOutcome, ToolSpec
from .protocol import (
    BOOTSTRAP_HEADER,
    PROTOCOL_VERSION,
    USER_TASK_HEADER,
    build_bootstrap_prompt,
    format_parse_error,
    format_tool_results,
    parse_relay_message,
)
from .runner import RelayRunner
from .safety import SafetyAssessment
from .sessions import SessionInfo, SessionRegistry, session_tag
from .tools import get_all_tools
from .tools.browser import format_picked_element_message
from .web_ui import WorkspaceServer, folder_root, run_workspace

if sys.platform == "win32":
    import msvcrt
else:
    msvcrt = None  # type: ignore[assignment]

console = Console()

# Malformed JSON from the chat gets an automatic correction request at most this many times in a row.
MAX_AUTO_PARSE_RETRIES = 3

_RISK_STYLES = {
    RiskLevel.READ: "bold green",
    RiskLevel.WRITE: "bold yellow",
    RiskLevel.DESKTOP: "bold cyan",
    RiskLevel.EXEC: "bold red",
}

# Each approval mode's name in the web UI and what it does, in the order [a] cycles through them.
_MODES = {
    ApprovalMode.TIERED: ("Ask for changes", "Read-only tools and commands run without asking. Other calls wait for your approval."),
    ApprovalMode.ASK_ALL: ("Ask every time", "Every tool call waits for your approval."),
    ApprovalMode.AUTO_SAFE: ("Ask for changes, allow screenshots",
                             "Read-only tools and commands, and screenshots, run without asking. Other calls wait for your approval."),
    ApprovalMode.AUTO: ("Auto", "Tool calls run without asking, except calls with a safety warning."),
}
_DECISIONS = {"yes": "approved", "no": "denied", "always": "always allow this tool", "batch": "approve the rest of the batch"}
# Arguments shown on a web UI approval card; the terminal shows them in full.
MAX_APPROVAL_ARGS = 4000


def _configure_stdio_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _flush_keyboard_buffer() -> None:
    """Drain queued console keystrokes before displaying a safety confirmation prompt."""
    if msvcrt is None:
        return
    while msvcrt.kbhit():
        ch = msvcrt.getwch()
        if ch in ("\x00", "\xe0") and msvcrt.kbhit():
            msvcrt.getwch()


def _print_banner(
    ctx: ExecutionContext,
    mode: ApprovalMode,
    tool_count: int,
    auto_watch: bool,
    bridge: BrowserBridge | None,
    autopilot: ChatAutopilot,
    others: list[SessionInfo] | None = None,
) -> None:
    body = Text()
    body.append("chatcode ", style="bold bright_cyan")
    body.append(f"v{__version__}", style="dim")
    body.append(f"  |  Protocol: {PROTOCOL_VERSION}\n", style="dim")
    body.append("Workspace (cwd): ", style="bold")
    body.append(ctx.cwd.as_posix(), style="bright_white")
    if ctx.session_tag:
        body.append("  |  Session: ", style="bold")
        body.append(ctx.session_tag, style="bright_white")
    body.append("\n")
    if others:
        body.append("Other terminals: ", style="bold")
        body.append(", ".join(_describe_terminal(other) for other in others), style="bright_white")
        body.append("  (each runs only the tool calls tagged with its session)\n", style="dim")
    body.append("Approval mode: ", style="bold")
    body.append(f"{mode.value}", style="yellow")
    if mode is ApprovalMode.AUTO:
        body.append(" (asks only for calls with a safety warning)", style="dim")
    body.append("  |  Tools loaded: ", style="bold")
    body.append(f"{tool_count}", style="green")
    body.append("  |  Watch: ", style="bold")
    body.append("AUTO" if auto_watch else "MANUAL", style="bright_green" if auto_watch else "yellow")
    body.append("\nChrome bridge: ", style="bold")
    if bridge is not None:
        body.append(bridge.url, style="bright_white")
        if bridge.port == DEFAULT_BRIDGE_PORT:
            hint = "waiting for the chatcode bridge extension"
        elif DEFAULT_BRIDGE_PORT < bridge.port < DEFAULT_BRIDGE_PORT + BRIDGE_PORT_COUNT:
            hint = "another terminal has the first port; the extension finds this one from version 0.5.0"
        else:
            hint = "set this port as the first port in the extension's popup, under Connection"
        body.append(f"  ({hint})", style="dim")
    else:
        body.append("off", style="yellow")
    body.append("\nChat delivery: ", style="bold")
    if autopilot.enabled:
        body.append(autopilot.name, style="bright_green")
        body.append("  (clipboard while it is not connected; pick another chat in the web UI)", style="dim")
    else:
        body.append("clipboard (copy and paste)", style="yellow")
        if autopilot.provider == "clipboard":
            body.append("  (pick a chat in the web UI to have messages typed in)", style="dim")
    console.print(Panel(body, border_style="cyan", box=box.ROUNDED))


def _describe_terminal(info: SessionInfo) -> str:
    port = f", port {info.bridge_port}" if info.bridge_port else ""
    return f"{info.folder} ({info.tag}{port})"


def _print_tools_table() -> None:
    table = Table(title="Windows OS Agentic Tools", box=box.SIMPLE_HEAVY, show_lines=False)
    table.add_column("Tool", style="bold cyan", no_wrap=True)
    table.add_column("Risk", no_wrap=True)
    table.add_column("Description")
    for spec in get_all_tools():
        style = _RISK_STYLES[spec.risk]
        table.add_row(spec.name, f"[{style}]{spec.risk.value.upper()}[/{style}]", spec.description)
    console.print(table)


def _print_shortcuts(auto_watch: bool) -> None:
    if auto_watch:
        console.print(
            "[dim]Shortcuts:[/dim] "
            r"[bold]\[t][/bold] new task  "
            r"[bold]\[p][/bold] process clipboard now  "
            r"[bold]\[m][/bold] paste manually  "
            r"[bold]\[b][/bold] copy bootstrap  "
            r"[bold]\[r][/bold] re-copy last  "
            r"[bold]\[i][/bold] copy image  "
            r"[bold]\[e][/bold] picked element  "
            r"[bold]\[g][/bold] browser autopilot  "
            r"[bold]\[a][/bold] approval mode  "
            r"[bold]\[c][/bold] change cwd  "
            r"[bold]\[s][/bold] tools/stats  "
            r"[bold]\[w][/bold] web UI  "
            r"[bold]\[h][/bold] help  "
            r"[bold]\[q][/bold] quit"
        )
    else:
        console.print(
            "[dim]Manual mode commands:[/dim] "
            "[bold]p[/bold] process clipboard, "
            "[bold]m[/bold] paste text, "
            "[bold]t[/bold] new task, "
            "[bold]b[/bold] bootstrap, "
            "[bold]r[/bold] re-copy, "
            "[bold]i[/bold] image, "
            "[bold]e[/bold] picked element, "
            "[bold]g[/bold] browser autopilot, "
            "[bold]a[/bold] mode, "
            "[bold]c[/bold] cwd, "
            "[bold]s[/bold] stats, "
            "[bold]w[/bold] web UI, "
            "[bold]q[/bold] quit"
        )


def _print_picked_element(picked: dict) -> None:
    tab = picked.get("tab") or {}
    el = picked.get("element") or {}
    body = Text()
    body.append(f"<{el.get('tag', '?')}> ", style="bold cyan")
    body.append(f"{el.get('selector', '')}\n", style="bright_white")
    if el.get("text"):
        snippet = el["text"] if len(el["text"]) <= 160 else el["text"][:160] + "…"
        body.append(f"Text: {snippet}\n", style="white")
    body.append(f"Page: {tab.get('title') or ''} ", style="dim")
    body.append(f"{tab.get('url') or ''}\n", style="dim")
    body.append(r"Press [e] to hand it to the chat.", style="bold green")
    console.print(Panel(body, title="Element picked in Chrome", border_style="cyan", box=box.ROUNDED))


def _process_bridge_events(
    bridge: Any,
    on_chat_reply: Callable[[dict[str, Any]], None] | None = None,
    on_chat_progress: Callable[[dict[str, Any]], None] | None = None,
) -> None:
    """Surface connection changes and picks queued by the browser bridge thread; pass chat replies on."""
    if bridge is None:
        return
    for event in bridge.poll_events():
        data = event.data
        if event.kind in {"neon_reply", "chat_reply"}:
            if on_chat_reply is not None:
                on_chat_reply({**data, "provider": "web" if event.kind == "chat_reply" else "gemini"})
        elif event.kind == "chat_progress":
            if on_chat_progress is not None:
                on_chat_progress({**data, "provider": "web"})
        elif event.kind == "connected":
            console.print(
                f"[green]✓ Chrome extension connected[/green] [dim](chatcode bridge v{escape(str(data.get('extension_version')))})[/dim]"
            )
        elif event.kind == "disconnected":
            console.print("[yellow]Chrome extension disconnected.[/yellow]")
        elif event.kind == "element_picked":
            _print_picked_element(data)
        elif event.kind == "origin_rejected":
            origin = str(data.get("origin", "(none)"))
            console.print(f"[red]Browser bridge refused a connection from origin {escape(origin)}.[/red]")
            if origin.startswith("chrome-extension://"):
                console.print(
                    "[dim]If that is your chatcode bridge extension with a modified manifest key, restart with "
                    f"--bridge-allow-origin {escape(origin)}[/dim]"
                )
        elif event.kind == "busy_rejected":
            console.print(
                "[yellow]Another Chrome profile tried to connect to the browser bridge; "
                "only the first connected profile is served.[/yellow]"
            )
        elif event.kind == "protocol_mismatch":
            console.print(
                f"[red]Chrome extension speaks {escape(repr(data.get('protocol')))}, which this version of chatcode does not support. "
                "Reload the extension from this repo's chrome-extension/ folder.[/red]"
            )


def _can_poll_keyboard() -> bool:
    """Whether the terminal can be read without blocking, so an approval can also be answered in the web UI."""
    return msvcrt is not None and sys.stdin.isatty()


def _read_answer(prompt: str, web_answer: Callable[[], str | None]) -> tuple[str, bool]:
    """Read a line typed in the terminal, or stop at the web UI's answer. Returns (answer, came from the web UI)."""
    assert msvcrt is not None
    sys.stdout.write(prompt)
    sys.stdout.flush()
    typed: list[str] = []
    while True:
        answer = web_answer()
        if answer is not None:
            sys.stdout.write("\n")
            return answer, True
        while msvcrt.kbhit():
            ch = msvcrt.getwch()
            if ch in ("\r", "\n"):
                sys.stdout.write("\n")
                return "".join(typed), False
            if ch == "\x03":
                raise KeyboardInterrupt
            if ch in ("\x00", "\xe0"):  # arrow and function keys arrive as two characters
                if msvcrt.kbhit():
                    msvcrt.getwch()
            elif ch == "\x08":
                if typed:
                    typed.pop()
                    sys.stdout.write("\b \b")
            elif ch.isprintable():
                typed.append(ch)
                sys.stdout.write(ch)
            sys.stdout.flush()
        time.sleep(0.05)


def _prompt_confirmation(
    call: ToolCall,
    spec: ToolSpec,
    assessment: SafetyAssessment,
    index: int,
    total: int,
    web_answer: Callable[[], str | None] | None = None,
) -> str:
    """Display tool risk card and ask the user whether to approve execution.

    With ``web_answer``, the web UI's chat can answer too: whichever answer arrives first counts.
    """
    _flush_keyboard_buffer()
    style = _RISK_STYLES[spec.risk]
    args_str = json.dumps(call.args, indent=2, ensure_ascii=False)

    content = Text()
    content.append(f"Call {index}/{total}: ", style="dim")
    content.append(f"{call.tool}", style="bold white")
    content.append("  [")
    content.append(spec.risk.value.upper(), style=style)
    content.append("]\n")
    if assessment.reasons:
        content.append("Warnings:\n", style="bold red")
        for r in assessment.reasons:
            content.append(f"  - {r}\n", style="red")
    content.append("Arguments:\n", style="bold")
    content.append(args_str, style="bright_white")
    if assessment.preview:
        content.append("\n\nPreview / Diff:\n", style="bold yellow")
        content.append(assessment.preview, style="white")

    border = "bold red" if assessment.high_danger else "yellow"
    title = "HIGH-RISK APPROVAL REQUIRED" if assessment.high_danger else "Tool Approval Required"
    console.print(Panel(content, title=title, border_style=border, box=box.ROUNDED))

    options = ["[y]es", "[n]o"]
    if assessment.allow_session_trust:
        options.append("[a]lways this tool")
    if total > 1 and index < total and not assessment.high_danger:
        options.append("[d]o rest of batch")
    prompt_str = f"Approve? ({', '.join(options)}) [y/N]: "

    try:
        if web_answer is None:
            raw = input(prompt_str).strip().lower()
        else:
            console.print("[dim]You can also answer in the web UI's chat.[/dim]")
            raw, from_web = _read_answer(prompt_str, web_answer)
            raw = raw.strip().lower()
            if from_web:
                console.print(f"[cyan]Answered in the web UI: {_DECISIONS.get(raw, raw)}.[/cyan]")
    except (EOFError, KeyboardInterrupt):
        return "no"

    if raw in {"y", "yes"}:
        return "yes"
    if raw in {"a", "always"} and assessment.allow_session_trust:
        return "always"
    if raw in {"d", "batch", "all"} and total > 1 and not assessment.high_danger:
        return "batch"
    return "no"


@dataclass
class RelaySession:
    """State of one interactive relay: tools, clipboard watcher and the browser autopilot."""

    runner: RelayRunner
    relay_state: clipboard.ClipboardRelayState
    autopilot: ChatAutopilot
    auto_watch: bool
    parse_errors_in_row: int = 0
    # A message left on the clipboard when the autopilot paused itself; [g] sends it once resumed.
    held_outbound: tuple[str, str, tuple[Path, ...]] | None = None
    told_autopilot_off: bool = False
    workspace_ui: WorkspaceServer | None = None
    ui_port: int = 0
    # The conversation as the web UI's chat view shows it, and the messages typed there.
    chat_log: ChatLog = field(default_factory=ChatLog)
    # The approval mode the terminal last reported. The web UI can change the mode at any time.
    mode_shown: ApprovalMode | None = None
    # The other chatcode terminals on this computer, which share the clipboard and the Chrome extension.
    registry: SessionRegistry | None = None
    # Where the chat picked in the web UI is remembered for the next run.
    target_file: Path | None = None

    def __post_init__(self) -> None:
        self.chat_log.describe = lambda: _chat_status(self)
        self.chat_log.set_mode = lambda value: _set_mode(self, value)
        self.chat_log.check_target = chat_targets.parse_target
        self.chat_log.known_actions = frozenset(WEB_ACTIONS)
        self.mode_shown = self.runner.mode

    def close_workspace(self) -> None:
        if self.workspace_ui is not None:
            self.workspace_ui.shutdown()
            self.workspace_ui.server_close()
            self.workspace_ui = None


def _open_web_ui(session: RelaySession, *, open_browser: bool = True) -> None:
    """Serve the web UI for the current folder, reusing the running server when the folder has not changed.

    A server for another folder is replaced on the same port, so a page that is already open keeps working.
    """
    cwd = session.runner.ctx.cwd
    ui = session.workspace_ui
    try:
        if ui is None or ui.root != folder_root(cwd):
            port = ui.server_port if ui is not None else session.ui_port
            session.close_workspace()
            ui = session.workspace_ui = WorkspaceServer(cwd, port, chat=session.chat_log)
            threading.Thread(target=ui.serve_forever, name="web-ui", daemon=True).start()
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        console.print(f"[red]Could not start the web UI: {escape(str(exc))}[/red]")
        return
    if ui.workspace is None:
        console.print(f"[bold]Web UI (chat):[/bold] {ui.url} [dim]{escape(ui.git_error)} Source control is off.[/dim]")
    else:
        console.print(f"[bold]Web UI (source control and chat):[/bold] {ui.url}")
    if open_browser:
        webbrowser.open(ui.url)


def _deliver(
    session: RelaySession,
    text: str,
    what: str,
    *,
    new_chat: bool = False,
    submit: bool = True,
    automatic: bool = False,
    images: tuple[Path, ...] = (),
) -> str:
    """Hand an outbound message to the chat: typed into the chat by the extension when possible, else the clipboard.

    ``automatic`` marks messages sent without the user stepping in (tool results, JSON corrections); they
    count toward the autopilot's limit of turns in a row. ``submit=False`` only fills the chat's prompt box.
    Returns "browser", "clipboard" or "failed".
    """
    ap = session.autopilot
    check_draft = False
    browser_error = ""
    if ap.active and automatic and ap.auto_turns >= ap.max_auto_turns:
        ap.enabled = False
        session.held_outbound = (text, what, images)
        console.print(
            f"[yellow]Paused the browser autopilot after {ap.max_auto_turns} automatic turns in a row. "
            r"Press \[g] to send this and carry on, or paste it into the chat yourself.[/yellow]"
        )
        session.chat_log.add(
            "notice",
            f"Paused the browser autopilot after {ap.max_auto_turns} automatic turns in a row. "
            "Turn it back on to send the waiting message and carry on.",
            actions=["resume"],
        )
    elif ap.active:
        try:
            receipt = ap.send(text, new_chat=new_chat, submit=submit, images=images)
        except BridgeError as exc:
            check_draft = True
            browser_error = str(exc)
            console.print(f"[yellow]Could not type into {escape(ap.name)}: {escape(browser_error)}[/yellow]")
        else:
            ap.auto_turns = ap.auto_turns + 1 if automatic else 0
            session.relay_state.remember_outbound(text)
            where = escape(receipt.title or "the chat tab")
            if submit:
                console.print(f"[green]➜ Sent {escape(what)} to the chat[/green] [dim]({where}); waiting for a reply…[/dim]")
            else:
                console.print(
                    f"[green]➜ Put {escape(what)} in the chat's prompt box[/green] [dim]({where}). "
                    "Add your question there and press Enter.[/dim]"
                )
            return "browser"
    try:
        session.relay_state.publish_outbound(text)
    except clipboard.ClipboardError as exc:
        session.relay_state.remember_outbound(text)
        console.print(f"[red]Clipboard write failed: {escape(str(exc))}[/red]")
        console.print(Panel(Text(text), title="Copy Manually", border_style="yellow"))
        via = "failed"
    else:
        via = "clipboard"
        console.print(f"[bold green]✓ Copied {escape(what)} ({len(text)} chars) to clipboard.[/bold green]")
        if check_draft:
            console.print("Check the latest chat turn and draft. If the text is missing, paste it with Ctrl+V.")
        else:
            console.print("Paste the text into the chat with Ctrl+V.")
    if images:
        console.print(
            f"[cyan]This result includes {len(images)} image preview(s). Before sending the draft, "
            r"use \[i] to copy each missing preview and paste it into the same message. \[r] restores the text.[/cyan]"
        )
    if browser_error:
        # The web UI's user may not be watching the terminal.
        fallback = (" The message was copied to the clipboard instead: check the chat, then paste it there if it is missing."
                    if via == "clipboard" else " Copy the message from the terminal.")
        session.chat_log.add("notice", f"Could not type into {ap.name}: {browser_error}{fallback}", actions=["resend"])
    return via


def _print_chat_answer(text: str, title: str = "Chat reply") -> None:
    console.print(Panel(Text(text.strip() or "(empty reply)"), title=title, border_style="green", box=box.ROUNDED))


def _other_terminals(session: RelaySession) -> list[SessionInfo]:
    return session.registry.others() if session.registry is not None else []


def _is_for_this_terminal(session: RelaySession, tag: str | None, source: str, *, from_my_chat: bool = False) -> bool:
    """Whether a reply from the chat should be handled here, when other chatcode terminals may be running.

    The clipboard and the extension's replies reach every terminal. A reply is this terminal's when it
    carries this terminal's session tag, or when no other terminal runs. Otherwise a reply tagged for a
    running terminal is left to it, and an untagged one is handled only if it came from this terminal's
    own chat tab. [p] and [m] ("manual") always run here.
    """
    if source == "manual" or (tag is not None and tag == session.runner.ctx.session_tag):
        return True
    others = _other_terminals(session)
    owner = next((other for other in others if other.tag == tag), None) if tag else None
    if owner is None and (not others or from_my_chat):
        return True
    if source == "clipboard":  # replies from the extension are left alone quietly: every terminal gets them
        if owner is not None:
            console.print(
                f"[dim]Skipped the copied reply: its session tag {escape(owner.tag)} belongs to the terminal in "
                rf"{escape(owner.folder)}. Press \[p] to run it here instead.[/dim]"
            )
        else:
            folders = ", ".join(sorted({other.folder for other in others}))
            console.print(
                "[yellow]The copied reply has no session tag for this terminal, and other chatcode terminals are "
                rf"running ({escape(folders)}), so it did not run here. Press \[p] to run it in this terminal.[/yellow]"
            )
    return False


def _handle_chat_reply(session: RelaySession, data: dict[str, Any]) -> None:
    """A finished reply in a relay conversation, reported by the extension's Gemini content script."""
    ap = session.autopilot
    if not ap.accepts_reply(data) or ap.is_stale(data):
        return
    if isinstance(data.get("error"), str) and data["error"].strip():
        _chat_did_not_answer(session, data["error"].strip())
        return
    text = reply_to_relay_text(data)
    parsed = parse_relay_message(text, from_chat=True)
    if not _is_for_this_terminal(session, parsed.session, "browser", from_my_chat=ap.owns_chat(data)):
        ap.note_other_chat(parsed.raw_json)  # another terminal's conversation
        return
    if not ap.enabled:
        if not session.told_autopilot_off:
            session.told_autopilot_off = True
            console.print(
                r"[dim]The chat replied in Chrome, but the browser autopilot is off (\[g] turns it on); copy its JSON as usual.[/dim]"
            )
        return
    ap.note_reply(data)
    _handle_inbound_text(text, session, source="browser")


def _chat_did_not_answer(session: RelaySession, error: str) -> None:
    """The extension saw the chat site drop the last message (or its tab close) instead of answering it."""
    session.autopilot.pending_delivery = None
    error = error[:1000]
    console.print(f"[yellow]{escape(error)}[/yellow]")
    text = session.relay_state.last_outbound_text
    copied = False
    if text:
        try:
            session.relay_state.publish_outbound(text)
        except clipboard.ClipboardError as exc:
            console.print(f"[red]Clipboard write failed: {escape(str(exc))}[/red]")
        else:
            copied = True
            console.print(
                f"[bold green]✓ Copied the message ({len(text)} chars) to the clipboard.[/bold green] "
                r"Paste it into the chat yourself, or press \[b] to start a new chat."
            )
    tail = (" The message was copied to the clipboard: paste it into the chat yourself, or start a new chat or pick "
            "another one." if copied else " Start a new chat, or pick another one.")
    session.chat_log.add("notice", error + tail, actions=["resend"])


def _handle_inbound_text(text: str, session: RelaySession, source: str = "clipboard") -> None:
    """Act on a message from the chat.

    ``source`` is "clipboard" (the watcher), "browser" (the extension read it from the chat) or "manual"
    ([p] and [m], which always run even if the same JSON was handled moments ago).
    """
    runner, relay_state, chat_log = session.runner, session.relay_state, session.chat_log
    parsed = parse_relay_message(text, from_chat=source == "browser")
    if parsed.kind == "ignored":
        if source == "browser":
            _print_chat_answer(text)
            chat_log.add("assistant", text.strip())
            console.print(r"[dim]Reply complete (no tool call). Press \[t] to give it a follow-up task.[/dim]")
        elif source == "manual":
            console.print("[yellow]Clipboard text does not contain a relay tool_calls JSON block.[/yellow]")
        else:
            console.print("[dim]Clipboard updated (plain text, no tool_calls JSON — still watching).[/dim]")
        return

    relay_state.mark_processed(text)
    # A copy of a reply that already ran here falls through to the duplicate check below.
    if source == "clipboard" and not session.autopilot.recently_handled(parsed.raw_json):
        if session.autopilot.from_other_chat(parsed.raw_json):
            console.print("[dim]Skipped the copied reply: it comes from another terminal's chat, which handles it.[/dim]")
            return
        if not _is_for_this_terminal(session, parsed.session, source):
            return
    if source != "manual" and session.autopilot.seen_from_other_source(parsed.raw_json, source):
        console.print("[dim]Skipped a second copy of the last reply (it came from both the chat tab and the clipboard).[/dim]")
        return

    if parsed.kind == "parse_error":
        err = parsed.error or "Unknown JSON parse error"
        console.print(Panel(Text(err), title="Relay JSON parse error", border_style="red"))
        chat_log.add("notice", f"Could not read the chat's tool calls: {err}")
        correction = format_parse_error(err, runner.ctx.session_tag)
        session.parse_errors_in_row += 1
        if source == "browser" and session.parse_errors_in_row > MAX_AUTO_PARSE_RETRIES:
            relay_state.publish_outbound(correction)
            console.print(
                f"[yellow]The chat sent malformed JSON {session.parse_errors_in_row} times in a row, so the correction "
                "request was copied to the clipboard instead of sent. Paste it into the chat if you want another try.[/yellow]"
            )
            return
        _deliver(session, correction, "a request to fix the JSON", automatic=source == "browser")
        return

    session.parse_errors_in_row = 0
    if parsed.kind == "final_answer":
        _print_chat_answer(parsed.final_answer or "", title="Final answer")
        chat_log.add("assistant", (parsed.final_answer or "").strip(), final=True)
        return

    # parsed.kind == "tool_calls"
    if parsed.thought:
        console.print(f"[bold cyan]Tool note:[/bold cyan] {escape(parsed.thought)}")
    for warn in parsed.warnings:
        console.print(f"[yellow]Parser note:[/yellow] {escape(warn)}")

    # The chat view follows the batch call by call.
    calls_view = [_chat_call(c, status="pending") for c in parsed.tool_calls]
    tool_entry = chat_log.add("tool", parsed.thought or "", state="running", calls=list(calls_view))

    def confirm(call: ToolCall, spec: ToolSpec, assessment: SafetyAssessment, index: int, total: int) -> str:
        return _ask_approval(session, call, spec, assessment, index, total)

    def on_start(index: int, call: ToolCall, asked: bool) -> None:
        if not asked:
            console.print(Text.assemble("  ", ("▶ auto-run ", "green"), (call.tool, "bold"), " ", _chat_call(call)["args"]))
        if call.tool == "browser_pick":
            console.print("    [cyan]Waiting for you to click an element in Chrome (Esc in the page cancels)…[/cyan]")
        calls_view[index - 1] = _chat_call(call, status="running")
        chat_log.update(tool_entry, calls=list(calls_view))

    def on_finish(index: int, outcome: ToolCallOutcome) -> None:
        calls_view[index - 1] = _chat_call(outcome.call, status=outcome.status, ms=outcome.duration_ms)
        chat_log.update(tool_entry, calls=list(calls_view))

    outcomes = runner.execute_batch(parsed.tool_calls, confirm_fn=confirm, thought=parsed.thought,
                                    on_start=on_start, on_finish=on_finish)
    chat_log.update(tool_entry, state="done")

    summary_table = Table(box=box.SIMPLE, show_header=True)
    summary_table.add_column("ID", style="dim")
    summary_table.add_column("Tool", style="bold")
    summary_table.add_column("Status")
    summary_table.add_column("Time", justify="right")
    for out in outcomes:
        st_color = {"ok": "green", "error": "red", "denied": "yellow"}[out.status]
        summary_table.add_row(
            out.call.id,
            out.call.tool,
            f"[{st_color}]{out.status.upper()}[/{st_color}]",
            f"{out.duration_ms}ms",
        )
    console.print(summary_table)

    result_block = format_tool_results(outcomes, runner.ctx)
    images = tuple(
        Path(path)
        for out in outcomes if out.call.tool == "image_view" and out.status == "ok"
        for path in out.artifacts
    )
    via = _deliver(session, result_block, "[WINDOWS TOOL RESULT]", automatic=source == "browser", images=images)
    chat_log.update(tool_entry, delivery=via)

    if any(out.call.tool == "win_screenshot" and out.artifacts for out in outcomes):
        console.print(r"[cyan]Screenshot saved. Press \[i] to copy it, or the chat can request image_view.[/cyan]")


def _format_followup_task(task: str, ctx: ExecutionContext) -> str:
    session = f" | session: {ctx.session_tag}" if ctx.session_tag else ""
    return f"{USER_TASK_HEADER}\ncwd: `{ctx.cwd.as_posix()}`{session}\n\n{task.strip()}"


def _chat_call(call: ToolCall, **result: Any) -> dict[str, Any]:
    """One tool call as the web UI's chat lists it."""
    args = json.dumps(call.args, ensure_ascii=False)
    return {"tool": call.tool, "args": args if len(args) <= 240 else args[:239] + "…", **result}


def _web_approvals(session: RelaySession) -> bool:
    """Whether the web UI is running and the terminal can wait for its answer and for keys at the same time."""
    return session.workspace_ui is not None and _can_poll_keyboard()


def _ask_approval(
    session: RelaySession, call: ToolCall, spec: ToolSpec, assessment: SafetyAssessment, index: int, total: int
) -> str:
    """Ask for approval in the terminal and on a card in the web UI's chat. The first answer counts.

    The web UI can answer only while it runs and the terminal can be polled without blocking, and it can
    only deny a high-risk call: approving one still takes the terminal.
    """
    chat_log = session.chat_log
    options = ["yes", "no"]
    if assessment.allow_session_trust:
        options.append("always")
    if total > 1 and index < total and not assessment.high_danger:
        options.append("batch")
    web = _web_approvals(session)
    args = json.dumps(call.args, indent=2, ensure_ascii=False)
    entry = chat_log.ask(
        options=["no"] if assessment.high_danger else options, web=web,
        tool=call.tool, risk=spec.risk.value, index=index, total=total,
        args=args if len(args) <= MAX_APPROVAL_ARGS else args[:MAX_APPROVAL_ARGS - 1] + "…",
        reasons=assessment.reasons, preview=assessment.preview or "", high_danger=assessment.high_danger,
    )
    answered_on_web = False

    def web_answer() -> str | None:
        nonlocal answered_on_web
        decision = chat_log.answer_for(entry)
        answered_on_web = decision is not None
        return decision

    decision = _prompt_confirmation(call, spec, assessment, index, total, web_answer if web else None)
    chat_log.resolve(entry, decision, by="web" if answered_on_web else "terminal")
    return decision


def _set_mode(session: RelaySession, value: str) -> None:
    """Switch the approval mode, from [a] in the terminal or from the web UI, and note it in the chat."""
    try:
        mode = ApprovalMode(value)
    except ValueError:
        raise ValueError("Choose one of the listed approval modes.") from None
    if session.runner.mode is not mode:
        session.runner.mode = mode
        name, note = _MODES[mode]
        session.chat_log.add("notice", f"Approval mode: {name}. {note}")


def _announce_mode(session: RelaySession) -> None:
    """Report a mode change in the terminal, including one made in the web UI."""
    mode = session.runner.mode
    if mode is not session.mode_shown:
        session.mode_shown = mode
        console.print(f"[yellow]Approval mode: {mode.value}[/yellow] [dim]({_MODES[mode][1]})[/dim]")


def _chat_status(session: RelaySession) -> dict[str, Any]:
    """How a message typed in the web UI reaches the chat, for the chat view's header."""
    ap = session.autopilot
    via, until = "clipboard", "Until then, messages are copied to the clipboard."
    if ap.provider == "clipboard" or ap.bridge is None:
        label = "Messages are copied to the clipboard. Paste each one into your chat."
    elif not session.auto_watch:
        label = (f"Messages are copied to the clipboard: typing into {ap.name} needs chatcode's clipboard watch, "
                 "which --manual turns off.")
    elif not ap.enabled:
        label = "The browser autopilot is paused, so messages are copied to the clipboard."
    elif ap.extension_too_old:
        label = f"Reload the chatcode bridge extension in chrome://extensions to type into {ap.name}. {until}"
    elif not ap.available:
        label = f"Waiting for the chatcode bridge extension to connect. {until}"
    elif ap.provider == "web" and ap.tab_id is None:
        label = f"No {ap.name} chat is open yet: start a new chat to open one. {until}"
    else:
        via, label = "browser", f"Messages are typed into {ap.tab_title or ap.name}."
    if not session.auto_watch:
        label += " They are sent after your next terminal command."
    pending = session.chat_log.pending_target()
    target = ap.target
    waiting = ap.waiting()
    return {"delivery": via, "label": label, "mode": session.runner.mode.value,
            "waiting": {"text": _waiting_text(ap.name, waiting), "can_finish": waiting["can_finish"]} if waiting else None,
            "actions": _web_actions(session),
            "paused": not ap.enabled and _can_switch_autopilot(session) is None,
            "modes": [[mode.value, name, note] for mode, (name, note) in _MODES.items()],
            "target": target.id, "target_name": target.name,
            "target_pending": pending.id if pending is not None else None,
            "custom": {"url": target.url, "selectors": target.selectors} if target.id == "custom" else None,
            "targets": [list(choice) for choice in chat_targets.CHOICES]}


def _apply_target(session: RelaySession, target: ChatTarget, *, start_chat: bool = True) -> None:
    """Switch to the chat picked in the web UI, remember it for the next run, and open a relay chat there.

    The relay chat starts with the bootstrap prompt, as [b] would. ``start_chat`` is False before the first task,
    whose bootstrap goes to the new chat anyway.
    """
    ap, ctx = session.autopilot, session.runner.ctx
    if target == ap.target:
        return
    ap.switch(target, enabled=ctx.bridge is not None and session.auto_watch)
    if ctx.bridge is not None:
        ctx.bridge.set_chat_provider(target.provider)
    if session.target_file is not None:
        chat_targets.save(session.target_file, target)
    console.print(f"[cyan]Chat: {escape(target.name)}[/cyan] [dim](picked in the web UI)[/dim]")
    if target.provider == "clipboard":
        session.chat_log.add("notice", "Chat: Clipboard. Messages are copied for you to paste into your chat. "
                                       "New chat copies the setup prompt for a new conversation.")
        return
    session.chat_log.add("notice", f"Chat: {target.name}.")
    if start_chat:
        prompt = build_bootstrap_prompt(get_all_tools(), ctx)
        via = _deliver(session, prompt, f"the bootstrap prompt (new {target.name} chat)", new_chat=True)
        session.chat_log.add("user", "", state=via, new_chat=True)


def _deliver_web_messages(session: RelaySession) -> None:
    """Send the messages typed in the web UI's chat, in order, as [t] and [b] would, and make its chat switches."""
    _announce_mode(session)
    if session.chat_log.take_finish():
        _use_answer_so_far(session)
    for action in session.chat_log.take_actions():
        _web_action(session, action)
    ctx = session.runner.ctx
    while True:
        target = session.chat_log.take_switch()
        if target is not None:
            _apply_target(session, target)
            continue
        queued = session.chat_log.take()
        if not queued:
            return
        for entry_id, text, new_chat in queued:
            console.print(Text.assemble(("Web UI: ", "bold cyan"), text or "start a new chat"))
            if new_chat:
                prompt = build_bootstrap_prompt(get_all_tools(), ctx, task=text or None)
                via = _deliver(session, prompt, "the bootstrap prompt (new chat)", new_chat=True)
            else:
                via = _deliver(session, _format_followup_task(text, ctx), "your task")
            session.chat_log.update(entry_id, state=via)


def _can_switch_autopilot(session: RelaySession) -> str | None:
    """Why the browser autopilot cannot be turned on here, or None if it can."""
    if not session.auto_watch:
        return "The browser autopilot needs the clipboard watch: run chatcode in a terminal without --manual."
    if session.autopilot.bridge is None:
        return "The Chrome bridge is off (--no-bridge), so messages go through the clipboard."
    if session.autopilot.provider == "clipboard":
        return "Messages go through the clipboard. To have them typed in, pick a chat in the web UI's chat view."
    return None


def _switch_autopilot(session: RelaySession, enable: bool) -> str:
    """Turn the browser autopilot on or off, as [g] does, and send the message held while it was paused.

    Returns what happened, for the web UI's chat view.
    """
    ap = session.autopilot
    why_not = _can_switch_autopilot(session)
    if why_not is not None:
        console.print(f"[yellow]{escape(why_not)}[/yellow]")
        return why_not
    ap.enabled = enable
    ap.auto_turns = 0
    held, session.held_outbound = session.held_outbound, None
    if not enable:
        console.print("[yellow]browser autopilot off: messages go through the clipboard again.[/yellow]")
        return "Browser autopilot off: messages are copied to the clipboard."
    console.print("[green]Browser autopilot on.[/green]")
    message = f"Browser autopilot on: messages are typed into {ap.name} again."
    if not ap.available:
        console.print("[dim]Connect or reload the Chrome extension to use the selected adapter.[/dim]")
        message += " Connect or reload the Chrome extension to use it."
    if held is not None:
        text, what, images = held
        _deliver(session, text, what, images=images)
    return message


# What the web UI's chat view can ask for when something went wrong, as the terminal's keys do.
WEB_ACTIONS = {
    "resend": "Send the last message again",
    "copy": "Copy the last message to the clipboard",
    "clipboard": "Run the tool calls on the clipboard",
    "resume": "Turn the browser autopilot on",
    "pause": "Turn the browser autopilot off",
}


def _web_actions(session: RelaySession) -> list[list[str]]:
    """The actions that make sense now, as [action, label], for the chat view's recovery menu."""
    ap, last = session.autopilot, session.relay_state.last_outbound_text
    available = {
        "resend": bool(last) and ap.waiting() is None,
        "copy": bool(last),
        "clipboard": True,
        "resume": not ap.enabled and _can_switch_autopilot(session) is None,
        "pause": ap.enabled and _can_switch_autopilot(session) is None,
    }
    return [[action, label] for action, label in WEB_ACTIONS.items() if available[action]]


def _web_action(session: RelaySession, action: str) -> None:
    """Do what the chat view's recovery menu asked: [r], [p] and [g] from the web UI, or send the last message again."""
    ap, relay_state, chat_log = session.autopilot, session.relay_state, session.chat_log
    console.print(Text.assemble(("Web UI: ", "bold cyan"), WEB_ACTIONS.get(action, action)))
    last = relay_state.last_outbound_text
    if action in ("resend", "copy") and not last:
        chat_log.add("notice", "Nothing has been sent to the chat yet.")
    elif action == "resend":
        # A startup prompt starts a new chat again; anything else goes to the chat it was meant for.
        typing = ap.active
        via = _deliver(session, last, "the last message again", new_chat=last.lstrip().startswith(BOOTSTRAP_HEADER))
        if via == "browser":
            chat_log.add("notice", f"Sent the last message to {ap.name} again.")
        elif typing:
            pass  # typing it in failed, and _deliver has said why
        elif via == "clipboard":
            chat_log.add("notice", "Copied the last message to the clipboard: paste it into the chat.")
        else:
            chat_log.add("notice", "Could not copy the last message to the clipboard: copy it from the terminal.")
    elif action == "copy":
        try:
            relay_state.publish_outbound(last)
        except clipboard.ClipboardError as exc:
            chat_log.add("notice", f"Could not copy the last message: {exc}")
        else:
            console.print("[green]✓ Re-copied last outbound message to clipboard.[/green]")
            chat_log.add("notice", f"Copied the last message ({len(last):,} characters) to the clipboard.")
    elif action == "clipboard":
        try:
            text = clipboard.get_text()
        except clipboard.ClipboardError as exc:
            chat_log.add("notice", f"Could not read the clipboard: {exc}")
            return
        if not text or parse_relay_message(text).kind == "ignored":
            chat_log.add("notice", "The clipboard has no tool calls. Copy the chat's answer, then try again.")
            return
        _handle_inbound_text(text, session, source="manual")
    elif action in ("resume", "pause"):
        chat_log.add("notice", _switch_autopilot(session, action == "resume"))


def _use_answer_so_far(session: RelaySession) -> None:
    """The web UI's "Use the answer so far": the chat page sends the answer it shows now, finished or not."""
    ap = session.autopilot
    waiting = ap.waiting()
    if waiting is None:
        return  # the answer came in meanwhile
    try:
        ap.finish_now()
    except BridgeError as exc:
        report = waiting["report"] or {}
        saved = report.get("text") if isinstance(report.get("text"), str) else ""
        if saved.strip():
            # The page no longer answers, but it reported this much of the answer before it stopped.
            notice = f"{exc} Using the answer it last reported ({len(saved):,} characters)."
        else:
            ap.pending_delivery = None
            notice = f"{exc} Copy the answer from the {ap.name} window yourself."
        console.print(f"[yellow]{escape(notice)}[/yellow]")
        session.chat_log.add("notice", notice)
        if saved.strip():
            _handle_chat_reply(session, {**report, "error": None})
        return
    console.print(f"[dim]Taking {escape(ap.name)}'s answer as it stands (Use the answer so far, in the web UI).[/dim]")


def _waiting_text(name: str, waiting: dict[str, Any]) -> str:
    """What the chat view says while the chat site's answer is awaited, from the page's last report."""
    seconds = int(waiting["seconds"])
    waited = f"{seconds // 60} min {seconds % 60:02d} s" if seconds >= 60 else f"{seconds} s"
    report = waiting["report"]
    if not waiting["reports"]:
        return f"Waiting for {name} to answer ({waited}). Reload the chatcode bridge extension to see its progress."
    if waiting["silent"] >= PROGRESS_SILENCE_SEC:
        if report is None:
            return (f"Waiting for {name} to answer ({waited}), but its page has not reported anything. "
                    f"Open the {name} window from the taskbar to see what it shows.")
        return (f"{name}'s page stopped reporting {int(waiting['silent'])} s ago: it may have reloaded. "
                f"Open the {name} window from the taskbar to see what it shows.")
    if report is None:
        return f"Waiting for {name} to answer ({waited})."
    chars = int(report.get("chars") or 0)
    if not chars:
        if report.get("busy"):
            return f"{name} is working on an answer ({waited}): no answer text on its page yet."
        return f"No answer from {name} on its page yet ({waited})."
    text = " ".join(str(report.get("text") or "").split())
    found = f' It starts: "{text[:100]}{"…" if len(text) > 100 else ""}"' if text else ""
    if report.get("busy"):
        return f"{name} is answering ({waited}): {chars:,} characters so far, and it shows a stop button.{found}"
    return (f"{name}'s answer has {chars:,} characters ({waited}). It counts as finished once it stops changing for "
            f"3 seconds.{found}")


def _read_multiline_from_stdin() -> str:
    console.print("[cyan]Paste the chat response below. Type [bold]END[/bold] on its own line when finished:[/cyan]")
    lines: list[str] = []
    while True:
        try:
            line = input()
        except EOFError:
            break
        if line.strip() == "END":
            break
        lines.append(line)
    return "\n".join(lines)


def _cycle_mode(current: ApprovalMode) -> ApprovalMode:
    order = list(_MODES)
    return order[(order.index(current) + 1) % len(order)]


def _print_autopilot_status(session: RelaySession) -> None:
    ap = session.autopilot
    if ap.provider == "clipboard":
        state = "[yellow]off[/yellow]: the web UI's chat view has Clipboard picked; pick a chat there to have messages typed in"
    elif ap.bridge is None:
        state = "[yellow]off[/yellow] (the Chrome bridge is off)"
    elif not ap.enabled:
        state = r"[yellow]off[/yellow] (\[g] turns it on); messages go through the clipboard"
    elif ap.extension_too_old:
        state = "[yellow]unavailable[/yellow]: click the extension's reload icon in chrome://extensions to update it"
    elif not ap.available:
        state = "[yellow]waiting for the Chrome extension[/yellow]; messages go through the clipboard meanwhile"
    elif ap.tab_id is None and ap.provider == "web":
        state = f"[green]on[/green] for {escape(ap.name)} [dim]({escape(ap.chat_url or '')})[/dim]; a new chat opens one"
    elif ap.tab_id is None:
        state = "[green]on[/green] for Gemini; the next message goes to the last Gemini tab"
    else:
        state = (f"[green]on[/green] for {escape(ap.name)}; relay chat: {escape(ap.tab_title or 'chat tab')} "
                 f"[dim]{escape(ap.chat_path or '')}[/dim]")
    console.print(f"[bold]browser autopilot:[/bold] {state}")
    if not ap.available or ap.provider != "gemini":
        return
    try:
        result = ap.bridge.request("neon.status", timeout=10)
    except BridgeError as exc:
        console.print(f"[dim]  Could not list the chat tabs: {escape(str(exc))}[/dim]")
        return
    tabs = result.get("tabs") if isinstance(result, dict) else None
    if not tabs:
        console.print("[dim]  No Gemini tab is open; the next message opens one.[/dim]")
    for tab in tabs or []:
        if tab.get("error"):
            detail = f"[red]{escape(str(tab['error']))}[/red]"
        elif not tab.get("ready"):
            detail = "[yellow]prompt box not found (signed out, or still loading?)[/yellow]"
        else:
            detail = "[green]ready[/green]" + (" [cyan](Writing)[/cyan]" if tab.get("generating") else "")
        if tab.get("in_use_by"):
            detail += f" [dim](used by the terminal in {escape(str(tab['in_use_by']))})[/dim]"
        console.print(
            f"  [dim]tab {escape(str(tab.get('id')))}[/dim] {escape(str(tab.get('title') or ''))} "
            f"[dim]{escape(str(tab.get('chat_path') or ''))}[/dim] {detail}"
        )


def _handle_command_action(key: str, session: RelaySession) -> bool:
    """Handle one interactive shortcut command. Returns False to quit."""
    runner, relay_state, ap = session.runner, session.relay_state, session.autopilot
    if key == "q":
        return False

    if key == "w":
        _open_web_ui(session)
        return True

    if key in {"h", "?"}:
        _print_shortcuts(session.auto_watch)
        console.print(f"[dim]Audit log: {runner.log_path.as_posix()}[/dim]")
        return True

    if key == "s":
        _print_tools_table()
        console.print(
            f"[bold]Session Stats:[/bold] turns={runner.total_turns}, calls={runner.total_calls}, "
            f"denied={runner.total_denied}, errors={runner.total_errors}, "
            f"trusted_tools={sorted(runner.session_trusted_tools) or 'none'}"
        )
        bridge = runner.ctx.bridge
        if bridge is None:
            console.print("[bold]Chrome bridge:[/bold] off")
        elif bridge.is_connected:
            info = bridge.client_info or {}
            console.print(
                f"[bold]Chrome bridge:[/bold] {bridge.url} [green]connected[/green] "
                f"(extension v{escape(str(info.get('extension_version')))})"
            )
        else:
            console.print(f"[bold]Chrome bridge:[/bold] {bridge.url} [yellow]waiting for extension[/yellow]")
        if runner.ctx.session_tag:
            console.print(f"[bold]Session:[/bold] {escape(runner.ctx.session_tag)}")
        others = _other_terminals(session)
        if others:
            listed = ", ".join(_describe_terminal(other) for other in others)
            console.print(f"[bold]Other terminals:[/bold] {escape(listed)}")
        _print_autopilot_status(session)
        console.print(f"[dim]Log file: {runner.log_path.as_posix()}[/dim]")
        return True

    if key == "t":
        _flush_keyboard_buffer()
        task = input("Task / follow-up (blank to cancel): ").strip()
        if task:
            via = _deliver(session, _format_followup_task(task, runner.ctx), "your task")
            session.chat_log.add("user", task, state=via)
        return True

    if key == "b":
        _flush_keyboard_buffer()
        task = input("First task (Enter to skip): ").strip()
        prompt = build_bootstrap_prompt(get_all_tools(), runner.ctx, task=task or None)
        via = _deliver(session, prompt, "the bootstrap prompt (new chat)", new_chat=True)
        session.chat_log.add("user", task, state=via, new_chat=True)
        return True

    if key == "r":
        if not relay_state.last_outbound_text:
            console.print("[yellow]Nothing outbound has been copied yet in this session.[/yellow]")
        else:
            relay_state.publish_outbound(relay_state.last_outbound_text)
            console.print("[green]✓ Re-copied last outbound message to clipboard.[/green]")
        return True

    if key == "i":
        if not runner.last_artifacts:
            console.print("[yellow]No image preview or screenshot available in this session.[/yellow]")
            return True
        img_path = Path(runner.last_artifacts[-1])
        if len(runner.last_artifacts) > 1:
            for index, artifact in enumerate(runner.last_artifacts, 1):
                console.print(Text(f"  {index}. {Path(artifact).name}"))
            choice = input("Image number (blank to cancel): ").strip()
            try:
                index = int(choice)
            except ValueError:
                return True
            if not 1 <= index <= len(runner.last_artifacts):
                return True
            img_path = Path(runner.last_artifacts[index - 1])
        try:
            clipboard.set_image_file(img_path)
        except (OSError, clipboard.ClipboardError) as exc:
            console.print(Text(f"Could not copy {img_path.name}: {exc}", style="red"))
            return True
        relay_state.sync_sequence()
        console.print(
            f"[green]✓ Copied image ({escape(img_path.name)}) to clipboard! "
            r"Paste into the chat with Ctrl+V, then press \[r] to restore text result.[/green]"
        )
        return True

    if key == "e":
        bridge = runner.ctx.bridge
        picked = bridge.last_picked if bridge is not None else None
        if not picked:
            console.print(
                "[yellow]No element picked yet. In Chrome, click the chatcode bridge icon → Pick an element "
                "(or press Alt+Shift+P).[/yellow]"
            )
            return True
        # Not sent: the user adds their question about the element first.
        _deliver(session, format_picked_element_message(picked), "the picked element", submit=False)
        return True

    if key == "p":
        try:
            text = clipboard.get_text()
        except clipboard.ClipboardError as exc:
            console.print(f"[red]Clipboard error: {exc}[/red]")
            return True
        if not text:
            console.print("[yellow]Clipboard has no text right now.[/yellow]")
            return True
        _handle_inbound_text(text, session, source="manual")
        return True

    if key == "m":
        _flush_keyboard_buffer()
        pasted = _read_multiline_from_stdin()
        if pasted.strip():
            _handle_inbound_text(pasted, session, source="manual")
        return True

    if key == "g":
        _switch_autopilot(session, not ap.enabled)
        return True

    if key == "a":
        _set_mode(session, _cycle_mode(runner.mode))
        _announce_mode(session)
        return True

    if key == "c":
        _flush_keyboard_buffer()
        new_dir = input(f"New working directory (current: {runner.ctx.cwd}): ").strip().strip('"')
        if new_dir:
            p = Path(new_dir).expanduser().resolve()
            if p.is_dir():
                runner.ctx.cwd = p
                console.print(f"[green]✓ Changed active cwd to: {p.as_posix()}[/green]")
                # The session tag stays: the chat already uses it. Only the folder shown to others changes.
                if session.registry is not None:
                    session.registry.update(folder=p.as_posix())
                if runner.ctx.bridge is not None:
                    runner.ctx.bridge.set_folder(p.as_posix())
                if session.workspace_ui is not None:
                    _open_web_ui(session, open_browser=False)  # the open page follows the new folder
            else:
                console.print(f"[red]Directory not found: {p}[/red]")
        return True

    return True


def get_app_data_dir() -> Path:
    """Return user-scoped runtime directory outside target git repos."""
    override = os.environ.get("WIN_GEMINI_DATA_DIR")
    if override and override.strip():
        return Path(override).expanduser().resolve()
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app and local_app.strip():
        return Path(local_app) / "win-gemini-cli"
    return Path.home() / ".win-gemini-cli"


def _find_install_source_dir(explicit: str | None = None) -> Path | None:
    if explicit:
        p = Path(explicit).expanduser().resolve()
        return p if (p / "install.bat").is_file() else None
    marker = get_app_data_dir() / "source_dir.txt"
    if marker.is_file():
        saved = Path(marker.read_text(encoding="utf-8").strip()).expanduser()
        if (saved / "install.bat").is_file():
            return saved
    repo_guess = Path(__file__).resolve().parents[2]
    if (repo_guess / "install.bat").is_file():
        return repo_guess
    return None


def _is_running_from_uv_tool_env() -> bool:
    norm = os.path.normcase(os.path.abspath(sys.prefix))
    return f"{os.sep}uv{os.sep}tools{os.sep}win-gemini-cli" in norm


def _run_self_update(source_arg: str | None) -> int:
    source_dir = _find_install_source_dir(source_arg)
    if source_dir is None:
        console.print(
            "[red]Could not locate install.bat source directory.[/red] "
            "Run [bold]install.bat --update[/bold] from the cloned folder or pass [bold]--source <path>[/bold]."
        )
        return 1
    installer = source_dir / "install.bat"
    console.print(f"[cyan]Running update from:[/cyan] {source_dir.as_posix()}")

    if not _is_running_from_uv_tool_env():
        proc = subprocess.run(["cmd.exe", "/c", str(installer), "--update", "--no-pause"])
        return proc.returncode

    # On Windows, running chatcode.exe locks uv\tools\win-gemini-cli\Scripts.
    # Pull git changes inline first, then hand off reinstall to a detached console after exit.
    if (source_dir / ".git").exists():
        pull = subprocess.run(["git", "-C", str(source_dir), "pull", "--ff-only"])
        if pull.returncode != 0:
            console.print("[red]git pull --ff-only failed. Resolve local changes first.[/red]")
            return pull.returncode

    cmd_body = f'timeout /t 1 /nobreak >nul & call "{installer}" --upgrade --no-pause || pause'
    subprocess.Popen(
        ["cmd.exe", "/c", "start", "chatcode update", "cmd.exe", "/c", cmd_body],
        creationflags=getattr(subprocess, "DETACHED_PROCESS", 0),
    )
    console.print(
        "[green]Launched updater window so Windows unlocks chatcode.exe while refreshing the install.[/green]"
    )
    return 0


def run_interactive_relay(args: argparse.Namespace) -> int:
    if args.update:
        return _run_self_update(args.source)

    start_cwd = Path(args.cwd).expanduser().resolve()
    if not start_cwd.is_dir():
        console.print(f"[red]Invalid --cwd directory: {start_cwd}[/red]")
        return 2
    if args.ui:
        return run_workspace(start_cwd, args.ui_port, open_browser=not args.no_open)

    data_dir = get_app_data_dir()
    ctx = ExecutionContext(
        cwd=start_cwd,
        captures_dir=data_dir / "captures",
        session_dir=data_dir / "logs",
    )
    mode = ApprovalMode(args.mode)
    tools = get_all_tools()
    auto_watch = (not args.manual) and (msvcrt is not None) and sys.stdin.isatty()

    if args.print_tools:
        _print_tools_table()
        return 0

    if args.print_prompt:
        ctx.session_tag = session_tag(start_cwd)
        print(build_bootstrap_prompt(tools, ctx, task=args.task))
        return 0

    registry = SessionRegistry(data_dir / "sessions")
    try:
        ctx.session_tag = registry.register(start_cwd).tag
        ctx.bridge = _start_bridge(args, ctx)
        if ctx.bridge is not None:
            registry.update(bridge_port=ctx.bridge.port)
        try:
            return _run_relay_session(args, ctx, mode, tools, auto_watch, registry)
        finally:
            # The bridge's connection threads are non-daemon: always stop it or the process cannot exit.
            if ctx.bridge is not None:
                ctx.bridge.stop()
    finally:
        registry.close()


def _start_bridge(args: argparse.Namespace, ctx: ExecutionContext) -> BrowserBridge | None:
    """Listen for the Chrome extension: on --bridge-port, or else on the first free port of the range it tries."""
    if args.no_bridge:
        return None
    origins = {extension_origin(DEFAULT_EXTENSION_ID), *args.bridge_allow_origin}
    fixed = args.bridge_port is not None
    bridge = BrowserBridge(
        port=args.bridge_port if fixed else DEFAULT_BRIDGE_PORT, allowed_origins=origins,
        chat_provider=chat_targets.load(_target_file()).provider, port_count=1 if fixed else BRIDGE_PORT_COUNT,
        folder=ctx.cwd.as_posix(), session=ctx.session_tag or "",
    )
    try:
        bridge.start()
    except OSError as exc:
        if fixed:
            where, fix = (f"127.0.0.1:{args.bridge_port}",
                          "Is another chatcode terminal using it? Leave out --bridge-port to take the next free port.")
        else:
            last = DEFAULT_BRIDGE_PORT + BRIDGE_PORT_COUNT - 1
            where, fix = (f"any port from 127.0.0.1:{DEFAULT_BRIDGE_PORT} to {last}",
                          f"Close a chatcode terminal, or use --bridge-port with a free port and set it as the "
                          "first port in the extension's popup.")
        console.print(f"[yellow]Chrome bridge off: cannot listen on {where} ({escape(str(exc.strerror or exc))}). {fix}[/yellow]")
        return None
    return bridge


def _wait_for_autopilot(session: RelaySession, timeout: float = 45.0) -> bool:
    """At startup, give the extension a moment to connect so the bootstrap can go straight into the chat."""
    ap = session.autopilot
    bridge = ap.bridge
    if not ap.enabled or bridge is None:
        return False
    if not bridge.is_connected:
        if not session.auto_watch or msvcrt is None:
            return False
        console.print(
            "[cyan]Waiting for the Chrome extension: switch to your chat tab or click the extension's icon to "
            "connect now (press any key to use the clipboard instead)…[/cyan]"
        )
        deadline = time.monotonic() + timeout
        while not bridge.is_connected:
            if time.monotonic() > deadline:
                console.print("[yellow]The extension did not connect, so the clipboard is used for now.[/yellow]")
                return False
            if msvcrt.kbhit():
                _flush_keyboard_buffer()
                return False
            time.sleep(0.1)
    _process_bridge_events(bridge)  # prints "connected" (and a hint if the extension is too old)
    if ap.extension_too_old:
        console.print("Reload the updated Chrome extension to enable the selected chat adapter.")
    return ap.active


def _run_relay_session(
    args: argparse.Namespace,
    ctx: ExecutionContext,
    mode: ApprovalMode,
    tools: list[ToolSpec],
    auto_watch: bool,
    registry: SessionRegistry | None = None,
) -> int:
    target_file = _target_file()
    autopilot = ChatAutopilot(
        ctx.bridge,
        target=chat_targets.load(target_file),  # picked in the web UI, last time
        # The autopilot needs the watch loop: in --manual mode replies would wait for the next command.
        enabled=ctx.bridge is not None and auto_watch and not args.no_autopilot,
        max_auto_turns=max(1, args.max_auto_turns),
    )
    _print_banner(ctx, mode, len(tools), auto_watch, ctx.bridge, autopilot,
                  registry.others() if registry is not None else None)

    session = RelaySession(
        runner=RelayRunner(ctx=ctx, mode=mode),
        relay_state=clipboard.ClipboardRelayState(),
        autopilot=autopilot,
        auto_watch=auto_watch,
        ui_port=args.ui_port,
        registry=registry,
        target_file=target_file,
    )

    try:
        if not args.no_ui:
            _open_web_ui(session, open_browser=not args.no_open)

        initial_task, web_entry = args.task, None
        if initial_task is None and not args.no_clipboard_init and sys.stdin.isatty():
            try:
                initial_task, web_entry = _read_first_task(session)
            except (EOFError, KeyboardInterrupt):
                return 0

        if not args.no_clipboard_init:
            bootstrap = build_bootstrap_prompt(tools, ctx, task=initial_task)
            _wait_for_autopilot(session)
            via = _deliver(session, bootstrap, "the bootstrap prompt (new chat)", new_chat=True)
            if web_entry is None:
                session.chat_log.add("user", initial_task or "", state=via, new_chat=True)
            else:
                session.chat_log.update(web_entry, state=via, new_chat=True)
            if via == "browser":
                console.print("Tool calls and approval requests appear here.")
            elif via == "clipboard":
                console.print(
                    "Send the prompt in the chat if it is still pending. Click [bold]Copy[/bold] on each JSON tool call."
                )
                if autopilot.provider == "web" and autopilot.enabled:
                    console.print(rf"[dim]Press \[b] to start a new {escape(autopilot.name)} chat once the extension is ready.[/dim]")
                elif autopilot.enabled:
                    console.print(
                        "[dim]Once the Chrome extension connects, chat replies are picked up from the chat tab "
                        "and the results typed back in, without copying.[/dim]"
                    )

        return _relay_commands(session)
    finally:
        session.close_workspace()


def _read_first_task(session: RelaySession) -> tuple[str | None, int | None]:
    """The first task: typed in the terminal or, if it is sent there first, in the web UI's chat.

    Returns the task (None to start without one) and, when it came from the web UI, its chat entry. Once a key is
    pressed the terminal's answer counts, and messages sent from the web UI meanwhile follow it.
    """
    if msvcrt is None or not session.auto_watch or session.workspace_ui is None:
        console.print("Enter your first task, or press [bold]Enter[/bold] to add one later.")
        return input("> ").strip() or None, None
    console.print("Enter your first task here or in the web UI's chat, or press [bold]Enter[/bold] to add one later.")
    sys.stdout.write("> ")
    sys.stdout.flush()
    # kbhit() leaves the key in the console buffer, so input() still gets it, with the console's own line editing.
    while not msvcrt.kbhit():
        if (target := session.chat_log.take_switch()) is not None:
            console.print()
            _apply_target(session, target, start_chat=False)  # the bootstrap goes there once the task is in
            sys.stdout.write("> ")
            sys.stdout.flush()
            continue
        if queued := session.chat_log.take(limit=1):
            entry_id, text, _ = queued[0]
            console.print()
            console.print(Text.assemble(("Web UI: ", "bold cyan"), text or "start a new chat"))
            return text or None, entry_id
        time.sleep(0.1)
    return input().strip() or None, None


def _relay_commands(session: RelaySession) -> int:
    auto_watch = session.auto_watch
    ctx = session.runner.ctx

    def on_chat_reply(data: dict[str, Any]) -> None:
        _handle_chat_reply(session, data)

    on_chat_progress = session.autopilot.note_progress

    _print_shortcuts(auto_watch)
    if auto_watch:
        console.print(r"[dim]Listening to Windows clipboard changes (Ctrl+C or \[q] to quit)...[/dim]")
        try:
            while True:
                _process_bridge_events(ctx.bridge, on_chat_reply, on_chat_progress)
                _deliver_web_messages(session)
                new_text = session.relay_state.poll_new_text()
                if new_text is not None:
                    _handle_inbound_text(new_text, session, source="clipboard")
                if msvcrt is not None and msvcrt.kbhit():
                    ch = msvcrt.getwch()
                    if ch in ("\x00", "\xe0"):
                        if msvcrt.kbhit():
                            msvcrt.getwch()
                        continue
                    if not _handle_command_action(ch.lower(), session):
                        break
                time.sleep(0.15)
        except KeyboardInterrupt:
            pass
    else:
        try:
            while True:
                _process_bridge_events(ctx.bridge, on_chat_reply, on_chat_progress)
                _deliver_web_messages(session)
                cmd = input("relay [p/m/t/b/r/i/e/g/a/c/s/w/h/q]> ").strip().lower()
                if not cmd:
                    continue
                if not _handle_command_action(cmd[0], session):
                    break
        except (EOFError, KeyboardInterrupt):
            pass

    console.print("\n[dim]Relay session closed.[/dim]")
    return 0


def _target_file() -> Path:
    """Where the chat picked in the web UI is kept between runs."""
    return get_app_data_dir() / "chat-target.json"


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="chatcode",
        description="Use Windows tools from a web chat. With the Chrome extension, chatcode types into Gemini, "
                    "or the chat picked in its web UI, itself; otherwise it relays through the clipboard.",
    )
    parser.add_argument("-t", "--task", default=None, help="Initial task to embed into the relay bootstrap prompt.")
    parser.add_argument("--cwd", default=str(Path.cwd()), help="Initial working directory for Windows tools.")
    ui = parser.add_mutually_exclusive_group()
    ui.add_argument("--ui", action="store_true", help="Open only the repository's source-control web UI, without a relay or chat.")
    ui.add_argument("--no-ui", action="store_true", help="Do not start the local web UI (source control and chat) with the relay.")
    parser.add_argument("--ui-port", type=int, default=0, help="Local web UI port (default: an available port).")
    parser.add_argument("--no-open", action="store_true", help="Print the web UI address without opening a browser.")
    parser.add_argument(
        "--mode",
        choices=[m.value for m in ApprovalMode],
        default=ApprovalMode.TIERED.value,
        help="Tool approval policy: tiered (default), ask-all, auto-safe, or auto "
             "(run every call without asking, except calls with a safety warning).",
    )
    parser.add_argument("--manual", action="store_true", help="Disable clipboard auto-watch and prompt manually.")
    parser.add_argument(
        "--no-clipboard-init",
        action="store_true",
        help="Do not automatically overwrite the clipboard with the bootstrap prompt on startup.",
    )
    env_port = os.environ.get("WIN_GEMINI_BRIDGE_PORT", "").strip()
    parser.add_argument(
        "--bridge-port",
        type=int,
        default=int(env_port) if env_port else None,
        help=f"Localhost port for the Chrome extension bridge (env WIN_GEMINI_BRIDGE_PORT). By default each terminal "
             f"takes the first free port from {DEFAULT_BRIDGE_PORT} to {DEFAULT_BRIDGE_PORT + BRIDGE_PORT_COUNT - 1}, "
             "and the extension connects to all of them.",
    )
    parser.add_argument("--no-bridge", action="store_true", help="Do not start the Chrome extension bridge.")
    parser.add_argument(
        "--no-autopilot",
        action="store_true",
        help="Start with the browser autopilot off: relay every message through the clipboard, and keep the Chrome "
             "extension for browser tools only. [g] turns the autopilot on.",
    )
    parser.add_argument(
        "--max-auto-turns",
        type=int,
        default=DEFAULT_MAX_AUTO_TURNS,
        metavar="N",
        help=f"Pause the browser autopilot after N tool-result turns in a row without you (default {DEFAULT_MAX_AUTO_TURNS}).",
    )
    parser.add_argument(
        "--bridge-allow-origin",
        action="append",
        default=[],
        metavar="ORIGIN",
        help="Extra WebSocket origin allowed to connect, e.g. chrome-extension://<id> for a re-keyed extension.",
    )
    parser.add_argument("--print-tools", action="store_true", help="Print available Windows tools and exit.")
    parser.add_argument("--print-prompt", action="store_true", help="Print the Turn-0 bootstrap prompt and exit.")
    parser.add_argument("--update", action="store_true", help="Pull and reinstall the latest chatcode via install.bat.")
    parser.add_argument("--source", default=None, help="Optional source directory for --update.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_stdio_utf8()
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    return run_interactive_relay(args)


if __name__ == "__main__":
    raise SystemExit(main())
