"""Interactive Windows Terminal UI and clipboard relay loop for web chats."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from rich import box
from rich.console import Console
from rich.markdown import Markdown
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from . import __version__, chat_targets, clipboard, context_menu, diagnostics, last_chats
from .autopilot import (
    CLOSED_TAB,
    DEFAULT_MAX_AUTO_TURNS,
    MAX_RECOVERY_ATTEMPTS,
    PROGRESS_SILENCE_SEC,
    RECOVERY_INTERVAL_SEC,
    STALL_ALERT_SEC,
    ChatAutopilot,
    preview_mime,
    reply_to_relay_text,
)
from .bridge import (
    BRIDGE_PORT_COUNT,
    DEFAULT_BRIDGE_PORT,
    DEFAULT_EXTENSION_ID,
    LINK_FEATURE,
    SELF_UPDATE_FEATURE,
    WINDOW_FEATURE,
    BridgeError,
    BrowserBridge,
    extension_origin,
)
from .chat_log import MAX_TEXT, ChatLog, answer_visuals
from .chat_targets import ChatTarget
from .last_chats import LastChat
from .markdown_view import markdown_html
from .models import ApprovalMode, ExecutionContext, RiskLevel, ToolCall, ToolCallOutcome, ToolSpec
from .protocol import (
    BOOTSTRAP_HEADER,
    PROTOCOL_VERSION,
    RECONNECT_HEADER,
    USER_TASK_HEADER,
    build_bootstrap_prompt,
    format_parse_error,
    format_relay_reminder,
    format_session_change,
    is_relay_prompt,
    prepare_tool_results,
    parse_relay_message,
    reinforce_gemini_relay,
    without_attachment,
)
from .runner import RelayRunner
from .safety import SafetyAssessment, is_read_only_command
from .sessions import COLOR_HEX, SessionInfo, SessionRegistry, session_color, session_tag
from .tools import get_all_tools
from .tools.browser import format_picked_element_message
from .tools.documents import pasted_image
from .tools.test_app import close_test_apps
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
    ApprovalMode.AUTO_GUARDED: ("Guarded Auto", "Tool calls run without asking, except calls with a safety warning."),
    ApprovalMode.AUTO: ("Auto", "All tool calls run without asking, including high-risk calls."),
}
# Each session color (sessions.COLORS) as the terminal shows it.
_RICH_COLORS = {"green": "green", "blue": "dodger_blue1", "purple": "medium_purple1", "orange": "dark_orange",
                "cyan": "cyan", "pink": "hot_pink", "yellow": "yellow"}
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
        if ctx.session_color:
            body.append(f"  ● {ctx.session_color}", style=f"bold {_RICH_COLORS.get(ctx.session_color, 'white')}")
    body.append("\n")
    if others:
        body.append("Other terminals: ", style="bold")
        body.append(", ".join(_describe_terminal(other) for other in others), style="bright_white")
        body.append("  (each runs only the tool calls tagged with its session)\n", style="dim")
    body.append("Approval mode: ", style="bold")
    body.append(f"{mode.value}", style="yellow")
    if mode is ApprovalMode.AUTO_GUARDED:
        body.append(" (asks only for calls with a safety warning)", style="dim")
    elif mode is ApprovalMode.AUTO:
        body.append(" (no approval prompts, including high-risk calls)", style="bold red")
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
    color = f", {info.color}" if info.color else ""
    return f"{info.folder} ({info.tag}{color}{port})"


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
    on_link: Callable[[str, dict[str, Any]], None] | None = None,
    on_chat_recheck: Callable[[dict[str, Any]], None] | None = None,
) -> None:
    """Surface connection changes and picks queued by the browser bridge thread; pass chat replies and links on."""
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
        elif event.kind == "chat_recheck":
            if on_chat_recheck is not None:
                on_chat_recheck({**data, "provider": "web"})
        elif event.kind in {"chat_linked", "chat_unlinked"}:
            if on_link is not None:
                on_link(event.kind, data)
        elif event.kind == "connected":
            console.print(
                f"[green]✓ Chrome extension connected[/green] [dim](chatcode bridge v{escape(str(data.get('extension_version')))})[/dim]"
            )
            if on_link is not None:
                on_link("connected", data)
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
        elif event.kind == "taken_over":
            console.print("[cyan]Chrome in another profile took this terminal over (Connect here, in the extension's "
                          "popup).[/cyan]")
        elif event.kind == "busy_rejected":
            console.print(
                "[yellow]chatcode bridge in another Chrome profile, or another browser, tried to connect too. This "
                "terminal stays with the one that connected first, and types only into chats there. Remove the "
                "extension from the profile you don't use for chats if you want to stop these attempts.[/yellow]"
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
class HeldReply:
    """Tool calls held back until the user says whether this terminal should run them."""

    text: str
    # "unlinked": from a chat not linked to this terminal; "tag": tagged for a session no terminal has; "repeat": the
    # batch that just ran here, sent again
    reason: str
    tag: str | None
    calls: int
    data: dict[str, Any] | None = None  # the extension's report, for a reply read from a chat tab


@dataclass
class RelaySession:
    """State of one interactive relay: tools, clipboard watcher and the browser autopilot."""

    runner: RelayRunner
    relay_state: clipboard.ClipboardRelayState
    autopilot: ChatAutopilot
    auto_watch: bool
    parse_errors_in_row: int = 0
    # An automatic protocol reminder went to Gemini, and no tool call has run since: it sends no second one.
    gemini_reminder_sent: bool = False
    # A message left on the clipboard when the autopilot paused itself; [g] sends it once resumed.
    held_outbound: tuple[str, str, tuple[Path, ...]] | None = None
    # Messages typed in the web UI while the chat worked on chatcode's last message, as (entry id, text, images): they
    # go with the next tool result, or on their own once the chat is done.
    held_messages: list[tuple[int, str, tuple[Path, ...]]] = field(default_factory=list)
    last_images: tuple[Path, ...] = ()
    testing_task: bool = False
    active_goal: str = ""
    compact_results: bool = True
    told_autopilot_off: bool = False
    share: bool = True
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
    # Tool calls from a chat not linked here, or tagged for another session, until the user decides.
    held_reply: HeldReply | None = None
    # The batch that ran here last, since the user's last message: its calls (without their ids), whether every one
    # succeeded, and when it ran. The same batch again straight after is held when it would change something.
    last_batch: tuple[str, bool, str] | None = None
    # Every batch that ran here this run (its calls without ids), with when: a copy of one of them is of an old answer.
    ran_batches: dict[str, str] = field(default_factory=dict)
    # The last batch's results as sent (message, attachments, the message without its .txt), for Gemini to get them
    # again when it asks for that batch again after an error; and whether it has since then.
    last_results: tuple[str, tuple[Path, ...], str | None] | None = None
    results_resent: bool = False
    # This terminal's last message for the chat waits on the clipboard for the user to paste: another terminal's
    # message copied over it is worth a warning.
    awaiting_paste: bool = False
    # Session tags this terminal answers to besides its own: those of chats whose calls the user ran here.
    accepted_tags: set[str] = field(default_factory=set)
    # The user linked a chat that is under way: their next message comes with the startup prompt.
    relink: bool = False
    # Where each folder's last conversation is kept between runs; this folder's, read once per folder; and what was
    # kept last, as (folder, address, title).
    chats_file: Path | None = None
    last_chat: LastChat | None = None
    last_chat_folder: str | None = None
    remembered: tuple[str, str, str] | None = None
    # False when another terminal in this folder was running at startup: the last chat is most likely that one's.
    resume_ok: bool = True
    # The version of the Chrome extension this terminal last said was out of step with it, so it says so once.
    extension_warned: str = ""
    # The last message, sent again once because it was found unsent in the chat's message box.
    unsent_resent: str = ""
    # The Chrome profile the extension connected from last (its "browser_id"): another one took the terminal over.
    browser_id: str = ""

    def __post_init__(self) -> None:
        self.chat_log.describe = lambda: _chat_status(self)
        self.chat_log.set_mode = lambda value: _set_mode(self, value)
        self.chat_log.check_target = chat_targets.parse_target
        self.chat_log.known_actions = frozenset(WEB_ACTIONS)
        self.chat_log.list_chats = lambda: _chat_tabs(self)
        self.chat_log.attach_image = lambda data: pasted_image(data, self.runner.ctx.captures_dir)
        self.mode_shown = self.runner.mode

    def close_workspace(self) -> None:
        if self.workspace_ui is not None:
            if self.share and self.registry:
                self.registry.update(shared_port=None, share_id="")
            self.workspace_ui.shutdown()
            self.workspace_ui.server_close()
            self.workspace_ui = None

    def changed_conversation(self) -> None:
        """Stop automatic follow-ups for the old chat and keep its images out of a resend."""
        self.active_goal = ""
        self.testing_task = False
        self.gemini_reminder_sent = False
        self.last_results = None
        self.held_outbound = None
        if self.last_images:
            self.last_images = ()
            self.relay_state.last_outbound_text = None


def _open_web_ui(session: RelaySession, *, open_browser: bool = True) -> None:
    """Serve the web UI for the current folder, reusing the running server when the folder has not changed.

    A server for another folder is replaced on the same port, so a page that is already open keeps working.
    """
    cwd = session.runner.ctx.cwd
    ui = session.workspace_ui
    if session.share and session.registry:
        from .remote_projects import remember
        remember(session.registry.directory.parent, cwd)
    try:
        if ui is None or ui.root != folder_root(cwd):
            port = ui.server_port if ui is not None else session.ui_port
            session.close_workspace()
            ui = session.workspace_ui = WorkspaceServer(cwd, port, chat=session.chat_log)
            if session.share and session.registry:
                import secrets
                ui.share_id = os.environ.pop("CHATCODE_LAUNCH_ID", "") or secrets.token_hex(16)
                session.registry.update(shared_port=ui.server_port, share_id=ui.share_id)
                console.print("[yellow]Remote enabled. Authorized devices can send tasks and answer approvals. Use --private to opt out.[/yellow]")
            threading.Thread(target=ui.serve_forever, name="web-ui", daemon=True).start()
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        console.print(f"[red]Could not start the web UI: {escape(str(exc))}[/red]")
        return
    if session.runner.ctx.bridge is not None:
        session.runner.ctx.bridge.set_ui_url(ui.url)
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
    plain: str | None = None,
    compact: bool = False,
) -> str:
    """Hand an outbound message to the chat: typed into the chat by the extension when possible, else the clipboard.

    ``automatic`` marks messages sent without the user stepping in (tool results, JSON corrections); they
    count toward the autopilot's limit of turns in a row. ``submit=False`` only fills the chat's prompt box.
    ``plain`` is the message as it reads without its text attachments: sent instead, once, when the chat page could
    not attach them and took the message back out of its box.
    Returns "browser", "clipboard" or "failed".
    """
    ap = session.autopilot
    session.last_images = images
    if new_chat:
        _drop_held_messages(session)
        task = text.partition("\n## Task\n")[2]
        session.active_goal = " ".join(task.split())[:240]
    if new_chat or (not automatic and text.startswith((BOOTSTRAP_HEADER, RECONNECT_HEADER, USER_TASK_HEADER))):
        session.gemini_reminder_sent = False
        session.last_batch = None  # the user may well ask for the same thing again
        _drop_held_repeat(session)
    if session.runner.ctx.test_loop:
        if text.startswith((BOOTSTRAP_HEADER, RECONNECT_HEADER)):
            session.testing_task = "\n## Task\n" in text
        elif text.startswith(USER_TASK_HEADER):
            session.testing_task = True
    if ap.provider == "gemini":
        text = reinforce_gemini_relay(text, compact=compact, goal=session.active_goal)
    check_draft = False
    browser_error = ""
    if ap.active and automatic and 0 < ap.max_auto_turns <= ap.auto_turns:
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
            while True:
                try:
                    receipt = ap.send(text, new_chat=new_chat, submit=submit, images=images)
                    break
                except BridgeError as exc:
                    # The page would not take the attachments and took the message back out of its box: it goes again
                    # without them, rather than waiting there for the user. The .txt first, whose saved file the chat
                    # can read with fs_read; then the pictures, with a word to the chat that they are missing.
                    if not images or exc.data.get("stage") != "attachments":
                        raise
                    files = tuple(path for path in images if preview_mime(path) == "text/plain")
                    if files and plain is not None:
                        console.print(f"[yellow]{escape(ap.name)} did not take the attached .txt: {escape(str(exc))}[/yellow]")
                        console.print("[dim]Sending the result without it. The chat can read the saved file with fs_read.[/dim]")
                        text, plain = plain, None
                        if ap.provider == "gemini":
                            text = reinforce_gemini_relay(text, compact=compact, goal=session.active_goal)
                        images = tuple(path for path in images if path not in files)
                    else:
                        _log_delivery(session, "attachments_dropped", error=str(exc), files=[path.name for path in images])
                        console.print(f"[yellow]{escape(ap.name)} did not take the attachments: {escape(str(exc))}[/yellow]")
                        console.print("[dim]Sending the message without them, and telling the chat they are missing.[/dim]")
                        session.chat_log.add("notice", f"{ap.name} did not take the {_count(len(images), 'attachment')} "
                                                       f"for this message, so chatcode sent it without them and told "
                                                       f"{ap.name} they are missing. ({exc})")
                        text += _missing_attachments_note(ap.name, images)
                        images = ()
                    session.last_images = images
        except BridgeError as exc:
            check_draft = True
            browser_error = str(exc)
            _log_delivery(session, "delivery_failed", error=browser_error, stage=str(exc.data.get("stage") or ""),
                          what=what, images=len(images))
            console.print(f"[yellow]Could not type into {escape(ap.name)}: {escape(browser_error)}[/yellow]")
        else:
            ap.auto_turns = ap.auto_turns + 1 if automatic else 0
            session.relay_state.remember_outbound(text)
            session.awaiting_paste = False
            if receipt.cleared_draft:
                _note_cleared_draft(session, receipt.cleared_draft)
            if images:
                _log_delivery(session, "attachments_sent", files=len(images), attached_by=receipt.attached_by,
                              unconfirmed=receipt.attachments_unconfirmed)
            if receipt.attachments_unconfirmed:
                note = (f"{ap.name} shows the message, but chatcode could not see its {_count(len(images), 'attachment')} "
                        "in the sent turn. chatcode is still waiting for the answer: if the chat says it cannot see "
                        "them, ask it to use another way to read them.")
                console.print(f"[yellow]{escape(note)}[/yellow]")
                session.chat_log.add("notice", note)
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
        session.awaiting_paste = False
        console.print(f"[red]Clipboard write failed: {escape(str(exc))}[/red]")
        console.print(Panel(Text(text), title="Copy Manually", border_style="yellow"))
        via = "failed"
    else:
        via = "clipboard"
        session.awaiting_paste = True
        console.print(f"[bold green]✓ Copied {escape(what)} ({len(text)} chars) to clipboard.[/bold green]")
        if check_draft:
            console.print("Check the latest chat turn and draft. If the text is missing, paste it with Ctrl+V.")
        else:
            console.print("Paste the text into the chat with Ctrl+V.")
    text_files = [path for path in images if preview_mime(path) == "text/plain"]
    if text_files:
        note = "Before sending, add any missing text files to the chat draft:\n" + "\n".join(str(path) for path in text_files)
        console.print(Text(note, style="cyan"))
        session.chat_log.add("notice", note)
    if len(images) > len(text_files):
        console.print(
            f"[cyan]This result includes {len(images) - len(text_files)} image preview(s). Before sending the draft, "
            r"use \[i] to copy each missing preview and paste it into the same message. \[r] restores the text.[/cyan]"
        )
    if browser_error:
        # The web UI's user may not be watching the terminal.
        fallback = (" The message was copied to the clipboard instead: check the chat, then paste it there if it is missing."
                    if via == "clipboard" else " Copy the message from the terminal.")
        if ap.recover_after is not None and ap.can_retrieve and ap.recover_text == text:
            fallback += (" Once it is in the chat, chatcode finds the answer below it by itself: there is no need to copy "
                         "the answer.")
        session.chat_log.add("notice", f"Could not type into {ap.name}: {browser_error}{fallback}",
                             actions=["retrieve", "resend", "show_chat"] if ap.can_retrieve else ["resend", "show_chat"] )
    return via


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


def _missing_attachments_note(site: str, files: tuple[Path, ...]) -> str:
    """What the chat is told when a message goes without the attachments its page would not take."""
    names = ", ".join(path.name for path in files)
    return (f"\n\nNote from chatcode: {site} did not take the {_count(len(files), 'attachment')} for this message "
            f"({names}), so they are not attached. You have not seen them.")


def _log_delivery(session: RelaySession, event: str, **data: Any) -> None:
    """Keep what happened to a message in the session log, as evidence for the next time a chat page halts the relay."""
    try:
        session.runner.log_event(event, site=session.autopilot.name, **data)
    except OSError:
        pass  # the log is for later: a full disk must not stop the message


def _note_cleared_draft(session: RelaySession, draft: str) -> None:
    """Say that the chat's message box held chatcode's own message, left unsent by an earlier run, and was cleared."""
    words = " ".join(draft.split())
    words = words if len(words) <= 120 else words[:119] + "\u2026"
    name = session.autopilot.name
    console.print(f"[dim]Replaced an unsent chatcode message left in {escape(name)}'s message box by an earlier run.[/dim]")
    session.chat_log.add("notice", f"{name}'s message box still held an unsent chatcode message from an earlier run "
                                   f"(\u201c{words}\u201d). chatcode replaced it with this one.")


def _print_chat_answer(text: str, title: str = "Chat reply", markdown: str = "") -> None:
    """Show the chat's answer in the terminal: formatted when the page gave it as Markdown, else as it is."""
    body = Markdown(markdown.strip()) if markdown.strip() else Text(text.strip() or "(empty reply)")
    console.print(Panel(body, title=title, border_style="green", box=box.ROUNDED))


def _other_terminals(session: RelaySession) -> list[SessionInfo]:
    return session.registry.others() if session.registry is not None else []


def _reply_verdict(session: RelaySession, tag: str | None, source: str, *, from_my_chat: bool = False) -> str:
    """Whether a reply from the chat runs here ("run"), is left to another terminal ("skip"), or waits for the user
    ("hold").

    The clipboard and the extension's replies reach every terminal. A reply runs here when it carries this
    terminal's session tag, or one the user accepted. A reply tagged for another running terminal is left to it. One
    tagged for a session that no terminal has was set up for another folder or an earlier run: it is held, and the
    user decides. An untagged reply runs when no other terminal runs, or when it came from this terminal's own chat
    tab. [p] and [m] ("manual") always run here.
    """
    mine = session.runner.ctx.session_tag
    if source == "manual" or (tag is not None and (tag == mine or tag in session.accepted_tags)):
        return "run"
    others = _other_terminals(session)
    owner = next((other for other in others if other.tag == tag), None) if tag else None
    if owner is None and tag is not None and mine:
        return "hold"
    if owner is None and (not others or from_my_chat):
        return "run"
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
    return "skip"


def _hold_reply(session: RelaySession, text: str, parsed: Any, reason: str, data: dict[str, Any] | None = None) -> None:
    """Keep tool calls from running until the user says so in the web UI: they may be meant for another terminal."""
    ap, ctx = session.autopilot, session.runner.ctx
    count = len(parsed.tool_calls)
    calls = f"{count} tool call{'' if count == 1 else 's'}"
    session.held_reply = HeldReply(text, reason, parsed.session, count, data)
    if reason == "unlinked":
        title = str(((data or {}).get("tab") or {}).get("title") or "").strip()
        chat = f"The {ap.name} chat \u201c{title}\u201d" if title else f"A {ap.name} chat"
        message = f"{chat} is not linked to this terminal, but it sent {calls}. They did not run."
        actions = ["link_held"]
    elif reason == "repeat":
        when = session.last_batch[2] if session.last_batch is not None else "just now"
        message = (f"The chat sent the same {calls} that ran here at {when} again. They change things, so they did not "
                   "run a second time. Run them again only if the chat means to repeat them; if it may not have seen "
                   "their results, send it the last message again.")
        actions = ["run_again", "resend"]
    else:
        message = (f"The chat sent {calls} for session `{parsed.session}`, not this terminal's `{ctx.session_tag}`: it "
                   "was set up for another folder or an earlier run. They did not run.")
        actions = ["run_held", "retag"]
    console.print(f"[bold red]{escape(message)}[/bold red]")
    console.print(r"[dim]Decide in the web UI's chat view (\[w] opens it), or copy the calls and press \[p] to run them here.[/dim]")
    session.chat_log.add("notice", message, actions=actions, alert=True)


# Desktop tools that only look, or hand the chat a file: running them twice changes nothing.
_LOOK_ONLY_DESKTOP_TOOLS = frozenset({"file_attach", "image_view", "win_screenshot"})


def _batch_signature(calls: list[ToolCall]) -> str:
    """A batch's calls without their ids: a chat that sends the same batch again may number it afresh."""
    return json.dumps([[call.tool, call.args] for call in calls], sort_keys=True, ensure_ascii=False, default=str)


def _changes_something(call: ToolCall, tool_map: dict[str, ToolSpec]) -> bool:
    """Whether running the call again could change something: edit a file again, commit again, click again."""
    spec = tool_map.get(call.tool)
    if (spec is None or spec.risk == RiskLevel.READ or call.tool in _LOOK_ONLY_DESKTOP_TOOLS
            or (call.tool == "win_ui" and call.args.get("action") == "list")):
        return False  # an unknown tool only fails
    if call.tool == "win_powershell":
        return not is_read_only_command(str(call.args.get("command", "")))
    return True


def _repeats_last_batch(session: RelaySession, calls: list[ToolCall]) -> bool:
    """The batch that just ran here, every call of it successfully, sent again with nothing from the user in between,
    and it changes something. A chat does that when it did not see the results (an attachment it could not read), or
    a page reported the same answer twice. Running it again could apply the same edits twice. A batch whose run failed
    in part may be a retry, and one that only reads does no harm, so those run."""
    last = session.last_batch
    return (last is not None and last[1] and last[0] == _batch_signature(calls)
            and any(_changes_something(call, session.runner.tool_map) for call in calls))


def _resend_results(session: RelaySession) -> None:
    """Gemini asked again for the batch that just ran, after its error and chatcode's "continue" or reminder: it lost
    their results to the error. It gets them again, once, rather than the calls running twice."""
    text, images, plain = session.last_results
    session.results_resent = True
    when = session.last_batch[2] if session.last_batch else "just now"
    notice = (f"After its error, Gemini asked again for the tool calls that ran here at {when}. They did not run a "
              "second time: Gemini gets their results again instead.")
    console.print(f"[yellow]{escape(notice)}[/yellow]")
    session.chat_log.add("notice", notice)
    _deliver(session, text, "the last results again", automatic=True, images=images, plain=plain)


def _copied_calls_refusal(session: RelaySession, parsed: Any) -> str:
    """Why tool calls copied while the extension reads this terminal's chat do not run by themselves, or "".

    The chat's answers come from its page then, so a copy is most likely the user's own, made for another reason: an
    earlier answer, or relay JSON found elsewhere (chatcode's own tests have some). A new batch tagged for this
    terminal still runs: the user copies it when the page could not be read."""
    when = session.ran_batches.get(_batch_signature(parsed.tool_calls))
    if when:
        return f"The copied tool calls already ran here at {when}: the copy is of an earlier answer. They did not run again."
    if not parsed.session and session.runner.ctx.session_tag:  # the startup prompt asked the chat for the tag
        return ("The copied tool calls have no session tag, and this terminal reads its chat's answers from the chat "
                "page, so they did not run.")
    return ""


_SESSION_IN_MESSAGE = re.compile(r"\bsession: `?([\w.-]+)")


def _note_clipboard_replaced(session: RelaySession, text: str) -> None:
    """Warn when another terminal's message for its chat was copied over this terminal's before the user pasted it.
    Pasted into this terminal's chat, it would tell that chat about another folder's work."""
    head = text.lstrip()[:400]
    if not session.awaiting_paste or not (is_relay_prompt(head) or head.startswith(USER_TASK_HEADER)):
        return
    session.awaiting_paste = False  # say it once
    match = _SESSION_IN_MESSAGE.search(head)
    other = next((info for info in _other_terminals(session) if match and info.tag == match.group(1)), None)
    who = f"The terminal in {other.folder} copied its message for its own chat" if other else \
        "Another chatcode message was copied"
    message = (f"{who} over this terminal's message, which was waiting on the clipboard for you to paste. Paste that "
               "one only into its own chat. If this terminal's message is not in its chat yet, copy it again first: "
               "press [r], or choose Copy the last message.")
    console.print(f"[bold yellow]{escape(message)}[/bold yellow]")
    session.chat_log.add("notice", message, actions=["copy"], alert=True)


def _drop_held_repeat(session: RelaySession) -> None:
    """Forget a repeated batch held back: the user answered the chat another way."""
    if session.held_reply is not None and session.held_reply.reason == "repeat":
        session.held_reply = None


def _report_handler_error(session: RelaySession, what: str, exc: Exception) -> None:
    """Say that handling one message hit a bug, and keep its traceback, so the session can go on without it."""
    summary = f"{type(exc).__name__}: {exc}"[:500]
    log = get_app_data_dir() / "errors.log"
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as fh:
            fh.write(f"--- {time.strftime('%Y-%m-%d %H:%M:%S')}  chatcode {__version__}, handling {what}\n")
            fh.write("".join(traceback.format_exception(exc)))
        where = f" Its traceback is in {log}."
    except OSError:
        where = ""
    console.print(f"[bold red]✗ chatcode hit a bug while handling {what} and skipped it:[/bold red] {escape(summary)}")
    console.print(f"[dim]The session is still running.{escape(where)}[/dim]")
    session.chat_log.add("notice", f"chatcode hit a bug while handling {what} and skipped it: {summary}.{where}")


def _handle_chat_reply(session: RelaySession, data: dict[str, Any]) -> None:
    """A finished reply in a relay conversation, reported by the extension's Gemini content script."""
    try:
        _act_on_chat_reply(session, data)
    except Exception as exc:  # a bug costs this reply, not the session
        _report_handler_error(session, "the chat's reply", exc)


# Gemini's canned replies when its own tools fail, such as "I seem to be encountering an error. Can I try something
# else for you?" and "I encountered an error doing what you asked. Could you try again?" (Dec 2026): a short reply
# that names an error and offers to try again or try something else.
_GEMINI_ERROR = re.compile(r"\b(?:encounter(?:ed|ing)? an error|ran into (?:an error|a problem)|something went wrong|"
                           r"having a hard time fulfilling)\b")
_GEMINI_ERROR_OFFER = re.compile(r"\b(?:try (?:it |that |this )?again|try your request again|something else)\b")


def _gemini_generic_error(text: str) -> bool:
    plain = " ".join(text.casefold().replace("’", "'").split())
    return len(plain) <= 160 and bool(_GEMINI_ERROR.search(plain) and _GEMINI_ERROR_OFFER.search(plain))


def _gemini_needs_relay_reminder(text: str) -> bool:
    """Recognize Gemini's explicit local-access denial or generic native error, not ordinary answers."""
    if _gemini_generic_error(text):
        return True
    plain = " ".join(text.casefold().replace("’", "'").split())
    denial = any(phrase in plain for phrase in (
        "i don't have direct access", "i do not have direct access", "i don't have access",
        "i do not have access", "i cannot access", "i can't access", "i cannot run commands",
        "i can't run commands", "i cannot execute commands", "i can't execute commands",
        "i'm unable to access", "i am unable to access", "i don't have the ability to",
        "i do not have the ability to",
    ))
    local = any(phrase in plain for phrase in ("local windows", "local pc", "local computer", "your computer",
                                                "your windows", "your local", "powershell", "local files"))
    return denial and local


def _act_on_chat_reply(session: RelaySession, data: dict[str, Any]) -> None:
    ap = session.autopilot
    if not ap.accepts_reply(data) or ap.is_stale(data):
        return
    if isinstance(data.get("error"), str) and data["error"].strip():
        if data.get("paused") is True:
            _chat_paused(session, data["error"].strip())
        elif data.get("timed_out") is True or _ANSWER_TIMED_OUT.search(data["error"]):
            _chat_still_answering(session, data["error"].strip())
        else:
            _chat_did_not_answer(session, data["error"].strip())
        return
    text = reply_to_relay_text(data)
    parsed = parse_relay_message(text, from_chat=True)
    ctx = session.runner.ctx
    # Extension 0.9+ names the terminal whose chat the tab shows. It knows best: the user may have just linked the tab
    # to another terminal, or this one, in its popup.
    owner = data.get("owner_session") if isinstance(data.get("owner_session"), str) else ""
    mine = owner == ctx.session_tag if owner else ap.owns_chat(data)
    verdict = _reply_verdict(session, parsed.session, "browser", from_my_chat=mine)
    if (owner and not mine) or verdict == "skip":
        ap.note_other_chat(parsed.raw_json)  # another terminal's conversation
        return
    if not ap.enabled:
        if not session.told_autopilot_off:
            session.told_autopilot_off = True
            console.print(
                r"[dim]The chat replied in Chrome, but the browser autopilot is off (\[g] turns it on); copy its JSON as usual.[/dim]"
            )
        return
    if not mine:
        # A Gemini conversation this terminal does not type into (other sites' replies answer its own messages).
        if ap.linked or verdict != "run":
            if parsed.kind == "tool_calls":
                _hold_reply(session, text, parsed, "unlinked", data)
            return  # an answer in another conversation is none of this terminal's business
        # This terminal has no chat yet, and this one answers a chatcode message: it becomes this terminal's chat.
        _link_from_reply(session, data, "it answered while this terminal had no chat", notice=False)
    elif verdict == "hold" and parsed.kind == "tool_calls":
        ap.note_reply(data)  # the chat has answered; what it asked for waits for the user
        _hold_reply(session, text, parsed, "tag", data)
        return
    ap.note_reply(data)
    markdown = data.get("markdown") if isinstance(data.get("markdown"), str) else ""
    if (ap.provider == "gemini" and ap.active and mine and data.get("answered_send") is True
            and parsed.kind == "ignored" and _gemini_needs_relay_reminder(text)):
        error = _gemini_generic_error(text)
        if session.gemini_reminder_sent:
            # Its answer to the reminder or "continue": one more would only loop. Shown as any answer, then the user
            # decides.
            _handle_inbound_text(text, session, source="browser", markdown=markdown)
            if not session.testing_task:
                notice = (f"Gemini {'replied with an error' if error else 'said it cannot reach this PC'} again, "
                          "after chatcode's automatic message. Nothing more was sent: send Gemini a message, or send "
                          "the last one again.")
                console.print(f"[yellow]{escape(notice)}[/yellow]")
                session.chat_log.add("notice", notice, actions=["resend"], alert=True)
            return
        _print_chat_answer(text, markdown=markdown)
        session.chat_log.add("assistant", (markdown or text).strip(), markdown=bool(markdown.strip()))
        session.gemini_reminder_sent = True
        if error:
            # What the user would type: "continue" gets Gemini going again, as a task with the relay reminder.
            notice = "Gemini replied with an error instead of carrying on. Sending “continue” for you."
            message, what = _format_followup_task("continue", ctx), "“continue”"
        else:
            notice = "Gemini appears to have lost the local relay context. Sending one automatic reminder."
            message, what = format_relay_reminder(ctx), "the local relay reminder"
        console.print(f"[yellow]{notice}[/yellow]")
        session.chat_log.add("notice", notice)
        _deliver(session, message, what, automatic=True)
        return
    _handle_inbound_text(text, session, source="browser", markdown=markdown, visuals=answer_visuals(data))


def _try_auto_recovery(session: RelaySession) -> None:
    ap = session.autopilot
    if not ap.auto_recovery_due():
        return
    try:
        data = ap.retrieve_answer()
    except BridgeError as exc:
        if _send_unsent(session, exc):
            return
        # Said when it changes, not at each look: the look goes on for up to 20 minutes.
        if str(exc) != ap.recovery_error:
            ap.recovery_error = str(exc)
            console.print(f"[dim]Looking for the answer without sending the message again "
                          f"({ap.recovery_attempts}/{MAX_RECOVERY_ATTEMPTS}): {escape(str(exc))}[/dim]")
        if ap.recovery_attempts >= MAX_RECOVERY_ATTEMPTS:
            # The last look: the relay waits for the user from here on, so they hear it, on the phone too.
            minutes = round(MAX_RECOVERY_ATTEMPTS * RECOVERY_INTERVAL_SEC / 60)
            _log_delivery(session, "recovery_gave_up", attempts=ap.recovery_attempts)
            reason = str(exc)[:300].rstrip()
            message = (f"chatcode looked for {ap.name}'s answer for {minutes} minutes without sending the message "
                       f"again, and stopped looking: {reason}{'' if reason.endswith('.') else '.'} Check the chat: if "
                       "it shows the answer, retry retrieving it. Send the message again only if the chat does not "
                       "have it.")
            console.print(f"[yellow]{escape(message)}[/yellow]")
            session.chat_log.add("notice", message, actions=["retrieve", "show_chat", "resend"], alert=True)
        return
    _log_delivery(session, "answer_recovered", attempt=ap.recovery_attempts)
    console.print("[green]Recovered the missing reply without resending the message.[/green]")
    _handle_chat_reply(session, data)


def _send_unsent(session: RelaySession, exc: BridgeError) -> bool:
    """Looking for the answer found the message itself still in the chat's message box: it never left. It is sent
    again, once, which asks nothing twice (the extension replaces its own unsent message). True if that was the
    case."""
    if exc.data.get("stage") != "in-box":
        return False
    ap = session.autopilot
    last = session.relay_state.last_outbound_text
    if not last:
        return False
    ap.unsent()
    if session.unsent_resent != last:
        session.unsent_resent = last
        _log_delivery(session, "unsent_message_resent", images=len(session.last_images))
        message = f"The last message was never sent: it was still in {ap.name}'s message box. Sending it again."
        console.print(f"[yellow]{escape(message)}[/yellow]")
        session.chat_log.add("notice", message)
        _deliver(session, last, "the unsent message again", images=session.last_images)
    else:
        message = (f"The last message is still unsent in {ap.name}'s message box, after sending it again once. "
                   f"Press Send in the {ap.name} window, or send the last message again.")
        console.print(f"[yellow]{escape(message)}[/yellow]")
        session.chat_log.add("notice", message, actions=["show_chat", "resend"], alert=True)
    return True


# What an extension before timed_out says when an answer did not finish while it watched.
_ANSWER_TIMED_OUT = re.compile(r"did not finish an answer within \d+ minutes")


def _chat_still_answering(session: RelaySession, error: str) -> None:
    """The page's watch ended before the answer finished: a long answer can take longer than the watch. The message
    is in the chat, so nothing is copied or sent again: chatcode looks for the answer below it from time to time, as
    after a failed delivery, and says so. Sending it again now would only find the chat still answering."""
    ap = session.autopilot
    ap.pending_delivery = None
    if ap.can_retrieve:
        # The looking starts now, in full: any looks while the page went quiet during the watch found it answering.
        ap.recover_after = time.monotonic() + PROGRESS_SILENCE_SEC
        ap.recovery_attempts, ap.recovery_error = 0, ""
        minutes = round(MAX_RECOVERY_ATTEMPTS * RECOVERY_INTERVAL_SEC / 60)
        tail = (f" chatcode stopped watching the answer as it comes, and now looks for it below the message every "
                f"{int(RECOVERY_INTERVAL_SEC)} seconds, for up to {minutes} minutes, without sending anything again.")
        actions = ["retrieve", "show_chat"]
    else:
        tail = (" Check the chat: once its answer is complete, copy it and run its tool calls from the clipboard. Send "
                "the message again only if the chat does not have it.")
        actions = ["show_chat", "clipboard", "resend"]
    _log_delivery(session, "answer_timed_out", error=error[:300], recovering=ap.can_retrieve)
    message = error[:1000] + tail
    console.print(f"[yellow]{escape(message)}[/yellow]")
    session.chat_log.add("notice", message, actions=actions)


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
    # The relay stops here until someone acts, so the phone hears about it too.
    session.chat_log.add("notice", error + tail, actions=["retrieve", "resend"] if session.autopilot.can_retrieve else ["resend"],
                         alert=True)


def _chat_paused(session: RelaySession, error: str) -> None:
    """The last message went from the chat page, and looking again found neither it nor an answer below it.

    That is weak evidence that the site refused it: a page nobody looks at may just not be drawing it. Sending it again
    could ask the same thing twice, so the relay pauses. Nothing is typed into the chat or copied for pasting, and
    automatic retrieval stops. The user can still retry retrieving the answer, which takes one only below this exact
    message, in the same conversation.
    """
    ap = session.autopilot
    ap.pending_delivery = None
    ap.recover_after = None
    error = error[:1000]
    console.print(f"[yellow]{escape(error)}[/yellow]")
    console.print(
        "[yellow]Paused: chatcode did not send the message again.[/yellow] [dim]Check the chat window. If it shows the "
        "message with an answer, retry retrieving the answer in the web UI's chat view "
        r"(\[w] opens it). Send the message again only if the chat does not have it.[/dim]"
    )
    tail = (" chatcode paused and did not send the message again. Check the chat: if it shows the message with an "
            "answer, retry retrieving the answer. Send the message again only if the chat does not have it.")
    actions = ["retrieve", "show_chat", "resend"] if ap.can_retrieve else ["show_chat", "resend"]
    session.chat_log.add("notice", error + tail, actions=actions, alert=True)


def _note_recheck(session: RelaySession, data: dict[str, Any]) -> None:
    """Log what the chat page showed when it looked again for this terminal's message, gone from the page.

    src/web-chat.js reports it before it carries on ("resumed") or pauses: whether the message and an answer to it
    were on the page before and after it scrolled the conversation to its end. The session log keeps it as evidence
    for the next time a chat site seems to drop a message.
    """
    ap = session.autopilot
    if not ap.accepts_reply(data):
        return

    def seen(side: Any) -> dict[str, Any]:
        side = side if isinstance(side, dict) else {}
        flags = {key: side.get(key) is True for key in ("prompt", "reply", "here", "busy", "in_box")}
        turns = side.get("turns")
        return {**flags, "turns": turns if isinstance(turns, int) and turns >= 0 else 0}

    def number(value: Any) -> int:
        return value if isinstance(value, int) and value >= 0 else 0

    before, after = seen(data.get("before")), seen(data.get("after"))
    resumed = data.get("outcome") == "resumed"
    hidden, scrolled = data.get("hidden") is True, data.get("scrolled") is True
    waited_ms = number(data.get("waited_ms"))
    session.runner.log_event(
        "chat_recheck", site=ap.name, chat_path=str(data.get("chat_path") or ""),
        delivery_id=str(data.get("delivery_id") or ""), outcome="resumed" if resumed else "paused", hidden=hidden,
        scrolled=scrolled, waited_ms=waited_ms, turns_at_send=number(data.get("turns_at_send")), before=before, after=after,
    )

    def described(side: dict[str, Any]) -> str:
        return (f"message {'shown' if side['prompt'] else 'missing'}, "
                f"answer {'shown' if side['reply'] else 'missing'}")

    how = ("in its hidden tab, scrolled to the end" if scrolled else "in its hidden tab, without scrolling" if hidden
           else "on screen, without scrolling")
    console.print(
        f"[dim]{escape(ap.name)} stopped showing the message, so chatcode looked again {how}. "
        f"Before: {described(before)}. After {waited_ms / 1000:.1f} s: {described(after)}. "
        f"{'Carrying on.' if resumed else 'Pausing.'} ({escape(session.runner.log_path.as_posix())})[/dim]"
    )


def _handle_inbound_text(text: str, session: RelaySession, source: str = "clipboard", markdown: str = "",
                         visuals: list[str] | None = None) -> None:
    """Act on a message from the chat.

    ``source`` is "clipboard" (the watcher), "browser" (the extension read it from the chat) or "manual"
    ([p] and [m], which always run even if the same JSON was handled moments ago). ``markdown`` is the same message
    as the chat page showed it, formatted (extension's "markdown"), for displaying the answer and any commentary before tool calls.
    """
    try:
        _act_on_inbound_text(text, session, source, markdown, visuals)
    except Exception as exc:  # copied text can be anything: a bug costs this message, not the session
        what = {"clipboard": "the copied text", "browser": "the chat's reply"}.get(source, "the pasted text")
        _report_handler_error(session, what, exc)


def _act_on_inbound_text(text: str, session: RelaySession, source: str, markdown: str = "",
                         visuals: list[str] | None = None) -> None:
    runner, relay_state, chat_log = session.runner, session.relay_state, session.chat_log
    if source == "clipboard":
        _note_clipboard_replaced(session, text)
    media = {"visuals": visuals} if visuals else {}
    parsed = parse_relay_message(text, from_chat=source == "browser")
    if source == "browser" or parsed.kind != "ignored":
        session.awaiting_paste = False  # the chat has answered
    if parsed.kind == "ignored":
        if source == "browser":
            _print_chat_answer(text, markdown=markdown)
            continuing = session.testing_task and session.autopilot.active
            if markdown.strip():
                chat_log.add("assistant", markdown.strip(), markdown=True, final=not continuing, **media)
            else:
                chat_log.add("assistant", text.strip(), final=not continuing, **media)
            if continuing:
                followup = _format_followup_task(
                    "Send the next tool calls, or return JSON with final_answer and the evidence or blocker.", runner.ctx)
                _deliver(session, followup, "the testing follow-up", automatic=True)
                return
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
        verdict = _reply_verdict(session, parsed.session, source)
        if verdict == "hold" and parsed.kind == "tool_calls":
            _hold_reply(session, text, parsed, "tag")
            return
        if verdict == "skip":
            return
    if source != "manual" and session.autopilot.seen_from_other_source(parsed.raw_json, source):
        console.print("[dim]Skipped a duplicate copy of a recently handled reply.[/dim]")
        return

    if parsed.kind == "parse_error":
        err = parsed.error or "Unknown JSON parse error"
        console.print(Panel(Text(err), title="Relay JSON parse error", border_style="red"))
        chat_log.add("notice", f"Could not read the chat's tool calls: {err}")
        correction = format_parse_error(err, runner.ctx.session_tag)
        session.parse_errors_in_row += 1
        if source == "browser" and session.parse_errors_in_row > MAX_AUTO_PARSE_RETRIES:
            session.last_images = ()
            relay_state.publish_outbound(correction)
            console.print(
                f"[yellow]The chat sent malformed JSON {session.parse_errors_in_row} times in a row, so the correction "
                "request was copied to the clipboard instead of sent. Paste it into the chat if you want another try.[/yellow]"
            )
            return
        _deliver(session, correction, "a request to fix the JSON", automatic=source == "browser")
        return

    session.parse_errors_in_row = 0
    if source == "clipboard" and session.autopilot.provider == "web" and session.autopilot.recover_text:
        session.autopilot.note_reply({})  # A valid copied reply has already reached the relay.
    if parsed.kind == "final_answer":
        session.testing_task = False
        _print_chat_answer(parsed.final_answer or "", title="Final answer")
        # The chat writes its final answer in Markdown, as it would on its page.
        chat_log.add("assistant", (parsed.final_answer or "").strip(), final=True, markdown=True, **media)
        return

    # parsed.kind == "tool_calls"
    refusal = _copied_calls_refusal(session, parsed) if source == "clipboard" and session.autopilot.active else ""
    if refusal:
        console.print(f"[yellow]{escape(refusal)}[/yellow] " + r"[dim]Press \[p] to run them anyway.[/dim]")
        chat_log.add("notice", refusal, actions=["clipboard"])
        return
    if source != "manual" and _repeats_last_batch(session, parsed.tool_calls):
        if (source == "browser" and session.gemini_reminder_sent and session.last_results is not None
                and not session.results_resent):
            _resend_results(session)
        else:
            _hold_reply(session, text, parsed, "repeat")
        return
    if parsed.thought:
        console.print(f"[bold cyan]Tool note:[/bold cyan] {escape(parsed.thought)}")
    for warn in parsed.warnings:
        console.print(f"[yellow]Parser note:[/yellow] {escape(warn)}")

    # Keep the prose preceding a relay block, without inserting the tool JSON into the transcript.
    intro = ""
    if markdown and parsed.raw_json and parsed.raw_json in markdown:
        intro = markdown.partition(parsed.raw_json)[0].rstrip()
        intro = re.sub(r"(?m)^`{3,}[^\n]*\Z", "", intro).strip()
    if media or (intro and intro != parsed.thought):
        chat_log.add("assistant", intro, markdown=True, **media)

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
        why = {"error": _why_failed(outcome.output)} if outcome.status in {"error", "warning", "timeout"} else {}
        if outcome.exit_code is not None:
            why["exit_code"] = outcome.exit_code
        calls_view[index - 1] = _chat_call(outcome.call, status=outcome.status, ms=outcome.duration_ms, **why)
        chat_log.update(tool_entry, calls=list(calls_view))

    outcomes = runner.execute_batch(parsed.tool_calls, confirm_fn=confirm, thought=parsed.thought,
                                    on_start=on_start, on_finish=on_finish)
    chat_log.update(tool_entry, state="done")
    signature, ran_at = _batch_signature(parsed.tool_calls), time.strftime("%H:%M:%S")
    session.last_batch = (signature, all(out.status == "ok" for out in outcomes), ran_at)
    session.ran_batches[signature] = ran_at
    session.gemini_reminder_sent = session.results_resent = False  # working again: a later error is handled anew

    summary_table = Table(box=box.SIMPLE, show_header=True)
    summary_table.add_column("ID", style="dim")
    summary_table.add_column("Tool", style="bold")
    summary_table.add_column("Status")
    summary_table.add_column("Time", justify="right")
    for out in outcomes:
        st_color = {"ok": "green", "warning": "yellow", "error": "red", "timeout": "yellow", "denied": "yellow"}[out.status]
        summary_table.add_row(
            out.call.id,
            out.call.tool,
            f"[{st_color}]{out.status.upper()}[/{st_color}]",
            f"{out.duration_ms}ms",
        )
    console.print(summary_table)
    # Why each call failed, as the chat is told: it may try the same thing again.
    for out in outcomes:
        if out.status in {"error", "warning", "timeout"}:
            color = "red" if out.status == "error" else "yellow"
            console.print(Text.assemble("  ", (f"{out.call.id} {out.call.tool}: ", color), _why_failed(out.output)))

    images = tuple(Path(path) for out in outcomes for path in out.previews)
    # What the user typed in the web UI meanwhile goes with the result, in their words.
    notes, note, pictures = _take_held_messages(session)
    images += pictures
    result_block, full_output = prepare_tool_results(
        outcomes, runner.ctx, note, attachment_budget=session.autopilot.text_attachment_budget(images),
        identify_result=session.autopilot.target.id == "chatgpt",
    )
    plain = None
    if full_output is not None:
        images += (full_output,)
        plain = without_attachment(result_block)
    session.last_results = (result_block, images, plain)
    via = _deliver(session, result_block, "[WINDOWS TOOL RESULT]", automatic=source == "browser", images=images,
                   plain=plain, compact=session.compact_results and all(out.status == "ok" for out in outcomes))
    chat_log.update(tool_entry, delivery=via)
    for entry_id in notes:
        chat_log.update(entry_id, state=via)

    if any(out.call.tool == "win_screenshot" and out.artifacts and not out.previews for out in outcomes):
        console.print(r"[cyan]Screenshot saved. Press \[i] to copy it, or the chat can request image_view.[/cyan]")


def _format_followup_task(task: str, ctx: ExecutionContext) -> str:
    session = f" | session: {ctx.session_tag}" if ctx.session_tag else ""
    return f"{USER_TASK_HEADER}\ncwd: `{ctx.cwd.as_posix()}`{session}\n\n{task.strip()}"


def _task_message(session: RelaySession, task: str) -> str:
    """A task for the chat. The first one after the user linked a chat that is under way brings the startup prompt,
    so that chat learns how to reach this PC and this terminal's session tag."""
    previous = session.active_goal
    if task.strip() and task.strip().casefold() not in {"continue", "go on", "keep going", "continue."}:
        session.active_goal = " ".join(task.split())[:240]
    if session.relink:
        session.relink = False
        if previous and previous != task.strip():
            task = f"Previous goal (context only): {previous}\nCurrent instruction: {task or 'Await user input.'}"
        return build_bootstrap_prompt(get_all_tools(), session.runner.ctx, task=task or None, relink=True)
    return _format_followup_task(task, session.runner.ctx)


def _why_failed(output: str) -> str:
    """The first line of a failed tool call's output: what went wrong."""
    line = next((line.strip() for line in output.splitlines() if line.strip()), "No reason given.")
    line = line.removeprefix("ERROR: ")
    return line if len(line) <= 240 else line[:239] + "…"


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
    """How a message typed in the web UI reaches the chat, for the line above the chat view's message box.

    ``label`` is empty when there is nothing to add to the strip that pairs this terminal with its chat: messages
    are typed into that chat, or the strip already says they are copied for pasting.
    """
    ap = session.autopilot
    via, label, until = "clipboard", "", "Until then, messages are copied to the clipboard."
    if ap.provider == "clipboard" or ap.bridge is None:
        pass
    elif not session.auto_watch:
        label = f"Messages are copied to the clipboard: typing into {ap.name} needs the clipboard watch, which --manual turns off."
    elif not ap.enabled:
        label = "The browser autopilot is paused, so messages are copied to the clipboard."
    elif ap.extension_too_old:
        label = f"Reload the chatcode bridge extension in chrome://extensions to type into {ap.name}. {until}"
    elif not ap.available:
        port = getattr(ap.bridge, "port", None)
        hint = f" Check that Connection includes port {port}." if port else ""
        label = f"Waiting for the chatcode bridge extension to connect.{hint} {until}"
    elif ap.provider == "web" and ap.tab_id is None:
        label = f"Until a {ap.name} chat is open, messages are copied to the clipboard."
    else:
        via = "browser"
    if not session.auto_watch:
        label = f"{label} {'They' if label else 'Messages'} are sent after your next terminal command.".lstrip()
    pending = session.chat_log.pending_target()
    target = ap.target
    waiting = ap.waiting()
    report = (waiting or {}).get("report") or {}
    draft = report.get("text") if report.get("chars") else None
    preview = {}
    if isinstance(draft, str) and draft:
        preview["draft"] = draft
        if isinstance(md := report.get("markdown"), str) and md and len(md) <= MAX_TEXT:
            try:
                preview["draft_html"] = markdown_html(md)
                preview["draft_markdown"] = md
            except Exception:
                pass  # partial Markdown may not render yet
        if visuals := answer_visuals(report):
            preview["visuals"] = visuals
    return {"delivery": via, "label": label, "mode": session.runner.mode.value, "pair": _pair_status(session),
            # stalled: the page has said nothing for minutes, which the phone's alerts report.
            "waiting": {**preview,
                        "text": _waiting_text(ap.name, waiting), "can_finish": waiting["can_finish"],
                        "stalled": bool(waiting["reports"] and waiting["silent"] >= STALL_ALERT_SEC)} if waiting else None,
            "actions": _web_actions(session),
            "paused": not ap.enabled and _can_switch_autopilot(session) is None,
            "modes": [[mode.value, name, note] for mode, (name, note) in _MODES.items()],
            "target": target.id, "target_name": target.name,
            "target_pending": pending.id if pending is not None else None,
            "custom": {"url": target.url, "selectors": target.selectors} if target.id == "custom" else None,
            "targets": [list(choice) for choice in chat_targets.CHOICES]}


def _pair_status(session: RelaySession) -> dict[str, Any]:
    """This terminal and its chat, for the chat view's strip that shows them in the terminal's color."""
    ap, ctx, held = session.autopilot, session.runner.ctx, session.held_reply
    bridge = ap.bridge
    if ap.provider == "clipboard" or bridge is None:
        state = "clipboard"
    elif held is not None:
        state = "held"
    else:
        state = "linked" if ap.linked else "none"
    return {
        "port": getattr(bridge, "port", None), "first_port": (getattr(bridge, "client_info", None) or {}).get("first_port"),
        "connected": bool(bridge and bridge.is_connected),
        "browser": session.browser_id[:8] if bridge and bridge.is_connected else "",
        "tag": ctx.session_tag or "", "color": ctx.session_color or "", "folder": ctx.cwd.name or ctx.cwd.as_posix(),
        "state": state, "site": ap.name, "title": ap.tab_title, "path": ap.chat_path or "",
        "relink": session.relink and ap.linked, "closed": ap.closed,
        "can_link": bridge is not None and bridge.is_connected and bridge.supports(LINK_FEATURE),
        "resume": _resume_summary(session),
        "held": {"reason": held.reason, "tag": held.tag, "calls": held.calls} if held is not None else None,
        "palette": COLOR_HEX,
    }


def _link_origins(session: RelaySession, *extra: ChatTarget) -> list[str]:
    """Chat sites the extension does not know but this terminal can type into: its own other website, and those of
    ``extra``."""
    targets = (session.autopilot.target, *extra)
    return list(dict.fromkeys(target.url for target in targets if target.id == "custom" and target.url))


def _chat_tabs(session: RelaySession) -> list[dict[str, Any]]:
    """The chats open in Chrome, for the web UI's list of chats to link. Runs on the web UI's request threads.

    Each one says whether it is this terminal's chat, another terminal's, or free, and which session tag its page
    shows last: a chat set up for this folder before, or for another one.
    """
    ap, ctx = session.autopilot, session.runner.ctx
    bridge = ctx.bridge
    if bridge is None:
        raise ValueError("The Chrome bridge is off (--no-bridge), so chats cannot be linked.")
    if not bridge.is_connected:
        raise ValueError("The chatcode bridge extension is not connected. Click its icon in Chrome to connect it.")
    if not bridge.supports(LINK_FEATURE):
        raise ValueError("Reload the chatcode bridge extension in chrome://extensions to link chats.")
    try:
        result = bridge.request("chat.tabs", {"origins": _link_origins(session)}, timeout=20)
    except BridgeError as exc:
        raise ValueError(f"Could not list the chats open in Chrome: {exc}") from None
    mine = ctx.session_tag
    others = {other.tag: other for other in _other_terminals(session)}
    last = _last_chat(session)

    def tag_fields(tag: str | None) -> dict[str, Any]:
        running = others.get(tag) if tag else None
        return {
            "tag": tag,
            "tag_state": (None if tag is None else "mine" if tag == mine or tag in session.accepted_tags
                          else "running" if running is not None else "old"),
            "tag_owner": {"folder": running.folder, "color": running.color} if running is not None else None,
        }

    listed = []
    for tab in (result.get("tabs") if isinstance(result, dict) else None) or []:
        if not isinstance(tab, dict) or type(tab.get("id")) is not int:
            continue
        target = chat_targets.target_for_page(str(tab.get("url") or ""), ap.target)
        if target is None:
            continue
        owner = tab.get("owner") if isinstance(tab.get("owner"), dict) else None
        here = tab["id"] == ap.tab_id or (owner is not None and bool(mine) and owner.get("session") == mine)
        tag = tab.get("session_tag") if isinstance(tab.get("session_tag"), str) and tab.get("session_tag") else None
        url = str(tab.get("url") or "")
        listed.append({
            "id": tab["id"], "title": str(tab.get("title") or ""), "url": url, "site": target.name, "here": here,
            "owner": None if here or owner is None else {key: str(owner.get(key) or "") for key in ("session", "folder", "color")},
            **tag_fields(tag), "last": last is not None and last_chats.same_page(url, last.url), "closed": False,
        })
    if last is not None and not any(tab["last"] for tab in listed):
        # This folder's last conversation, though no tab shows it: carrying on there opens it again.
        current = last_chats.conversation_url(ap.target, ap.chat_path) if ap.linked else None
        listed.append({
            "id": None, "title": last.title, "url": last.url, "site": last.target.name,
            "here": current is not None and last_chats.same_page(current, last.url), "owner": None,
            **tag_fields(last.tag or None), "last": True, "closed": True, "ago": _ago(last.at),
        })
    # This terminal's chat first, then chats no terminal uses, this folder's last one first, then the other
    # terminals' chats.
    listed.sort(key=lambda tab: (not tab["here"], tab["owner"] is not None, not tab["last"]))
    return listed


def _adopt_chat(
    session: RelaySession, tab: dict[str, Any], chat_path: str | None, how: str, *, target: ChatTarget | None = None
) -> bool:
    """Make the conversation in ``tab`` this terminal's chat, switching to its site (``target``, or the one its address
    shows) if needed. Its startup prompt comes with the user's next message. A ``tab`` whose id is CLOSED_TAB is a
    conversation no tab shows: that message opens it again."""
    ap, ctx, chat_log = session.autopilot, session.runner.ctx, session.chat_log
    url = str(tab.get("url") or "")
    target = target or chat_targets.target_for_page(url, ap.target)
    if target is None:
        chat_log.add("notice", f"chatcode cannot type into {url or 'that tab'}: pick that site as another website "
                               "in the chat picker first.", alert=True)
        return False
    if target != ap.target or tab.get("id") != ap.tab_id or chat_path != ap.chat_path:
        same_chat = target == ap.target and chat_path and chat_path == ap.chat_path and bool(
            last_chats.conversation_url(target, chat_path))
        previous = session.active_goal
        if not same_chat:
            _drop_held_messages(session)
        session.changed_conversation()
        if same_chat:
            session.active_goal = previous
    if target != ap.target:
        ap.switch(target, enabled=ctx.bridge is not None and session.auto_watch)
        if ctx.bridge is not None:
            ctx.bridge.set_chat_provider(target.provider)
        if session.target_file is not None:
            chat_targets.save(session.target_file, target)
    ap.link(tab, chat_path)
    session.relink = True
    title = str(tab.get("title") or "").strip() or target.name
    if ap.closed:
        console.print(f"[cyan]Carrying on with the {escape(target.name)} chat \u201c{escape(title)}\u201d[/cyan] "
                      f"[dim]({escape(how)}). Your next message opens it again in a new browser tab and tells it how "
                      "to reach this PC.[/dim]")
        chat_log.add("notice", f"Carrying on with the {target.name} chat \u201c{title}\u201d. Your next message opens "
                               "it again in a new browser tab and tells it how to reach this PC.", linked=True)
        return True
    console.print(f"[cyan]Linked the {escape(target.name)} chat \u201c{escape(title)}\u201d to this terminal[/cyan] "
                  f"[dim]({escape(how)}). Your next message also tells it how to reach this PC.[/dim]")
    chat_log.add("notice", f"Linked the {target.name} chat \u201c{title}\u201d to this terminal. Your next message "
                           "also tells it how to reach this PC.", linked=True)
    return True


def _last_chat(session: RelaySession) -> LastChat | None:
    """The conversation this folder's terminal used last: in an earlier run, or this one. Read once per folder."""
    if session.chats_file is None:
        return None
    cwd = session.runner.ctx.cwd
    key = last_chats.folder_key(cwd)
    if key != session.last_chat_folder:
        session.last_chat, session.last_chat_folder = last_chats.load(session.chats_file, cwd), key
    return session.last_chat


def _remember_chat(session: RelaySession, *, touch: bool = False) -> None:
    """Keep this terminal's conversation as its folder's last one, for the next run in that folder.

    Called on every turn of the relay loop, it writes only when the folder, the conversation or its title changed,
    or with ``touch`` (at exit), to note when it was used last. A new chat counts once it has an address of its own.
    """
    ap, ctx = session.autopilot, session.runner.ctx
    if session.chats_file is None or not ap.linked or ap.provider == "clipboard":
        return
    url = last_chats.conversation_url(ap.target, ap.chat_path)
    if url is None:
        return
    folder, title = last_chats.folder_key(ctx.cwd), ap.tab_title.strip()
    if (folder, url, title) == session.remembered and not touch:
        return
    session.remembered = (folder, url, title)
    chat = LastChat(ap.target, url, title, ctx.session_tag or "", time.time())
    session.last_chat, session.last_chat_folder = chat, folder
    last_chats.save(session.chats_file, ctx.cwd, chat)


def _resume_offer(session: RelaySession) -> LastChat | None:
    """This folder's last conversation, while carrying on there makes sense: this terminal types into chats but has
    none yet."""
    ap = session.autopilot
    if not session.resume_ok or ap.linked or not ap.enabled or ap.bridge is None:
        return None
    return _last_chat(session)


def _resume_summary(session: RelaySession) -> dict[str, str] | None:
    last = _resume_offer(session)
    return None if last is None else {"site": last.target.name, "title": last.title, "url": last.url,
                                      "ago": _ago(last.at)}


def _version_tuple(text: str) -> tuple[int, ...] | None:
    try:
        return tuple(int(part) for part in text.split("."))
    except ValueError:
        return None


def _switched_browser(session: RelaySession, info: dict[str, Any] | None) -> bool:
    """Whether the extension now connected runs in another Chrome profile than before, as after "Connect here" in
    its popup. The chat this terminal used is a tab of the other profile, so it is not this terminal's chat any more."""
    browser = str((info or {}).get("browser_id") or "")
    if not browser:
        return False
    before, session.browser_id = session.browser_id, browser
    if not before or before == browser:
        return False
    ap = session.autopilot
    had = f"Its {ap.name} chat stays in the other profile. " if ap.linked else ""
    session.changed_conversation()
    ap.unlink()
    session.relink = False
    folder = Path(session.runner.ctx.cwd).name
    message = (f"chatcode now works with Chrome in the profile that connected last. {had}Link a chat in this profile "
               f"(the extension's popup, This chat, Link to {folder}), or start a new chat.")
    console.print(f"[cyan]{escape(message)}[/cyan]")
    session.chat_log.add("notice", message, actions=["pick_chat", "new_chat"])
    return True


def _check_extension(session: RelaySession) -> None:
    """chatcode and its Chrome extension come from the same folder. A Chrome still running an older extension lacks
    what this chatcode asks of it, such as the chat tab's colors and linking, so say once how to update it. And
    notice another Chrome profile taking the terminal over."""
    bridge = session.runner.ctx.bridge
    info = bridge.client_info if bridge is not None else None
    registry = session.registry
    if registry and registry.info:
        browser = (info or {}).get("browser_id", "")
        first = (info or {}).get("first_port")
        if (registry.info.browser_id, registry.info.first_port) != (browser, first):
            registry.update(browser_id=browser, first_port=first)
            if info:
                diagnostics.remember(registry.directory.parent, session.runner.ctx.cwd, info)
    _switched_browser(session, info)
    theirs = str((info or {}).get("extension_version") or "")
    ours, other = _version_tuple(__version__), _version_tuple(theirs)
    if ours is None or other is None:
        return
    # The version comes from the extension's manifest, which Chrome reads from the folder at each start. Its code
    # may still be older: Chrome keeps running the code it last loaded, across restarts, until the extension is
    # reloaded. Code from 0.10.4 on reloads itself, and says so.
    stale = other >= (0, 10, 4) and SELF_UPDATE_FEATURE not in (info or {}).get("features", ())
    if other == ours and not stale:
        session.extension_warned = ""
        return
    seen = theirs + (" code" if stale else "")
    if session.extension_warned == seen:
        return
    session.extension_warned = seen
    if other == ours:
        message = (f"Chrome is running older chatcode bridge code than its folder holds, although it reports {theirs}: "
                   "Chrome keeps the code it last loaded, even across restarts. Open chrome://extensions and click "
                   "the reload icon on chatcode bridge once. From then on it reloads itself when the folder changes.")
    elif other < ours:
        message = f"Chrome is still running chatcode bridge {theirs}, older than this chatcode ({__version__}). "
        if other < (0, 10, 4):
            message += ("Open chrome://extensions, click the reload icon on chatcode bridge, "
                        "then leave Developer mode on for automatic updates.")
        else:
            message += ("The bridge checks for updates automatically when idle. If it stays out of date, "
                        "check Developer mode and the unpacked folder in chrome://extensions.")
    else:
        message = (f"Chrome is running chatcode bridge {theirs}, newer than this chatcode ({__version__}). Run "
                   "install.bat again, then restart chatcode.")
    console.print(f"[yellow]{escape(message)}[/yellow]")
    session.chat_log.add("notice", message, alert=True)


def _ago(at: float) -> str:
    """How long ago ``at`` (time.time()) was, in words."""
    if at <= 0:
        return ""
    minutes = int(max(0.0, time.time() - at) // 60)
    if minutes < 2:
        return "just now"
    if minutes < 120:
        return f"{minutes} minutes ago"
    hours = minutes // 60
    return f"{hours} hours ago" if hours < 48 else f"{hours // 24} days ago"


def _offer_last_chat(session: RelaySession) -> None:
    """At startup: name the conversation this folder's terminal used last, and offer to carry on there."""
    last = _resume_offer(session)
    if last is None:
        return
    here = last_chats.folder_key(session.runner.ctx.cwd)
    if any(last_chats.folder_key(Path(other.folder)) == here for other in _other_terminals(session)):
        session.resume_ok = False  # that terminal's chat, most likely
        return
    title = last.title or last.target.name
    when = f", {_ago(last.at)}" if last.at else ""
    console.print(f"[cyan]Your last chat in this folder:[/cyan] {escape(last.target.name)} \u201c{escape(title)}\u201d"
                  f"{escape(when)}. [dim]To carry on there, choose Carry on in the web UI's chat. A task sent without it "
                  "uses its open tab if available, or starts a new chat.[/dim]")
    session.chat_log.add("notice", f"Your last chat in this folder: {last.target.name} \u201c{title}\u201d{when}. "
                                   "Carry on there, or send a task to reuse its open tab if available. Use New chat to start afresh.",
                         actions=["resume_last"], linked=True)


def _resume_last_chat(session: RelaySession, *, open_only: bool = False) -> None:
    """Carry on with this folder's last conversation: link its tab if one shows it, or else have the next message
    open it again at its address."""
    ap, last, chat_log, ctx = session.autopilot, _last_chat(session), session.chat_log, session.runner.ctx
    if last is None:
        chat_log.add("notice", "There is no earlier chat in this folder to carry on with.")
        return
    current = last_chats.conversation_url(ap.target, ap.chat_path) if ap.linked else None
    if current is not None and last_chats.same_page(current, last.url):
        chat_log.add("notice", "That is this terminal's chat already.")
        return
    bridge = ctx.bridge
    if bridge is None:
        chat_log.add("notice", "The Chrome bridge is off (--no-bridge), so chatcode cannot open that chat.", alert=True)
        return
    origins = _link_origins(session, last.target)
    how = "your last chat in this folder"
    if bridge is not None and bridge.is_connected and bridge.supports(LINK_FEATURE):
        try:
            result = bridge.request("chat.tabs", {"origins": origins}, timeout=20)
        except BridgeError:
            result = None
        for tab in (result.get("tabs") if isinstance(result, dict) else None) or []:
            if (not isinstance(tab, dict) or type(tab.get("id")) is not int
                    or not last_chats.same_page(str(tab.get("url") or ""), last.url)):
                continue
            owner = tab.get("owner") if isinstance(tab.get("owner"), dict) else None
            if owner is not None and owner.get("session") != ctx.session_tag:
                message = (f"The terminal in {owner.get('folder') or 'another folder'} uses that chat now. To move it "
                           "here, pick it under Link a chat\u2026")
                console.print(f"[yellow]{escape(message)}[/yellow]")
                chat_log.add("notice", message, actions=["pick_chat"], alert=True)
                return
            try:
                linked = bridge.request("chat.link", {"tab_id": tab["id"], "origins": origins}, timeout=20)
            except BridgeError:
                break  # the next message opens it again instead
            shown = linked.get("tab") if isinstance(linked, dict) and isinstance(linked.get("tab"), dict) else tab
            _adopt_chat(session, shown, str(linked.get("chat_path") or last.chat_path), how, target=last.target)
            return
    if not open_only:
        _adopt_chat(session, {"id": CLOSED_TAB, "title": last.title, "url": last.url}, last.chat_path, how,
                    target=last.target)


def _link_chat(session: RelaySession, tab_id: int) -> None:
    """Link the chat the user picked in the web UI: the extension gives its tab this terminal's color."""
    bridge = session.runner.ctx.bridge
    try:
        if bridge is None or not bridge.supports(LINK_FEATURE):
            raise BridgeError("Reload the chatcode bridge extension in chrome://extensions to link chats.")
        result = bridge.request("chat.link", {"tab_id": tab_id, "origins": _link_origins(session)}, timeout=20)
    except BridgeError as exc:
        console.print(f"[yellow]Could not link that chat: {escape(str(exc))}[/yellow]")
        session.chat_log.add("notice", f"Could not link that chat: {exc}", alert=True)
        return
    tab = result.get("tab") if isinstance(result, dict) and isinstance(result.get("tab"), dict) else {}
    _adopt_chat(session, tab, str(result.get("chat_path") or ""), "picked in the web UI")


def _link_from_reply(session: RelaySession, data: dict[str, Any], why: str, *, notice: bool = True) -> None:
    """Make the Gemini chat a reply came from this terminal's chat, with the extension's colors when it has them."""
    ap, bridge = session.autopilot, session.runner.ctx.bridge
    ap.note_reply(data)
    if bridge is not None and bridge.supports(LINK_FEATURE) and ap.tab_id is not None:
        try:
            bridge.request("chat.link", {"tab_id": ap.tab_id, "origins": []}, timeout=20)
        except BridgeError as exc:
            console.print(f"[dim]The chat tab keeps its colors: {escape(str(exc))}[/dim]")
    title = ap.tab_title.strip()
    chat = f"the {ap.name} chat \u201c{title}\u201d" if title else f"the {ap.name} chat"
    console.print(f"[cyan]Linked {escape(chat)} to this terminal[/cyan] [dim]({escape(why)}).[/dim]")
    if notice:
        session.chat_log.add("notice", f"Linked {chat} to this terminal: {why}.", linked=True)


def _on_link_event(session: RelaySession, kind: str, data: dict[str, Any]) -> None:
    """The user linked a chat to this terminal from the extension's popup, or linked this terminal's chat elsewhere.
    Or the extension (re)connected: a reloaded extension knows nothing of this terminal's chat until it is claimed."""
    ap = session.autopilot
    tab = data.get("tab") if isinstance(data.get("tab"), dict) else {}
    if kind == "connected":
        if _switched_browser(session, data):
            return  # the chat is a tab of the other profile
        bridge = session.runner.ctx.bridge
        if ap.linked and not ap.closed and bridge is not None and bridge.supports(LINK_FEATURE):
            try:
                bridge.request("chat.link", {"tab_id": ap.tab_id, "chat_path": ap.chat_path,
                                             "origins": _link_origins(session)}, timeout=20)
            except BridgeError:
                pass  # the tab has gone or shows another chat: the next message finds the conversation again
        return
    if kind == "chat_linked":
        _adopt_chat(session, tab, str(data.get("chat_path") or ""), "linked from the extension's popup")
        return
    if tab.get("id") is None or tab.get("id") != ap.tab_id:
        return
    name = ap.name
    session.changed_conversation()
    ap.unlink()
    by = data.get("by") if isinstance(data.get("by"), dict) else {}
    where = f" in {by['folder']}" if by.get("folder") else ""
    message = f"Your {name} chat is now linked to the terminal{where}. Start a new chat, or link another one."
    console.print(f"[yellow]{escape(message)}[/yellow]")
    session.chat_log.add("notice", message, actions=["pick_chat"], alert=True)


def _apply_target(session: RelaySession, target: ChatTarget, *, start_chat: bool = True) -> None:
    """Switch to the chat picked in the web UI, remember it for the next run, and open a relay chat there.

    The relay chat starts with the bootstrap prompt, as [b] would. ``start_chat`` is False before the first task,
    whose bootstrap goes to the new chat anyway.
    """
    ap, ctx = session.autopilot, session.runner.ctx
    if target == ap.target:
        return
    _drop_held_messages(session)
    session.changed_conversation()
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
        session.relink = False
        via = _deliver(session, prompt, f"the bootstrap prompt (new {target.name} chat)", new_chat=True)
        session.chat_log.add("user", "", state=via, new_chat=True)


def _deliver_web_messages(session: RelaySession) -> None:
    """Send the messages typed in the web UI's chat, in order, as [t] and [b] would, and make its chat switches."""
    _announce_mode(session)
    if session.chat_log.take_finish():
        _use_answer_so_far(session)
    if (tab_id := session.chat_log.take_link()) is not None:
        _link_chat(session, tab_id)
    for action in session.chat_log.take_actions():
        _web_action(session, action)
    ctx = session.runner.ctx
    while True:
        target = session.chat_log.take_switch()
        if target is not None:
            _send_held_messages(session)
            _apply_target(session, target)
            continue
        queued = session.chat_log.take()
        if not queued:
            break
        for entry_id, text, new_chat, images in queued:
            text = _typed_message(session, text, new_chat, images)
            if new_chat:
                _send_held_messages(session)
                prompt = build_bootstrap_prompt(get_all_tools(), ctx, task=text or None)
                session.relink = False
                via = _deliver(session, prompt, "the bootstrap prompt (new chat)", new_chat=True, images=images)
                session.chat_log.update(entry_id, state=via)
                _note_images_not_sent(session, images, via)
                continue
            _hold_or_send(session, entry_id, text, images)
    _send_held_messages(session)


def _hold_or_send(session: RelaySession, entry_id: int, text: str, images: tuple[Path, ...] = ()) -> None:
    """Send a message the user typed, or hold it while the chat answers chatcode's last message: typed in then, it
    would find the chat busy, and the answer being written would be lost. It waits for the next tool result, or for
    the chat to finish."""
    session.held_messages.append((entry_id, text, images))
    if session.autopilot.answer_awaited:
        session.chat_log.update(entry_id, state="held")
        console.print("[dim]Held while the chat answers: it goes with the next tool result, or on its own once the "
                      "chat is done.[/dim]")
    _send_held_messages(session)


def _typed_message(session: RelaySession, text: str, new_chat: bool, images: tuple[Path, ...]) -> str:
    """Show a message typed in the web UI in the terminal, and return its text, worded for pictures sent alone."""
    pasted = f" (+{len(images)} image{'s' if len(images) > 1 else ''})" if images else ""
    console.print(Text.assemble(("Web UI: ", "bold cyan"), (text or ("start a new chat" if new_chat else "")) + pasted))
    if images:
        # [i] copies them, should they have to be pasted into the chat by hand.
        session.runner.last_artifacts = [str(path) for path in images]
        text = text or ("Look at the attached image." if len(images) == 1 else "Look at the attached images.")
    return text


def _send_held_messages(session: RelaySession) -> None:
    """Send the messages held while the chat worked, as one, once it no longer does: it answered without a tool call,
    or chatcode stopped waiting for its answer. A tool result before that takes them along (_take_held_messages)."""
    held = session.held_messages
    if not held or session.autopilot.answer_awaited:
        return
    session.held_messages = []
    images = tuple(path for _, _, paths in held for path in paths)
    via = _deliver(session, _task_message(session, "\n\n".join(text for _, text, _ in held)), "your task", images=images)
    for entry_id, _, _ in held:
        session.chat_log.update(entry_id, state=via)
    _note_images_not_sent(session, images, via)


def _take_held_messages(session: RelaySession) -> tuple[list[int], str | None, tuple[Path, ...]]:
    """The messages held while the chat worked, and those typed while its tool calls ran, for the tool result to take
    along as its user note: their entries, their text, and their pictures."""
    ap = session.autopilot
    if ap.provider == "web" and ap.active:
        for entry_id, text, new_chat, images in session.chat_log.take(plain=True):
            session.held_messages.append((entry_id, _typed_message(session, text, new_chat, images), images))
    held, session.held_messages = session.held_messages, []
    note = "\n\n".join(text for _, text, _ in held) or None
    return [entry_id for entry_id, _, _ in held], note, tuple(path for _, _, paths in held for path in paths)


def _drop_held_messages(session: RelaySession) -> None:
    """A new chat, or another chat, before the last one finished: the messages held for that one were written for it,
    so they are not sent anywhere, and the chat view says so."""
    held, session.held_messages = session.held_messages, []
    if not held:
        return
    for entry_id, _, _ in held:
        session.chat_log.update(entry_id, state="failed")
    quoted = ", ".join(f"“{' '.join(text.split())[:60]}”" for _, text, _ in held)
    message = (f"Not sent: {quoted}. {'It was' if len(held) == 1 else 'They were'} held for the last chat, which you "
               "left before it finished. Send again what you still want to ask.")
    console.print(f"[yellow]{escape(message)}[/yellow]")
    session.chat_log.add("notice", message)


def _note_images_not_sent(session: RelaySession, images: tuple[Path, ...], via: str) -> None:
    if images and via == "clipboard":
        which = "image" if len(images) == 1 else "images"
        session.chat_log.add("notice", f"The {which} did not go with the message. Paste the message into the "
                                       f"chat, then add the {which}: press I in the terminal to copy "
                                       f"{'it' if len(images) == 1 else 'each one'}, or paste your screenshot again.")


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


# What the web UI's chat view can ask for when something is stuck, as the terminal's keys do: label, and the
# section of the menu it is listed under.
WEB_ACTIONS = {
    "show_chat": ("Show the chat window", "The chat"),
    "reload_chat": ("Reload the chat page", "The chat"),
    "new_chat": ("Start over in a new chat", "The chat"),
    "resume_last": ("Carry on with this folder's last chat", "The chat"),
    "retrieve": ("Retry retrieving chat answer", "Messages"),
    "remind_tools": ("Remind AI about available tools", "Messages"),
    "resend": ("Send the last message again", "Messages"),
    "copy": ("Copy the last message to the clipboard", "Messages"),
    "clipboard": ("Run the tool calls on the clipboard", "Messages"),
    "run_held": ("Run the held tool calls here", "Held tool calls"),
    "run_again": ("Run the repeated tool calls again", "Held tool calls"),
    "retag": ("Ask the chat to use this terminal's session tag", "Held tool calls"),
    "link_held": ("Link the chat that sent the held tool calls, and run them", "Held tool calls"),
    "open_browser": ("Open this page in the PC's browser, to start Chrome", "Browser autopilot"),
    "resume": ("Turn the browser autopilot on", "Browser autopilot"),
    "pause": ("Turn the browser autopilot off", "Browser autopilot"),
}


def _can_show_chat(session: RelaySession) -> bool:
    """Whether the extension can show or reload this terminal's chat window: it has one, and extension 0.9.1+."""
    ap, bridge = session.autopilot, session.autopilot.bridge
    return (ap.linked and ap.provider != "clipboard" and bridge is not None and bridge.is_connected
            and bridge.supports(WINDOW_FEATURE))


def _can_open_browser(session: RelaySession) -> bool:
    """Whether opening the web UI in the PC's browser could bring the extension back: it is not connected, as when
    Chrome is closed. From Remote nobody at the PC can press [w]."""
    bridge = session.runner.ctx.bridge
    return session.workspace_ui is not None and bridge is not None and not bridge.is_connected


def _web_actions(session: RelaySession) -> list[list[str]]:
    """The actions that make sense now, as [action, label, section], for the chat view's menu."""
    ap, last, held = session.autopilot, session.relay_state.last_outbound_text, session.held_reply
    window = _can_show_chat(session)
    available = {
        "show_chat": window,
        "reload_chat": window and not ap.closed,
        "new_chat": True,
        "retrieve": ap.retrieve_needed,
        "remind_tools": bool(last or ap.linked) and ap.waiting() is None and held is None and session.held_outbound is None,
        "resend": bool(last) and ap.waiting() is None,
        "copy": bool(last),
        "clipboard": True,
        "resume": not ap.enabled and _can_switch_autopilot(session) is None,
        "pause": ap.enabled and _can_switch_autopilot(session) is None,
        "run_held": held is not None and held.reason == "tag",
        "run_again": held is not None and held.reason == "repeat",
        "retag": held is not None and held.reason == "tag",
        "link_held": held is not None and held.reason == "unlinked",
        "open_browser": _can_open_browser(session),
        "resume_last": _resume_offer(session) is not None,
    }
    return [[action, label, section] for action, (label, section) in WEB_ACTIONS.items() if available[action]]


def _web_action(session: RelaySession, action: str) -> None:
    """Do what the chat view's menu asked: [r], [p], [g] and [b] from the web UI, show or reload the chat window, or
    send the last message again."""
    ap, relay_state, chat_log = session.autopilot, session.relay_state, session.chat_log
    console.print(Text.assemble(("Web UI: ", "bold cyan"), WEB_ACTIONS.get(action, (action,))[0]))
    last = relay_state.last_outbound_text
    if action in ("resend", "copy") and not last:
        chat_log.add("notice", "Nothing has been sent to the chat yet.")
    elif action == "retrieve":
        try:
            answer = ap.retrieve_answer()
        except BridgeError as exc:
            if not _send_unsent(session, exc):
                chat_log.add("notice", f"Could not retrieve the answer: {exc}", actions=["retrieve", "show_chat"])
        else:
            _handle_chat_reply(session, answer)
    elif action == "remind_tools":
        if not any(key == action for key, *_ in _web_actions(session)):
            chat_log.add("notice", "The tool reminder is unavailable right now.")
            return
        message = build_bootstrap_prompt(
            get_all_tools(), session.runner.ctx, relink=True,
            task="Continue the user's latest request in this conversation from where you left off. "
                 "Use prior results and avoid repeating completed work. For requested edits, use fs_edit or fs_write.",
        )
        via = _deliver(session, message, "the tool reminder", new_chat=False)
        if via == "browser":
            chat_log.add("notice", f"Reminded {ap.name} about available tools in this chat.")
        elif via == "clipboard" and not ap.active:
            chat_log.add("notice", "Paste the tool reminder from the clipboard into the current chat.")
    elif action == "resend":
        # A startup prompt starts a new chat again; anything else goes to the chat it was meant for.
        _drop_held_repeat(session)  # the chat gets the results again rather than running its calls twice
        typing = ap.active
        via = _deliver(session, last, "the last message again", new_chat=last.lstrip().startswith(BOOTSTRAP_HEADER),
                       images=session.last_images)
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
            session.awaiting_paste = True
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
    elif action in ("run_held", "run_again", "retag", "link_held"):
        _decide_held(session, action)
    elif action == "resume_last":
        _resume_last_chat(session)
    elif action == "open_browser":
        _open_browser(session)
    elif action == "show_chat":
        _show_chat(session)
    elif action == "reload_chat":
        _reload_chat(session)
    elif action == "new_chat":
        try:
            chat_log.submit("", new_chat=True)  # as the New chat button: the startup prompt, in a new chat
        except ValueError as exc:
            chat_log.add("notice", str(exc))


def _open_browser(session: RelaySession) -> None:
    """Open the web UI in the PC's default browser, as [w] does. That starts Chrome when it is closed; its extension
    then connects, and the next message, or Show the chat window, finds this terminal's chat again."""
    chat_log, ui = session.chat_log, session.workspace_ui
    if not _can_open_browser(session):
        chat_log.add("notice", "The chatcode bridge extension is connected already." if ui is not None
                     else "This terminal has no web UI to open.")
        return
    if not webbrowser.open(ui.url):
        console.print("[yellow]Could not open the browser on this PC.[/yellow]")
        chat_log.add("notice", "Could not open the browser on the PC. Start Chrome there, or press W in the terminal.",
                     alert=True)
        return
    console.print(f"[cyan]Opened {escape(ui.url)} in the browser to reconnect Chrome.[/cyan]")
    chat_log.add("notice", "Opened chatcode's page in the browser on the PC. Once the chatcode bridge extension "
                           "connects, messages go to the chat again.")


def _show_chat(session: RelaySession) -> None:
    """Bring this terminal's chat window to the front, or open its conversation again if its tab was closed."""
    ap, chat_log, bridge = session.autopilot, session.chat_log, session.autopilot.bridge
    if not _can_show_chat(session):
        chat_log.add("notice", f"This terminal has no {ap.name} chat to show yet. Start a new chat, or update the "
                               "chatcode bridge extension and reload it in chrome://extensions.")
        return
    url = last_chats.conversation_url(ap.target, ap.chat_path)
    try:
        result = bridge.request("chat.show", {"tab_id": None if ap.closed else ap.tab_id, "url": url,
                                              "origins": _link_origins(session)}, timeout=20)
    except BridgeError as exc:
        console.print(f"[yellow]Could not show the chat window: {escape(str(exc))}[/yellow]")
        chat_log.add("notice", f"Could not show the chat window: {exc}", alert=True)
        return
    tab = result.get("tab") if isinstance(result, dict) and isinstance(result.get("tab"), dict) else {}
    if isinstance(tab.get("id"), int):
        ap.tab_id = tab["id"]  # the window the extension knows as this terminal's chat
        ap.tab_title = str(tab.get("title") or "") or ap.tab_title
    if result.get("opened"):
        chat_log.add("notice", f"Opened the {ap.name} chat again, in a new browser tab.")
    else:
        chat_log.add("notice", f"The {ap.name} chat window is in front now. chatcode goes on typing into it there.")


def _reload_chat(session: RelaySession) -> None:
    """Load this terminal's chat page again, as when it no longer responds."""
    ap, chat_log, bridge = session.autopilot, session.chat_log, session.autopilot.bridge
    if not _can_show_chat(session) or ap.closed:
        chat_log.add("notice", f"This terminal has no {ap.name} chat page to reload.")
        return
    waiting = ap.waiting() is not None
    try:
        bridge.request("chat.reload", {"tab_id": ap.tab_id}, timeout=20)
    except BridgeError as exc:
        console.print(f"[yellow]Could not reload the chat page: {escape(str(exc))}[/yellow]")
        chat_log.add("notice", f"Could not reload the chat page: {exc}", alert=True)
        return
    ap.pending_delivery = None
    note = (" The answer it was writing is not picked up after the reload: once it is finished, copy it and choose "
            "Run the tool calls on the clipboard, or send the last message again." if waiting else "")
    console.print(f"[cyan]Reloaded the {escape(ap.name)} page.[/cyan]")
    chat_log.add("notice", f"Reloaded the {ap.name} page.{note}", **({"actions": ["resend"]} if waiting else {}))


def _decide_held(session: RelaySession, action: str) -> None:
    """The user's answer to held tool calls: run them here, link the chat that sent them, or ask it to retag them."""
    held, session.held_reply = session.held_reply, None
    ctx, chat_log = session.runner.ctx, session.chat_log
    if held is None:
        chat_log.add("notice", "No tool calls are waiting.")
        return
    if action == "retag":
        _deliver(session, format_session_change(ctx), "a request to use this terminal's session tag")
        chat_log.add("notice", f"Asked the chat to tag its tool calls `{ctx.session_tag}` and send them again.")
        return
    if held.tag and held.tag != ctx.session_tag:
        session.accepted_tags.add(held.tag)  # the user says this chat works for this terminal
    if action == "link_held" and held.data is not None:
        _link_from_reply(session, held.data, "you chose to run its tool calls here")
    elif held.reason == "repeat":
        chat_log.add("notice", "Running them again, as you chose.")
    elif held.tag:
        chat_log.add("notice", f"Running them here. Tool calls tagged `{held.tag}` run here from now on.")
    _handle_inbound_text(held.text, session, source="manual")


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
    if report.get("busy"):
        return f"{name} is answering ({waited}): {chars:,} characters so far, and it shows a stop button."
    return (f"{name}'s answer has {chars:,} characters ({waited}). It counts as finished once it stops changing for "
            "3 seconds.")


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
            color = f" ({runner.ctx.session_color})" if runner.ctx.session_color else ""
            console.print(f"[bold]Session:[/bold] {escape(runner.ctx.session_tag)}{color}")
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
            _hold_or_send(session, session.chat_log.add("user", task, state="queued"), task)
        return True

    if key == "b":
        _flush_keyboard_buffer()
        task = input("First task (Enter to skip): ").strip()
        prompt = build_bootstrap_prompt(get_all_tools(), runner.ctx, task=task or None)
        session.relink = False
        via = _deliver(session, prompt, "the bootstrap prompt (new chat)", new_chat=True)
        session.chat_log.add("user", task, state=via, new_chat=True)
        return True

    if key == "r":
        if not relay_state.last_outbound_text:
            console.print("[yellow]Nothing outbound has been copied yet in this session.[/yellow]")
        else:
            relay_state.publish_outbound(relay_state.last_outbound_text)
            session.awaiting_paste = True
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
                if p != runner.ctx.cwd:
                    close_test_apps(runner.ctx)
                    session.active_goal = ""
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
    if args.install_context_menu:
        exe_path = context_menu.install_context_menu(get_app_data_dir())
        console.print(
            f"[green]Added '{context_menu.MENU_LABEL}' to the Windows Explorer folder right-click menu[/green] "
            f"([bold]{exe_path}[/bold])."
        )
        return 0
    if args.uninstall_context_menu:
        removed = context_menu.uninstall_context_menu(get_app_data_dir())
        if removed:
            console.print(f"[green]Removed '{context_menu.MENU_LABEL}' from the Windows Explorer right-click menu.[/green]")
        else:
            console.print("[dim]No chatcode context menu entry was registered.[/dim]")
        return 0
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
        test_loop=args.test_loop,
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
        info = registry.register(start_cwd)
        ctx.session_tag, ctx.session_color = info.tag, info.color or session_color(info.tag)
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
        try:
            close_test_apps(ctx)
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
        folder=ctx.cwd.as_posix(), session=ctx.session_tag or "", color=ctx.session_color or "",
        preferred_browser=diagnostics.profile(get_app_data_dir(), ctx.cwd).get("preferred", ""),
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
    _check_extension(session)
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
        max_auto_turns=max(0, args.max_auto_turns),
    )
    _print_banner(ctx, mode, len(tools), auto_watch, ctx.bridge, autopilot,
                  registry.others() if registry is not None else None)

    session = RelaySession(
        runner=RelayRunner(ctx=ctx, mode=mode),
        relay_state=clipboard.ClipboardRelayState(),
        autopilot=autopilot,
        auto_watch=auto_watch,
        ui_port=args.ui_port,
        share=not getattr(args, "private", False),
        registry=registry,
        target_file=target_file,
        chats_file=_chats_file(),
        compact_results=getattr(args, "compact_results", True),
    )

    try:
        if not args.no_ui:
            _open_web_ui(session, open_browser=not args.no_open)

        initial_task, web_entry, initial_images = args.task, None, ()
        if initial_task is None and not args.no_clipboard_init and sys.stdin.isatty():
            if session.workspace_ui is not None:
                _offer_last_chat(session)
            try:
                initial_task, web_entry, initial_images = _read_first_task(session)
            except (EOFError, KeyboardInterrupt):
                return 0

        if not args.no_clipboard_init:
            _wait_for_autopilot(session)
            # Reuse the folder's remembered conversation when it is already open. Never take another terminal's chat.
            last = _resume_offer(session)
            if (autopilot.active and last is not None and last.target == autopilot.target
                    and not any(last_chats.folder_key(Path(other.folder)) == last_chats.folder_key(ctx.cwd)
                                for other in _other_terminals(session))):
                _resume_last_chat(session, open_only=True)
            # A linked chat carries on there; otherwise a new tab starts.
            new_chat = not (session.relink and autopilot.linked)
            if new_chat:
                bootstrap = build_bootstrap_prompt(tools, ctx, task=initial_task)
                via = _deliver(session, bootstrap, "the bootstrap prompt (new chat)", new_chat=True, images=initial_images)
            else:
                via = _deliver(session, _task_message(session, initial_task or ""), "your task (linked chat)", images=initial_images)
            if web_entry is not None:
                session.chat_log.update(web_entry, state=via, new_chat=new_chat)
                if initial_images and via != "browser":
                    which = "image" if len(initial_images) == 1 else "images"
                    session.chat_log.add("notice", f"The {which} did not go with the message. Paste the message into the chat, then add the {which}: press I in the terminal to copy each one, or paste your screenshot again.")
            elif new_chat or initial_task:
                session.chat_log.add("user", initial_task or "", state=via, new_chat=new_chat)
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
        _remember_chat(session, touch=True)
        session.close_workspace()


def _read_first_task(session: RelaySession) -> tuple[str | None, int | None, tuple[Path, ...]]:
    """The first task: typed in the terminal or, if it is sent there first, in the web UI's chat.

    Returns the task (None to start without one), its web UI chat entry, and any attached image paths.
    Once a key is pressed the terminal's answer counts, and messages sent from the web UI meanwhile follow it.
    """
    if msvcrt is None or not session.auto_watch or session.workspace_ui is None:
        console.print("Enter your first task, or press [bold]Enter[/bold] to add one later.")
        return input("> ").strip() or None, None, ()
    console.print("Enter your first task here or in the web UI's chat, or press [bold]Enter[/bold] to add one later.")
    sys.stdout.write("> ")
    sys.stdout.flush()
    # kbhit() leaves the key in the console buffer, so input() still gets it, with the console's own line editing.
    while not msvcrt.kbhit():
        _check_extension(session)
        if (tab_id := session.chat_log.take_link()) is not None:
            console.print()
            _link_chat(session, tab_id)  # the first task goes to that chat
            sys.stdout.write("> ")
            sys.stdout.flush()
            continue
        if (target := session.chat_log.take_switch()) is not None:
            console.print()
            _apply_target(session, target, start_chat=False)  # the bootstrap goes there once the task is in
            sys.stdout.write("> ")
            sys.stdout.flush()
            continue
        if actions := session.chat_log.take_actions():
            console.print()
            for action in actions:
                _web_action(session, action)  # such as carrying on with this folder's last chat
            sys.stdout.write("> ")
            sys.stdout.flush()
            continue
        if queued := session.chat_log.take(limit=1):
            entry_id, text, new_chat, images = queued[0]
            if new_chat:
                session.resume_ok = False
                session.relink = False
            if images:
                session.runner.last_artifacts = [str(path) for path in images]
                text = text or ("Look at the attached image." if len(images) == 1 else "Look at the attached images.")
            console.print()
            console.print(Text.assemble(("Web UI: ", "bold cyan"), text or "start a new chat"))
            return text or None, entry_id, tuple(images)
        time.sleep(0.1)
    return input().strip() or None, None, ()


def _relay_commands(session: RelaySession) -> int:
    auto_watch = session.auto_watch
    ctx = session.runner.ctx

    def on_chat_reply(data: dict[str, Any]) -> None:
        _handle_chat_reply(session, data)

    on_chat_progress = session.autopilot.note_progress

    def on_link(kind: str, data: dict[str, Any]) -> None:
        _on_link_event(session, kind, data)

    def on_chat_recheck(data: dict[str, Any]) -> None:
        _note_recheck(session, data)

    _print_shortcuts(auto_watch)
    if auto_watch:
        console.print(r"[dim]Listening to Windows clipboard changes (Ctrl+C or \[q] to quit)...[/dim]")
        try:
            while True:
                _process_bridge_events(ctx.bridge, on_chat_reply, on_chat_progress, on_link, on_chat_recheck)
                _deliver_web_messages(session)
                _remember_chat(session)
                _check_extension(session)
                new_text = session.relay_state.poll_new_text()
                if new_text is not None:
                    _handle_inbound_text(new_text, session, source="clipboard")
                _try_auto_recovery(session)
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
                _process_bridge_events(ctx.bridge, on_chat_reply, on_chat_progress, on_link, on_chat_recheck)
                _deliver_web_messages(session)
                _remember_chat(session)
                _check_extension(session)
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


def _chats_file() -> Path:
    """Where each folder's last conversation is kept between runs."""
    return get_app_data_dir() / "last-chats.json"


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="chatcode",
        description="Use Windows tools from a web chat. With the Chrome extension, chatcode types into Gemini, "
                    "or the chat picked in its web UI, itself; otherwise it relays through the clipboard.",
    )
    parser.add_argument(
        "--compact-results", action=argparse.BooleanOptionalAction, default=True,
        help="Use short Gemini reminders after successful tool calls (default). Use --no-compact-results for full reminders.",
    )
    sharing = parser.add_mutually_exclusive_group()
    sharing.add_argument("--share", action="store_true", help="Make this relay available to Remote (default).")
    sharing.add_argument("--private", action="store_true", help="Keep this relay out of Remote.")
    parser.add_argument("--remote-startup", choices=("enable", "disable", "status", "refresh", "pause", "remove"),
                        help="Manage the Windows sign-in shortcut and ChatCode Remote tray app.")
    parser.add_argument("--remote-owner", action="store_true", help="Use Tailscale account authentication instead of pairing codes.")
    parser.add_argument("--remote", action="store_true", help="Start the ChatCode Remote PWA hub on loopback.")
    parser.add_argument("--tailscale", action="store_true", help="With --remote, serve privately via Tailscale HTTPS on 8443.")
    parser.add_argument("--doctor", action="store_true", help="Report local bridge, profile and chat diagnostics and exit.")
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
        default=ApprovalMode.AUTO.value,
        help="Tool approval policy: auto (default: no approval prompts, including high-risk calls), "
             "auto-guarded (ask only for safety warnings), tiered (ask before changes), ask-all, or auto-safe.",
    )
    parser.add_argument("--manual", action="store_true", help="Disable clipboard auto-watch and prompt manually.")
    parser.add_argument("--test-loop", action="store_true",
                        help="Guide the relay through implementation, functional tests, visual review and retesting.")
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
        help="Pause after N consecutive automatic turns (0 means unlimited, the default).",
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
    parser.add_argument(
        "--install-context-menu",
        action="store_true",
        help="Add 'Open with chatcode' to the Windows Explorer folder right-click menu.",
    )
    parser.add_argument(
        "--uninstall-context-menu",
        action="store_true",
        help="Remove 'Open with chatcode' from the Windows Explorer folder right-click menu.",
    )
    parser.add_argument("--update", action="store_true", help="Pull and reinstall the latest chatcode via install.bat.")
    parser.add_argument("--source", default=None, help="Optional source directory for --update.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_stdio_utf8()
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    if args.remote_startup:
        if sys.platform != "win32":
            parser.error("Remote startup requires Windows.")
        from .remote_tray import manage
        return manage(args.remote_startup, get_app_data_dir())
    if args.tailscale and not args.remote:
        parser.error("--tailscale needs --remote")
    if args.share and (args.no_ui or args.ui or args.remote):
        parser.error("--share needs a normal relay session with the web UI enabled")
    if args.remote_owner and not args.tailscale:
        parser.error("--remote-owner requires --remote --tailscale")
    if args.remote:
        from .remote import run_hub
        return run_hub(get_app_data_dir(), args.tailscale, args.remote_owner)
    if args.doctor:
        print(diagnostics.report(get_app_data_dir(), Path(args.cwd).resolve()))
        return 0
    return run_interactive_relay(args)


if __name__ == "__main__":
    raise SystemExit(main())
