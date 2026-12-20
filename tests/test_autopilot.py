"""Tests for the Gemini autopilot: replies read from the Gemini tab, messages typed back, clipboard fallback."""

from __future__ import annotations

import base64
import io
import json
import time
from pathlib import Path
from threading import Thread
from typing import Any
from urllib.parse import urlsplit

import pytest
from PIL import Image
from websockets.sync.client import connect

from win_gemini_cli import chat_targets, cli, clipboard, last_chats
from win_gemini_cli.autopilot import (MAX_RECOVERY_ATTEMPTS, CLOSED_TAB, ChatAutopilot, GeminiAutopilot,
                                      reply_to_relay_text, same_chat)
from win_gemini_cli.bridge import BRIDGE_PROTOCOL, BridgeError, BridgeEvent, BrowserBridge
from win_gemini_cli.last_chats import LastChat
from win_gemini_cli.models import ApprovalMode, ExecutionContext
from win_gemini_cli.protocol import (BOOTSTRAP_HEADER, COMPACT_REMINDER, GEMINI_RELAY_REMINDER, RECONNECT_HEADER, USER_TASK_HEADER,
                                     parse_relay_message, reinforce_gemini_relay)
from win_gemini_cli.runner import RelayRunner
from win_gemini_cli.sessions import COLOR_HEX, SessionInfo

CALL_JSON = '{\n  "protocol": "chatcode-relay/v1",\n  "thought": "Read it",\n  "tool_calls": [{"id": "c1", "tool": "fs_read", "args": {"path": "hello.txt"}}]\n}'
GEMINI_TAB = {"id": 41, "window_id": 1, "title": "Neon chat - Gemini", "url": "https://gemini.google.com/app/abc123"}


def _reply(text: str = "", code: str | None = None, **extra: Any) -> dict[str, Any]:
    """A neon_reply event as the extension sends it."""
    data: dict[str, Any] = {
        "tab": GEMINI_TAB,
        "turn_id": "t1",
        "chat_path": "/app/abc123",
        "text": text,
        "code_blocks": [{"lang": "json", "code": code + "\n"}] if code else [],
        "prompt_is_relay": True,
        "answered_send": True,
        "finished_at": time.time() * 1000,
    }
    data.update(extra)
    return data


class FakeNeonBridge:
    """Stands in for a connected extension 0.2+ (feature "neon")."""

    url = "ws://127.0.0.1:17337"
    port = 17337

    def __init__(self, fail: str | None = None, features: tuple[str, ...] = ("neon",)) -> None:
        self.fail = fail
        self.fail_data: dict[str, Any] | None = None  # the tab a message that could not be typed was meant for
        self.cleared_draft = ""  # chatcode's own unsent message the chat page found in its box and replaced
        self.fail_finish: str | None = None  # why chat.finish fails, as when the chat page has reloaded
        self.fail_retrieve: tuple[str, dict[str, Any]] | None = None  # why chat.retrieve fails, and what it says besides
        self.features = features
        self.sent: list[dict[str, Any]] = []
        self.methods: list[str] = []
        self.providers: list[str] = []  # chat switches told to the extension
        self.last_picked: dict | None = None
        self.is_connected = True
        self.provider_synced = True  # the extension knows the chat picked in the web UI
        self.client_info: dict[str, Any] | None = None  # the extension's hello, with its version

    def supports(self, feature: str) -> bool:
        return feature in self.features

    def set_ui_url(self, url: str) -> None:
        self.ui_url = url

    def set_chat_provider(self, provider: str) -> None:
        self.providers.append(provider)

    def request(self, method: str, params: dict | None = None, timeout: float = 15.0) -> Any:
        assert method in ("neon.send", "chat.send", "chat.finish", "chat.retrieve"), method
        params = dict(params or {})
        self.sent.append(params)
        self.methods.append(method)
        if method == "chat.finish":
            if self.fail_finish:
                raise BridgeError(self.fail_finish)
            return {"finishing": True}
        if method == "chat.retrieve" and self.fail_retrieve:
            raise BridgeError(*self.fail_retrieve)
        if self.fail:
            raise BridgeError(self.fail, self.fail_data)
        if method == "chat.retrieve":
            return {"tab": {"id": params["tab_id"], "title": "ChatGPT"},
                    "chat_path": "https://chatgpt.com/c/1", "text": "Recovered answer.",
                    "code_blocks": [], "finished_at": time.time() * 1000}
        if method == "chat.send":
            tab_id = params.get("tab_id", 77)
            return {"tab": {"id": tab_id, "title": "ChatGPT", "url": params["url"]},
                    "chat_path": params.get("chat_path") or params["url"], "submitted": params.get("submit", True),
                    "image_count": len(params.get("images", []))}
        tab_id = params.get("tab_id", 41)
        return {
            "tab": {**GEMINI_TAB, "id": tab_id},
            "chat_path": params.get("chat_path") or "/app",
            "submitted": params.get("submit", True),
            "image_count": len(params.get("images", [])),
            **({"cleared_draft": self.cleared_draft} if self.cleared_draft else {}),
        }

    def poll_events(self) -> list:
        return []


@pytest.fixture
def clipboard_spy(monkeypatch) -> list[str]:
    published: list[str] = []
    monkeypatch.setattr(clipboard, "set_text", lambda text: published.append(text))
    monkeypatch.setattr(clipboard, "get_sequence_number", lambda: 1)
    return published


def _session(tmp_path: Path, bridge: Any, *, enabled: bool = True, max_auto_turns: int = cli.DEFAULT_MAX_AUTO_TURNS) -> cli.RelaySession:
    (tmp_path / "hello.txt").write_text("win-gemini-ok", encoding="utf-8")
    ctx = ExecutionContext(cwd=tmp_path, captures_dir=tmp_path / "caps", session_dir=tmp_path / "logs", bridge=bridge)
    return cli.RelaySession(
        runner=RelayRunner(ctx=ctx, mode=ApprovalMode.TIERED),
        relay_state=clipboard.ClipboardRelayState(),
        autopilot=GeminiAutopilot(bridge, enabled=enabled, max_auto_turns=max_auto_turns),
        auto_watch=True,
    )


# ---------------------------------------------------------------------------- reply text


def test_reply_text_fences_code_blocks_again_for_the_parser():
    data = _reply("Let me read it.\n\nJSON\n" + CALL_JSON, CALL_JSON)
    text = reply_to_relay_text(data)
    assert text.startswith("```json\n{")
    parsed = parse_relay_message(text)
    assert parsed.kind == "tool_calls" and parsed.tool_calls[0].tool == "fs_read"

    # Gemini labels some blocks with a language the parser does not take as JSON; the fence stays bare.
    odd = reply_to_relay_text(_reply("x", None, code_blocks=[{"lang": "code", "code": CALL_JSON}, "junk", {"code": " "}]))
    assert odd.startswith("```\n{") and odd.count("```") == 2
    assert parse_relay_message(odd).kind == "tool_calls"

    assert reply_to_relay_text(_reply("All done: 3 files.")) == "All done: 3 files."


# ---------------------------------------------------------------------------- autopilot routing


def test_send_routes_to_new_chat_then_follows_the_relay_chat():
    bridge = FakeNeonBridge()
    ap = GeminiAutopilot(bridge)
    assert ap.active

    receipt = ap.send("bootstrap", new_chat=True)
    assert bridge.sent[-1] == {"text": "bootstrap", "submit": True, "timeout_ms": 120000, "new_chat": True}
    assert (receipt.tab_id, receipt.chat_path, receipt.submitted) == (41, "/app", True)

    ap.note_reply(_reply("ok", tab={**GEMINI_TAB, "id": 52}, chat_path="/app/zzz"))
    ap.send("tool result")
    assert bridge.sent[-1]["tab_id"] == 52 and bridge.sent[-1]["chat_path"] == "/app/zzz"
    assert "new_chat" not in bridge.sent[-1]

    # Filling the box for the user does not move the relay to another chat.
    bridge.sent.clear()
    ap.send("element", submit=False)
    assert bridge.sent[-1]["submit"] is False and ap.tab_id == 52


def test_autopilot_needs_a_connected_extension_with_the_neon_feature():
    assert not GeminiAutopilot(None).active
    old = FakeNeonBridge(features=())
    ap = GeminiAutopilot(old)
    assert not ap.active and ap.extension_too_old
    gone = FakeNeonBridge()
    gone.is_connected = False
    assert not GeminiAutopilot(gone).available
    assert not GeminiAutopilot(FakeNeonBridge(), enabled=False).active


def test_default_watch_session_types_the_bootstrap_into_gemini(tmp_path, clipboard_spy, monkeypatch):
    bridge = FakeNeonBridge(features=("neon", "web_chat"))
    args = cli.build_arg_parser().parse_args(["--task", "Check my files"])
    ctx = ExecutionContext(tmp_path, tmp_path, tmp_path, bridge=bridge)

    def check_session(session):
        assert session.autopilot.provider == "gemini" and session.autopilot.active
        return 0

    monkeypatch.setattr(cli, "_relay_commands", check_session)
    assert cli._run_relay_session(args, ctx, ApprovalMode.TIERED, [], True) == 0
    assert len(bridge.sent) == 1 and bridge.sent[0]["new_chat"] and "Check my files" in bridge.sent[0]["text"]
    assert bridge.sent[0]["text"].count(GEMINI_RELAY_REMINDER) == 1
    assert bridge.sent[0]["text"].endswith("## Task\nCheck my files")
    assert not clipboard_spy


class _Keys:
    """Stands in for msvcrt: whether a key is waiting in the terminal."""

    def __init__(self, pressed: bool) -> None:
        self.pressed = pressed

    def kbhit(self) -> bool:
        return self.pressed


def test_first_task_can_come_from_the_web_ui(tmp_path, monkeypatch):
    session = _session(tmp_path, FakeNeonBridge())
    session.workspace_ui = object()  # the web UI is open
    monkeypatch.setattr(cli, "msvcrt", _Keys(pressed=False))
    first = session.chat_log.submit("list my files")
    session.chat_log.submit("then read the README")
    assert cli._read_first_task(session) == ("list my files", first, ())
    assert [text for _, text, _, _ in session.chat_log.take()] == ["then read the README"]


def test_typing_in_the_terminal_first_holds_web_ui_messages_back(tmp_path, monkeypatch):
    session = _session(tmp_path, FakeNeonBridge())
    session.workspace_ui = object()
    monkeypatch.setattr(cli, "msvcrt", _Keys(pressed=True))
    monkeypatch.setattr("builtins.input", lambda prompt="": "  check git status ")
    session.chat_log.submit("later")
    assert cli._read_first_task(session) == ("check git status", None, ())
    assert [text for _, text, _, _ in session.chat_log.take()] == ["later"]


def test_web_ui_starts_before_the_first_task_and_can_send_it(tmp_path, clipboard_spy, monkeypatch):
    bridge = FakeNeonBridge()
    args = cli.build_arg_parser().parse_args(["--no-open"])
    ctx = ExecutionContext(tmp_path, tmp_path, tmp_path, bridge=bridge)
    seen: dict[str, Any] = {}

    class Tty:
        @staticmethod
        def isatty() -> bool:
            return True

    def from_web(session):
        assert session.workspace_ui is not None  # up before the first task is asked for
        seen["session"], seen["entry"] = session, session.chat_log.submit("Check my files")
        return session.chat_log.take(limit=1)[0][1], seen["entry"], ()

    monkeypatch.setattr(cli.sys, "stdin", Tty())
    monkeypatch.setattr(cli, "_read_first_task", from_web)
    monkeypatch.setattr(cli, "_relay_commands", lambda session: 0)
    assert cli._run_relay_session(args, ctx, ApprovalMode.TIERED, [], True) == 0
    assert len(bridge.sent) == 1 and bridge.sent[0]["new_chat"] and "Check my files" in bridge.sent[0]["text"]
    users = [e for e in seen["session"].chat_log.snapshot()["entries"] if e["role"] == "user"]
    assert [(e["id"], e["state"], e["new_chat"]) for e in users] == [(seen["entry"], "browser", True)]


@pytest.mark.parametrize("text", ["What is in this screenshot?", ""])
@pytest.mark.parametrize("linked", [False, True])
def test_first_web_task_delivers_images(tmp_path, clipboard_spy, monkeypatch, text, linked):
    bridge = FakeNeonBridge(features=("neon", "neon_images"))
    args = cli.build_arg_parser().parse_args(["--no-open"])
    ctx = ExecutionContext(tmp_path, tmp_path, tmp_path, bridge=bridge)
    read_first = cli._read_first_task
    seen = {}

    def from_web(session):
        if linked:
            session.autopilot.link(GEMINI_TAB, "/app/abc123")
            session.relink = True
        seen["entry"] = session.chat_log.submit(text, images=[_screenshot()])
        seen["session"] = session
        return read_first(session)

    monkeypatch.setattr(cli.sys, "stdin", type("Tty", (), {"isatty": lambda self: True})())
    monkeypatch.setattr(cli, "msvcrt", _Keys(pressed=False))
    monkeypatch.setattr(cli, "_read_first_task", from_web)
    monkeypatch.setattr(cli, "_relay_commands", lambda session: 0)
    assert cli._run_relay_session(args, ctx, ApprovalMode.TIERED, [], True) == 0
    sent, = bridge.sent
    assert bool(sent.get("new_chat")) is not linked
    assert (text or "Look at the attached image.") in sent["text"]
    image, = sent["images"]
    assert base64.b64decode(image["data"])[:2] == b"\xff\xd8"
    assert seen["session"].runner.last_artifacts
    assert not clipboard_spy


def test_no_autopilot_uses_the_clipboard_until_g_turns_it_on(tmp_path, clipboard_spy, monkeypatch):
    bridge = FakeNeonBridge(features=("neon", "web_chat"))
    args = cli.build_arg_parser().parse_args(["--no-autopilot", "--task", "Check my files"])
    ctx = ExecutionContext(tmp_path, tmp_path, tmp_path, bridge=bridge)

    def check_session(session):
        assert not session.autopilot.enabled
        cli._handle_chat_reply(session, _reply("unselected", CALL_JSON))
        assert session.runner.total_calls == 0  # a reply read in Chrome is left alone while the autopilot is off
        cli._handle_command_action("g", session)
        assert session.autopilot.active
        return 0

    monkeypatch.setattr(cli, "_relay_commands", check_session)
    assert cli._run_relay_session(args, ctx, ApprovalMode.TIERED, [], True) == 0
    assert len(clipboard_spy) == 1 and "Check my files" in clipboard_spy[0]
    assert not bridge.sent


def test_web_target_requires_current_delivery_and_capability():
    url = "https://local.example/chat"
    old = ChatAutopilot(FakeNeonBridge(), provider="web", chat_url=url)
    assert not old.available and old.extension_too_old
    ap = ChatAutopilot(FakeNeonBridge(features=("web_chat",)), provider="web", chat_url=url)
    ap.tab_id, ap.pending_delivery = 7, "current"
    reply = {"provider": "web", "tab": {"id": 7}, "delivery_id": "current"}
    assert ap.accepts_reply(reply)
    for different in ({"provider": "gemini"}, {"tab": {"id": 8}}, {"delivery_id": "previous"}):
        assert not ap.accepts_reply({**reply, **different})
    ap.note_reply(reply)
    assert not ap.accepts_reply(reply)


def test_the_chat_is_picked_in_the_web_ui_not_on_the_command_line(tmp_path):
    for argv in (["--gemini"], ["--chat-url", "https://chatgpt.com/"], ["--reply-selector", ".reply"]):
        with pytest.raises(SystemExit):
            cli.main(argv)
    saved = tmp_path / "chat-target.json"
    assert chat_targets.load(saved) == chat_targets.BUILT_IN["gemini"]  # nothing picked yet
    for data in ({"target": "chatgpt"}, {"target": "custom", "url": " https://chat.example.test/new ",
                                         "selectors": {"composer": "#box", "reply": " "}}):
        target = chat_targets.parse_target(data)
        chat_targets.save(saved, target)
        assert chat_targets.load(saved) == target
    assert target.name == "chat.example.test" and target.selectors == {"composer": "#box"}
    saved.write_text("{not json", encoding="utf-8")
    assert chat_targets.load(saved) == chat_targets.BUILT_IN["gemini"]
    for bad in ({"target": "bard"}, {"target": "custom", "url": "file:///C:/chat.html"},
                {"target": "custom", "url": "https://me:secret@chat.example.test/"},
                {"target": "custom", "url": "https://chat.example.test/", "selectors": {"script": "x"}}, "gemini"):
        with pytest.raises(ValueError):
            chat_targets.parse_target(bad)


def _web_session(tmp_path: Path, bridge: Any) -> cli.RelaySession:
    session = _session(tmp_path, bridge)
    session.target_file = tmp_path / "data" / "chat-target.json"
    return session


def test_picking_a_chat_in_the_web_ui_starts_a_relay_chat_there(tmp_path, clipboard_spy):
    bridge = FakeNeonBridge(features=("neon", "web_chat", "chat_targets"))
    session = _web_session(tmp_path, bridge)
    with pytest.raises(ValueError, match="listed chats"):
        session.chat_log.change_target({"target": "nope"})
    session.chat_log.change_target({"target": "chatgpt"})
    assert session.chat_log.snapshot()["status"]["target_pending"] == "chatgpt"
    cli._deliver_web_messages(session)

    ap = session.autopilot
    assert (ap.provider, ap.name, ap.chat_url) == ("web", "ChatGPT", "https://chatgpt.com/")
    assert bridge.providers == ["web"] and bridge.methods == ["chat.send"]
    sent = bridge.sent[-1]
    assert GEMINI_RELAY_REMINDER not in sent["text"]
    assert sent["new_chat"] and sent["url"] == "https://chatgpt.com/" and sent["selectors"]["composer"]
    assert BOOTSTRAP_HEADER in sent["text"]
    assert ap.tab_id == 77 and not clipboard_spy
    status = session.chat_log.snapshot()["status"]
    assert (status["target"], status["target_pending"], status["delivery"]) == ("chatgpt", None, "browser")
    assert [t[0] for t in status["targets"]] == ["gemini", "chatgpt", "claude", "grok", "deepseek", "qwen", "custom", "clipboard"]
    # Every listed chat can be picked.
    for choice, name, _ in status["targets"]:
        if choice != "custom":
            assert chat_targets.parse_target({"target": choice}).name == name
    notices = [e["text"] for e in session.chat_log.snapshot()["entries"] if e["role"] == "notice"]
    assert notices == ["Chat: ChatGPT."]
    # Remembered for the next run.
    assert chat_targets.load(session.target_file).id == "chatgpt"

    # Once the chat has answered, a follow-up goes to the same ChatGPT tab; a new chat reuses its window.
    cli._handle_chat_reply(session, {"provider": "web", "tab": {"id": 77}, "chat_path": "https://chatgpt.com/c/1",
                                     "delivery_id": ap.pending_delivery, "text": "Ready.", "code_blocks": []})
    session.chat_log.submit("list my files")
    session.chat_log.submit("", new_chat=True)
    cli._deliver_web_messages(session)
    assert bridge.sent[-2]["tab_id"] == 77 and "new_chat" not in bridge.sent[-2]
    assert bridge.sent[-1]["new_chat"] and bridge.sent[-1]["reuse_tab_id"] == 77


def test_a_chat_site_that_drops_the_message_is_reported_and_the_message_copied(tmp_path, clipboard_spy, capsys):
    bridge = FakeNeonBridge(features=("neon", "web_chat", "chat_targets"))
    session = _web_session(tmp_path, bridge)
    session.chat_log.change_target({"target": "chatgpt"})
    cli._deliver_web_messages(session)
    ap = session.autopilot
    delivery = ap.pending_delivery
    assert delivery and not clipboard_spy
    failure = {"provider": "web", "tab": {"id": 77, "title": "ChatGPT"}, "chat_path": "https://chatgpt.com/",
               "delivery_id": delivery, "finished_at": time.time() * 1000,
               "error": 'ChatGPT took the message back without answering. ChatGPT says: "Sign in to continue".'}

    cli._handle_chat_reply(session, {**failure, "delivery_id": "an earlier one"})  # not this message: ignored
    assert ap.pending_delivery == delivery and not clipboard_spy

    cli._handle_chat_reply(session, failure)
    assert ap.pending_delivery is None
    assert clipboard_spy == [bridge.sent[-1]["text"]]  # the bootstrap, ready to paste by hand
    assert '"Sign in to continue"' in _flat(capsys.readouterr().out)
    notice =session.chat_log.snapshot()["entries"][-1]
    assert notice["role"] == "notice" and notice["text"].startswith("ChatGPT took the message back")
    assert "copied to the clipboard" in notice["text"]
    assert notice["alert"]  # the relay waits for the user: the phone hears about it
    # A reply that turns up afterwards no longer runs anything.
    cli._handle_chat_reply(session, {**failure, "error": None, "text": "", "code_blocks": [{"code": CALL_JSON}]})
    assert len(bridge.sent) == 1


class _Events:
    """A bridge that has these events queued, as the extension sent them."""

    def __init__(self, *events: BridgeEvent) -> None:
        self.events = list(events)

    def poll_events(self) -> list[BridgeEvent]:
        events, self.events = self.events, []
        return events


def test_a_message_the_page_lost_sight_of_is_logged_and_pauses_without_sending_it_again(tmp_path, clipboard_spy, capsys):
    bridge = FakeNeonBridge(features=("neon", "web_chat", "chat_targets", "chat_progress", "chat_retrieve"))
    session = _web_session(tmp_path, bridge)
    session.chat_log.change_target({"target": "chatgpt"})
    cli._deliver_web_messages(session)
    ap = session.autopilot
    delivery = ap.pending_delivery
    assert delivery and ap.recover_after is not None
    page = {"tab": {"id": 77, "title": "ChatGPT"}, "chat_path": "https://chatgpt.com/", "delivery_id": delivery}
    missing = {"prompt": False, "reply": False, "here": True, "busy": False, "in_box": False, "turns": 0}
    found = {**missing, "prompt": True, "reply": True, "turns": 1}
    recheck = {**page, "outcome": "resumed", "hidden": True, "scrolled": True, "waited_ms": 1240, "turns_at_send": 0,
               "before": missing, "after": found}
    note = lambda data: cli._note_recheck(session, data)  # noqa: E731

    # The page looked again, in its hidden tab after scrolling once, found the message and its answer, and carries
    # on: the terminal keeps waiting for the reply, and logs what the page saw.
    cli._process_bridge_events(_Events(BridgeEvent("chat_recheck", {**recheck, "delivery_id": "an earlier one"}),
                                       BridgeEvent("chat_recheck", recheck)), on_chat_recheck=note)
    assert ap.pending_delivery == delivery
    out = _flat(capsys.readouterr().out)
    assert ("ChatGPT stopped showing the message, so chatcode looked again in its hidden tab, scrolled to the end. "
            "Before: message missing, answer missing. After 1.2 s: message shown, answer shown. Carrying on.") in out

    # Later the message goes again, and this time it does not come back.
    cli._process_bridge_events(_Events(BridgeEvent("chat_recheck", {**recheck, "outcome": "paused", "scrolled": False,
                                                                    "waited_ms": 5030, "after": missing})),
                               on_chat_recheck=note)
    assert "in its hidden tab, without scrolling. Before: message missing, answer missing. After 5.0 s: message " \
           "missing, answer missing. Pausing." in _flat(capsys.readouterr().out)
    logged = [json.loads(line) for line in session.runner.log_path.read_text(encoding="utf-8").splitlines()]
    assert [{key: value for key, value in entry.items() if key != "ts"} for entry in logged] == [
        {"event": "chat_recheck", "site": "ChatGPT", "chat_path": "https://chatgpt.com/", "delivery_id": delivery,
         "outcome": "resumed", "hidden": True, "scrolled": True, "waited_ms": 1240, "turns_at_send": 0,
         "before": missing, "after": found},
        {"event": "chat_recheck", "site": "ChatGPT", "chat_path": "https://chatgpt.com/", "delivery_id": delivery,
         "outcome": "paused", "hidden": True, "scrolled": False, "waited_ms": 5030, "turns_at_send": 0,
         "before": missing, "after": missing},
    ]

    error = "ChatGPT no longer shows the message, even scrolled to the end of the conversation."
    cli._handle_chat_reply(session, {**page, "provider": "web", "finished_at": time.time() * 1000, "paused": True,
                                     "error": error})
    # Paused: the message may well be in the chat, so it is neither typed again nor copied for pasting, and nothing
    # retrieves the answer without the user.
    assert ap.pending_delivery is None and ap.recover_after is None and not ap.auto_recovery_due()
    assert bridge.methods == ["chat.send"] and not clipboard_spy
    assert "Paused: chatcode did not send the message again." in _flat(capsys.readouterr().out)
    notice = session.chat_log.snapshot()["entries"][-1]
    assert notice["role"] == "notice" and notice["alert"] and notice["text"].startswith(error)
    assert "chatcode paused and did not send the message again" in notice["text"]
    assert notice["actions"] == ["retrieve", "show_chat", "resend"]
    # Once the chat shows the message with its answer, the user takes the answer: still one message sent.
    cli._web_action(session, "retrieve")
    assert bridge.methods == ["chat.send", "chat.retrieve"]
    assert session.chat_log.snapshot()["entries"][-1]["text"] == "Recovered answer."


def test_the_chat_view_shows_what_the_chat_page_sees_and_can_take_the_answer_so_far(tmp_path, clipboard_spy):
    bridge = FakeNeonBridge(features=("neon", "web_chat", "chat_targets", "chat_progress"))
    session = _web_session(tmp_path, bridge)
    session.chat_log.change_target({"target": "chatgpt"})
    cli._deliver_web_messages(session)
    ap = session.autopilot
    delivery = ap.pending_delivery
    waiting = lambda: session.chat_log.snapshot()["status"]["waiting"]
    assert waiting() == {"text": "Waiting for ChatGPT to answer (0 s).", "can_finish": True, "stalled": False}

    report = {"provider": "web", "tab": {"id": 77, "title": "ChatGPT"}, "chat_path": "https://chatgpt.com/c/1",
              "delivery_id": delivery, "chars": 0, "busy": True, "guessed": False}
    ap.note_progress({**report, "delivery_id": "an earlier one"})  # not this message: ignored
    assert waiting()["text"] == "Waiting for ChatGPT to answer (0 s)."
    ap.note_progress(report)
    assert waiting()["text"] == "ChatGPT is working on an answer (0 s): no answer text on its page yet."
    long = "Here is what\n\n" + "x" * 120
    ap.note_progress({**report, "chars": len(long), "text": long, "code_blocks": []})
    assert waiting()["draft"] == long
    assert waiting()["text"] == "ChatGPT is answering (0 s): 134 characters so far, and it shows a stop button."
    ap.note_progress({**report, "chars": 12, "text": "Here is what", "code_blocks": []})
    ap.note_progress({**report, "chars": 12, "busy": False})  # the answer has not changed since: its text stays
    assert waiting()["text"] == ('ChatGPT\'s answer has 12 characters (0 s). It counts as finished once it stops '
                                 'changing for 3 seconds.')
    assert waiting()["draft"] == "Here is what"
    ap.sent_at -= 75
    ap.progress_at -= 12  # the page has not reported for 12 seconds
    assert waiting()["text"].startswith("ChatGPT's page stopped reporting 12 s ago: it may have reloaded.")
    # The phone hears of it only after minutes: Chrome slows a minimised window's page to once a minute.
    assert not waiting()["stalled"]
    ap.progress_at -= 180
    assert waiting()["stalled"]
    ap.progress_at += 180
    kept = ap.progress
    ap.progress = None
    assert waiting()["text"].startswith("Waiting for ChatGPT to answer (1 min 15 s), but its page has not reported")
    ap.progress = kept

    # "Use the answer so far": the page sends what it shows, which arrives as the reply.
    session.chat_log.finish_answer()
    cli._deliver_web_messages(session)
    assert bridge.methods[-1] == "chat.finish" and bridge.sent[-1] == {"delivery_id": delivery}
    assert ap.pending_delivery == delivery
    cli._handle_chat_reply(session, {**report, "text": "Here is what I found so far.", "code_blocks": []})
    assert waiting() is None
    assert session.chat_log.snapshot()["entries"][-1]["text"] == "Here is what I found so far."
    asked = len(bridge.methods)
    session.chat_log.finish_answer()  # pressed again once the answer is in: nothing more to take
    cli._deliver_web_messages(session)
    assert len(bridge.methods) == asked

    # The page reloaded while the next answer came: nothing watches for it there any more. What it reported of the
    # answer before then is used.
    bridge.fail_finish = "chatcode is no longer watching the ChatGPT page: it may have reloaded."
    session.chat_log.submit("and then?")
    cli._deliver_web_messages(session)
    assert ap.pending_delivery and ap.pending_delivery != delivery
    ap.note_progress({**report, "delivery_id": ap.pending_delivery, "chars": 9, "text": "Then this", "code_blocks": []})
    session.chat_log.finish_answer()
    cli._deliver_web_messages(session)
    assert ap.pending_delivery is None and waiting() is None
    notice, answer = session.chat_log.snapshot()["entries"][-2:]
    assert notice["role"] == "notice" and notice["text"] == (
        "chatcode is no longer watching the ChatGPT page: it may have reloaded. Using the answer it last reported "
        "(9 characters).")
    assert answer["role"] == "assistant" and answer["text"] == "Then this"

    # The same, before the page reported any answer: the user copies it.
    session.chat_log.submit("and after that?")
    cli._deliver_web_messages(session)
    session.chat_log.finish_answer()
    cli._deliver_web_messages(session)
    assert ap.pending_delivery is None and waiting() is None
    assert session.chat_log.snapshot()["entries"][-1]["text"] == (
        "chatcode is no longer watching the ChatGPT page: it may have reloaded. "
        "Copy the answer from the ChatGPT window yourself.")


def test_retrieve_answer_after_interruption_without_resending(tmp_path, clipboard_spy):
    bridge = FakeNeonBridge(features=("neon", "web_chat", "chat_targets", "chat_progress", "chat_retrieve"))
    session = _web_session(tmp_path, bridge)
    session.chat_log.change_target({"target": "chatgpt"})
    cli._deliver_web_messages(session)
    ap = session.autopilot
    original = ap.pending_delivery
    failure = {"provider": "web", "tab": {"id": ap.tab_id}, "delivery_id": original,
               "finished_at": time.time() * 1000, "error": "Watch interrupted"}
    cli._handle_chat_reply(session, failure)
    assert ap.pending_delivery is None and ap.can_retrieve
    assert "retrieve" in [a[0] for a in session.chat_log.snapshot()["status"]["actions"]]
    bridge.fail = "Page not ready"
    cli._web_action(session, "retrieve")
    assert ap.can_retrieve and ap.pending_delivery is None
    bridge.fail = None
    cli._web_action(session, "retrieve")
    assert bridge.methods == ["chat.send", "chat.retrieve", "chat.retrieve"]
    assert ap.pending_delivery is None and not ap.can_retrieve
    assert session.chat_log.snapshot()["entries"][-1]["text"] == "Recovered answer."
    cli._handle_chat_reply(session, {**failure, "error": None, "text": "Late duplicate"})
    assert session.chat_log.snapshot()["entries"][-1]["text"] == "Recovered answer."


def test_retrieve_is_offered_only_when_the_send_failed_or_the_page_went_quiet(tmp_path, clipboard_spy, monkeypatch):
    bridge = FakeNeonBridge(features=("neon", "web_chat", "chat_targets", "chat_progress", "chat_retrieve"))
    session = _web_session(tmp_path, bridge)
    ap = session.autopilot

    def offered() -> bool:
        return "retrieve" in [a[0] for a in session.chat_log.snapshot()["status"]["actions"]]

    session.chat_log.change_target({"target": "chatgpt"})
    cli._deliver_web_messages(session)
    assert ap.pending_delivery and ap.can_retrieve and not offered()  # just sent: a normal wait
    ap.sent_at -= 12
    assert offered()  # the page never reported
    report = {"provider": "web", "tab": {"id": ap.tab_id}, "chat_path": "https://chatgpt.com/c/1",
              "delivery_id": ap.pending_delivery, "busy": True, "chars": 0}
    ap.note_progress(report)
    assert not offered()  # still answering, however long it takes
    ap.progress_at -= 12
    assert offered()  # the page went quiet
    cli._handle_chat_reply(session, {**report, "text": "Done.", "code_blocks": []})
    assert ap.pending_delivery is None and not offered()

    # The web UI asks for the status while the next message is being typed in.
    during = []
    request = bridge.request

    def watched(method, params=None, timeout=15.0):
        during.append((method, ap.can_retrieve, offered()))
        return request(method, params, timeout)

    monkeypatch.setattr(bridge, "request", watched)
    session.chat_log.submit("and then?")
    cli._deliver_web_messages(session)
    assert during == [("chat.send", True, False)] and not offered()
    cli._handle_chat_reply(session, {**report, "delivery_id": ap.pending_delivery, "text": "Then this.", "code_blocks": []})

    # Sending failed at acceptance, so nothing watches for an answer: offered at once and auto-recovery is scheduled.
    bridge.fail = "ChatGPT did not show the message as sent. Check the chat before sending it again."
    bridge.fail_data = {"stage": "acceptance"}
    session.chat_log.submit("and after that?")
    cli._deliver_web_messages(session)
    assert ap.pending_delivery is None and not ap.sending and offered() and ap.recover_after is not None

    # Nothing was typed in, but the message went to the clipboard: once the user pastes it into the chat, its answer is
    # found without their copying it back. The notice says so.
    ap.recover_after = None
    bridge.fail = "ChatGPT is still answering. No new message was sent."
    bridge.fail_data = {"stage": "before-typing"}
    session.chat_log.submit("one more?")
    cli._deliver_web_messages(session)
    assert ap.recover_after is not None and ap.recover_text.endswith("\none more?") and offered()
    assert "no need to copy the answer" in session.chat_log.snapshot()["entries"][-1]["text"]

    # The page took the message back out of its box: it goes again at once (see the attachment tests), not looked for.
    ap.recover_after = None
    bridge.fail_data = {"stage": "attachments"}
    session.chat_log.submit("and the last one?")
    cli._deliver_web_messages(session)
    assert ap.recover_after is None


def _chatgpt_relay(tmp_path: Path) -> tuple[FakeNeonBridge, cli.RelaySession, dict[str, Any]]:
    """A web session whose startup prompt is in ChatGPT, and the start of a reply from its tab."""
    bridge = FakeNeonBridge(features=("neon", "web_chat", "chat_targets", "chat_progress", "chat_retrieve"))
    session = _web_session(tmp_path, bridge)
    session.chat_log.change_target({"target": "chatgpt"})
    cli._deliver_web_messages(session)
    reply = {"provider": "web", "tab": {"id": session.autopilot.tab_id}, "chat_path": "https://chatgpt.com/c/1"}
    return bridge, session, reply


def _state(session: cli.RelaySession, entry_id: int) -> str:
    return next(e for e in session.chat_log.snapshot()["entries"] if e["id"] == entry_id)["state"]


def test_a_message_typed_while_the_chat_answers_goes_with_the_next_tool_result(tmp_path, clipboard_spy):
    """A question typed in the web UI while ChatGPT wrote its answer to a tool result used to be typed in at once: it
    found ChatGPT still answering and went to the clipboard, and chatcode stopped waiting for the answer being written.
    The tool calls in that answer never ran, and chatcode looked for the question's answer instead."""
    (tmp_path / "next.txt").write_text("more", encoding="utf-8")
    bridge, session, reply = _chatgpt_relay(tmp_path)
    ap = session.autopilot
    cli._handle_chat_reply(session, {**reply, "delivery_id": ap.pending_delivery, "text": "",
                                     "code_blocks": [{"code": CALL_JSON}]})
    results, sends = ap.pending_delivery, len(bridge.sent)
    assert results and bridge.sent[-1]["text"].startswith("[WINDOWS TOOL RESULT")

    question = session.chat_log.submit("how close are we to completion?")
    cli._deliver_web_messages(session)
    cli._deliver_web_messages(session)
    assert len(bridge.sent) == sends and ap.pending_delivery == results and _state(session, question) == "held"

    # The answer to the result comes, with more tool calls: the question goes with their result, in the user's words.
    cli._handle_chat_reply(session, {**reply, "delivery_id": results, "text": "",
                                     "code_blocks": [{"code": CALL_JSON.replace("hello.txt", "next.txt")}]})
    assert len(bridge.sent) == sends + 1 and _state(session, question) == "browser"
    sent = bridge.sent[-1]["text"]
    assert sent.startswith("[WINDOWS TOOL RESULT") and "user_note: how close are we to completion?" in sent
    assert "more" in sent and not session.held_messages
    cli._deliver_web_messages(session)
    assert len(bridge.sent) == sends + 1  # sent once


def test_messages_held_while_the_chat_answers_go_together_once_it_is_done(tmp_path, clipboard_spy, monkeypatch):
    bridge, session, reply = _chatgpt_relay(tmp_path)
    ap = session.autopilot
    awaited, sends = ap.pending_delivery, len(bridge.sent)
    first, second = session.chat_log.submit("one thing"), session.chat_log.submit("and another")
    cli._deliver_web_messages(session)
    monkeypatch.setattr("builtins.input", lambda _prompt="": "and from the terminal")  # [t]
    assert cli._handle_command_action("t", session)
    third = session.chat_log.snapshot()["entries"][-1]["id"]
    assert len(bridge.sent) == sends
    assert [_state(session, e) for e in (first, second, third)] == ["held", "held", "held"]

    # The chat answers without a tool call: nothing more is coming, so the messages go, as one.
    cli._handle_chat_reply(session, {**reply, "delivery_id": awaited, "text": "Done.", "code_blocks": []})
    cli._deliver_web_messages(session)
    assert len(bridge.sent) == sends + 1 and bridge.sent[-1]["text"].startswith(USER_TASK_HEADER)
    assert bridge.sent[-1]["text"].endswith("\n\none thing\n\nand another\n\nand from the terminal")
    assert [_state(session, e) for e in (first, second, third)] == ["browser"] * 3 and not session.held_messages

    # With nothing awaited, a message goes at once, as before.
    ap.pending_delivery = ap.recover_after = None
    third = session.chat_log.submit("a third")
    cli._deliver_web_messages(session)
    assert bridge.sent[-1]["text"].endswith("\n\na third") and _state(session, third) == "browser"


def test_messages_held_for_a_chat_left_before_it_finished_are_not_sent_elsewhere(tmp_path, clipboard_spy):
    bridge, session, _ = _chatgpt_relay(tmp_path)
    question = session.chat_log.submit("how far along are you?")
    cli._deliver_web_messages(session)
    assert _state(session, question) == "held"
    session.chat_log.submit("start over", new_chat=True)
    cli._deliver_web_messages(session)
    assert bridge.sent[-1]["new_chat"] and bridge.sent[-1]["text"].endswith("## Task\nstart over")
    assert "how far along" not in bridge.sent[-1]["text"] and _state(session, question) == "failed"
    notice = [e for e in session.chat_log.snapshot()["entries"] if e["role"] == "notice"][-1]
    assert notice["text"].startswith("Not sent: “how far along are you?”. It was held for the last chat")
    assert not session.held_messages

    # Likewise when another site is picked.
    other = session.chat_log.submit("and this?")
    session.chat_log.change_target({"target": "claude"})
    cli._deliver_web_messages(session)
    assert _state(session, other) == "failed" and bridge.sent[-1]["url"] == "https://claude.ai/new"
    assert "and this?" not in bridge.sent[-1]["text"]


def test_a_message_typed_while_tool_calls_run_goes_with_their_result(tmp_path, clipboard_spy, monkeypatch):
    bridge, session, reply = _chatgpt_relay(tmp_path)
    ap = session.autopilot
    typed: list[int] = []
    execute = RelayRunner.execute_batch

    def run(self, *args, **kwargs):
        typed.append(session.chat_log.submit("also check the logs"))
        return execute(self, *args, **kwargs)

    monkeypatch.setattr(RelayRunner, "execute_batch", run)
    cli._handle_chat_reply(session, {**reply, "delivery_id": ap.pending_delivery, "text": "",
                                     "code_blocks": [{"code": CALL_JSON}]})
    sent = bridge.sent[-1]["text"]
    assert sent.startswith("[WINDOWS TOOL RESULT") and "user_note: also check the logs" in sent
    assert _state(session, typed[0]) == "browser"
    sends = len(bridge.sent)
    cli._deliver_web_messages(session)
    assert len(bridge.sent) == sends


def test_a_send_the_page_does_not_type_leaves_the_earlier_answer_awaited(tmp_path, clipboard_spy):
    """A message the chat page took none of, as while the chat still answers, used to end the wait for the answer to
    the message before it: that answer, and the tool calls in it, were ignored when they came."""
    bridge, session, reply = _chatgpt_relay(tmp_path)
    ap = session.autopilot
    awaited, recover_text = ap.pending_delivery, ap.recover_text
    bridge.fail, bridge.fail_data = "ChatGPT is still answering. No new message was sent.", {"stage": "before-typing"}
    assert cli._deliver(session, "Are you there?", "a question") == "clipboard"
    assert ap.pending_delivery == awaited and ap.recover_text == recover_text
    assert "no need to copy the answer" not in session.chat_log.snapshot()["entries"][-1]["text"]  # not that message's

    bridge.fail = bridge.fail_data = None
    cli._handle_chat_reply(session, {**reply, "delivery_id": awaited, "text": "", "code_blocks": [{"code": CALL_JSON}]})
    assert bridge.sent[-1]["text"].startswith("[WINDOWS TOOL RESULT")
    # Typed in at least in part, the new message may be in the chat: its answer is the one looked for, as before.
    results = ap.pending_delivery
    bridge.fail, bridge.fail_data = "Could not confirm the full draft on ChatGPT.", {"stage": "typing"}
    cli._deliver(session, "Are you there?", "a question")
    assert ap.pending_delivery is None and ap.recover_text.endswith("Are you there?") and results


def test_auto_recovery_retries_without_resending(tmp_path, clipboard_spy):
    bridge = FakeNeonBridge(features=("neon", "web_chat", "chat_targets", "chat_progress", "chat_retrieve"))
    session = _web_session(tmp_path, bridge)
    session.chat_log.change_target({"target": "chatgpt"})
    cli._deliver_web_messages(session)
    ap = session.autopilot
    original = ap.pending_delivery
    ap.sent_at -= 20
    ap.recover_after = 0
    bridge.fail = "Page not ready"
    cli._try_auto_recovery(session)
    assert bridge.methods == ["chat.send", "chat.retrieve"]
    assert ap.pending_delivery == original
    cli._try_auto_recovery(session)
    assert len(bridge.methods) == 2
    bridge.fail = None
    ap.recover_after = 0
    cli._try_auto_recovery(session)
    assert bridge.methods == ["chat.send", "chat.retrieve", "chat.retrieve"]
    assert not ap.can_retrieve and ap.pending_delivery is None
    assert session.chat_log.snapshot()["entries"][-1]["text"] == "Recovered answer."
    cli._handle_chat_reply(session, {"provider": "web", "tab": {"id": ap.tab_id}, "delivery_id": original, "text": "Late duplicate"})
    assert session.chat_log.snapshot()["entries"][-1]["text"] == "Recovered answer."


def test_an_answer_that_outlasts_the_watch_is_found_even_after_a_resend_finds_the_chat_answering(tmp_path, clipboard_spy):
    """Live, Dec 15 2026: ChatGPT took more than 10 minutes to write an answer of whole files. The watch gave up, and
    chatcode took the message as dropped; a resend found ChatGPT still answering, and that ended the looking for the
    answer, which then sat finished on the page for an hour."""
    bridge = FakeNeonBridge(features=("neon", "web_chat", "chat_targets", "chat_progress", "chat_retrieve"))
    session = _web_session(tmp_path, bridge)
    session.chat_log.change_target({"target": "chatgpt"})
    cli._deliver_web_messages(session)
    ap = session.autopilot
    ap.note_reply({})
    result = "[WINDOWS TOOL RESULT | chatcode-relay/v1]\n\nStaged sail, sailing and row."
    assert cli._deliver(session, result, "[WINDOWS TOOL RESULT]", automatic=True) == "browser"
    delivery = ap.pending_delivery
    assert delivery and not clipboard_spy

    # The watch ends before the answer does: chatcode keeps looking for it, copies nothing, and does not offer to send
    # the message again, which would find the chat still answering.
    cli._handle_chat_reply(session, {"provider": "web", "tab": {"id": ap.tab_id}, "chat_path": "https://chatgpt.com/c/1",
                                     "delivery_id": delivery, "finished_at": time.time() * 1000,
                                     "error": "ChatGPT did not finish an answer within 62 minutes.", "timed_out": True})
    notice = session.chat_log.snapshot()["entries"][-1]
    assert notice["text"] == ("ChatGPT did not finish an answer within 62 minutes. chatcode stopped watching the answer "
                              "as it comes, and now looks for it below the message every 30 seconds, for up to 20 "
                              "minutes, without sending anything again.")
    assert notice["actions"] == ["retrieve", "show_chat"] and not notice.get("alert") and not clipboard_spy
    assert ap.pending_delivery is None and ap.recover_after is not None and ap.retrieve_needed
    assert '"event": "answer_timed_out"' in session.runner.log_path.read_text(encoding="utf-8")
    # An older extension says the same without timed_out.
    assert cli._ANSWER_TIMED_OUT.search("ChatGPT did not finish an answer within 10 minutes.")

    ap.recover_after = 0
    bridge.fail_retrieve = ("The chat is still answering. Try again when it has finished.", {})
    cli._try_auto_recovery(session)
    assert bridge.methods[-1] == "chat.retrieve"
    # Sent again from the menu, it is not typed in: the chat is still answering ...
    bridge.fail, bridge.fail_data = "ChatGPT is still answering. No new message was sent.", {"stage": "before-typing"}
    cli._web_action(session, "resend")
    assert bridge.methods[-1] == "chat.send"
    # ... and the looking goes on: once the answer is complete, it is found.
    assert ap.recover_after is not None and ap.recovery_attempts == 1
    assert "finds the answer below it by itself" in session.chat_log.snapshot()["entries"][-1]["text"]
    bridge.fail = bridge.fail_data = bridge.fail_retrieve = None
    ap.recover_after = 0
    cli._try_auto_recovery(session)
    assert bridge.methods[-1] == "chat.retrieve"
    assert session.chat_log.snapshot()["entries"][-1]["text"] == "Recovered answer."


def test_web_duplicate_detection_preserves_spaces_inside_arguments():
    ap = ChatAutopilot(FakeNeonBridge(), provider="web")
    assert not ap.seen_from_other_source(CALL_JSON, "clipboard")
    assert ap.seen_from_other_source(json.dumps(json.loads(CALL_JSON), sort_keys=True), "clipboard")
    assert not ap.seen_from_other_source(CALL_JSON.replace("hello.txt", "hello .txt"), "clipboard")


def test_an_extension_without_progress_reports_shows_only_that_the_answer_is_awaited(tmp_path, clipboard_spy):
    bridge = FakeNeonBridge(features=("neon", "web_chat", "chat_targets"))
    session = _web_session(tmp_path, bridge)
    session.chat_log.change_target({"target": "chatgpt"})
    cli._deliver_web_messages(session)
    assert session.chat_log.snapshot()["status"]["waiting"] == {
        "text": "Waiting for ChatGPT to answer (0 s). Reload the chatcode bridge extension to see its progress.",
        "can_finish": False, "stalled": False}
    # Without reports there is no telling a stalled page from a long answer: the phone is not told it stalled.
    session.autopilot.sent_at -= 600
    assert not session.chat_log.snapshot()["status"]["waiting"]["stalled"]


def test_messages_typed_before_a_switch_go_to_the_chat_they_were_typed_for(tmp_path, clipboard_spy):
    bridge = FakeNeonBridge(features=("neon", "web_chat", "chat_targets"))
    session = _web_session(tmp_path, bridge)
    session.chat_log.submit("for gemini")
    session.chat_log.change_target({"target": "claude"})
    session.chat_log.submit("for claude")
    cli._deliver_web_messages(session)
    assert bridge.methods == ["neon.send", "chat.send"]
    assert "for gemini" in bridge.sent[0]["text"]
    assert bridge.sent[1]["new_chat"] and bridge.sent[1]["url"] == "https://claude.ai/new"
    # The message for Claude waits for Claude to answer the startup prompt.
    ap = session.autopilot
    cli._handle_chat_reply(session, {"provider": "web", "tab": {"id": 77}, "chat_path": "https://claude.ai/chat/1",
                                     "delivery_id": ap.pending_delivery, "text": "Ready.", "code_blocks": []})
    cli._deliver_web_messages(session)
    assert bridge.methods == ["neon.send", "chat.send", "chat.send"]
    assert "for claude" in bridge.sent[2]["text"] and bridge.sent[2]["tab_id"] == 77


def test_clipboard_pick_stops_typing_into_chats_until_another_chat_is_picked(tmp_path, clipboard_spy):
    bridge = FakeNeonBridge(features=("neon", "web_chat", "chat_targets"))
    session = _web_session(tmp_path, bridge)
    session.chat_log.change_target({"target": "clipboard"})
    session.chat_log.submit("copy me")
    cli._deliver_web_messages(session)
    assert not bridge.sent and bridge.providers == ["clipboard"]
    assert len(clipboard_spy) == 1 and "copy me" in clipboard_spy[0]
    assert session.chat_log.snapshot()["status"]["delivery"] == "clipboard"
    cli._handle_command_action("g", session)  # [g] cannot type into a chat that is not picked
    assert not session.autopilot.enabled

    session.chat_log.change_target({"target": "gemini"})
    cli._deliver_web_messages(session)
    assert session.autopilot.active and bridge.methods == ["neon.send"] and bridge.sent[0]["new_chat"]


def test_a_failed_switch_is_reported_in_the_web_ui(tmp_path, clipboard_spy):
    bridge = FakeNeonBridge(fail="ChatGPT shows a dialog: “Stay logged out”.", features=("neon", "web_chat", "chat_targets"))
    session = _web_session(tmp_path, bridge)
    session.chat_log.change_target({"target": "chatgpt"})
    cli._deliver_web_messages(session)
    assert len(clipboard_spy) == 1  # the bootstrap is on the clipboard instead
    notices = [e["text"] for e in session.chat_log.snapshot()["entries"] if e["role"] == "notice"]
    assert notices[-1].startswith("Could not type into ChatGPT: ChatGPT shows a dialog") and "clipboard" in notices[-1]


def test_an_extension_that_cannot_follow_a_switch_asks_to_be_reloaded(tmp_path, clipboard_spy):
    bridge = FakeNeonBridge(features=("neon", "web_chat"))
    session = _web_session(tmp_path, bridge)
    bridge.set_chat_provider = lambda provider: setattr(bridge, "provider_synced", provider == "gemini")
    session.chat_log.change_target({"target": "chatgpt"})
    cli._deliver_web_messages(session)
    assert not bridge.sent and len(clipboard_spy) == 1
    assert "Reload the chatcode bridge extension" in session.chat_log.snapshot()["status"]["label"]


def test_the_chat_picked_last_time_gets_the_bootstrap(tmp_path, clipboard_spy, monkeypatch):
    chat_targets.save(cli._target_file(), chat_targets.BUILT_IN["chatgpt"])
    bridge = FakeNeonBridge(features=("neon", "web_chat", "chat_targets"))
    args = cli.build_arg_parser().parse_args(["--task", "Check my files"])
    ctx = ExecutionContext(tmp_path, tmp_path, tmp_path, bridge=bridge)
    monkeypatch.setattr(cli, "_relay_commands", lambda session: 0)
    assert cli._run_relay_session(args, ctx, ApprovalMode.TIERED, [], True) == 0
    assert bridge.methods == ["chat.send"] and bridge.sent[0]["url"] == "https://chatgpt.com/"
    assert "Check my files" in bridge.sent[0]["text"]


def test_unconfirmed_submission_keeps_a_clipboard_copy(tmp_path, clipboard_spy, monkeypatch):
    bridge = FakeNeonBridge()
    session = _session(tmp_path, bridge)
    monkeypatch.setattr(bridge, "request", lambda *args, **kwargs: {"submitted": False})
    assert cli._deliver(session, "tool result", "test result") == "clipboard"
    assert clipboard_spy == ["tool result"] and session.autopilot.auto_turns == 0


def _screenshot() -> bytes:
    data = io.BytesIO()
    Image.new("RGB", (320, 200), "navy").save(data, "PNG")
    return data.getvalue()


def test_a_screenshot_pasted_in_the_web_ui_is_attached_to_the_message(tmp_path, clipboard_spy):
    bridge = FakeNeonBridge(features=("neon", "neon_images"))
    session = _session(tmp_path, bridge)
    session.chat_log.submit("why does the menu show ΓÇª?", images=[_screenshot()])
    session.chat_log.submit("", images=[_screenshot()])  # just the picture
    cli._deliver_web_messages(session)
    question, picture = bridge.sent
    assert "why does the menu show ΓÇª?" in question["text"] and len(question["images"]) == 1
    assert question["images"][0]["name"].endswith(".jpg") and base64.b64decode(question["images"][0]["data"])[:2] == b"\xff\xd8"
    assert picture["text"].endswith("Look at the attached image.") and len(picture["images"]) == 1
    assert [e["state"] for e in session.chat_log.snapshot()["entries"] if e["role"] == "user"] == ["browser", "browser"]
    assert clipboard_spy == []


def test_a_screenshot_that_cannot_go_with_the_message_is_left_for_the_user_to_paste(tmp_path, clipboard_spy):
    bridge = FakeNeonBridge(features=("neon",))  # an extension too old to attach images
    session = _session(tmp_path, bridge)
    session.chat_log.submit("what is this?", images=[_screenshot()])
    cli._deliver_web_messages(session)
    assert "what is this?" in clipboard_spy[-1]
    notices = [e["text"] for e in session.chat_log.snapshot()["entries"] if e["role"] == "notice"]
    assert notices[-1].startswith("The image did not go with the message.")
    # [i] copies the screenshot.
    assert [Path(p).suffix for p in session.runner.last_artifacts] == [".jpg"]


def test_image_batch_size_and_receipt_are_checked(tmp_path, monkeypatch):
    bridge = FakeNeonBridge(features=("neon", "neon_images"))
    ap = GeminiAutopilot(bridge)
    paths = (tmp_path / "first.jpg", tmp_path / "second.jpg")
    for path in paths:
        path.write_bytes(b"jpeg")
    monkeypatch.setattr("win_gemini_cli.autopilot.MAX_IMAGE_BATCH_BYTES", 7)
    with pytest.raises(BridgeError, match="limit"):
        ap.send("previews", images=paths)
    assert not bridge.sent
    monkeypatch.setattr(bridge, "request", lambda *args, **kwargs: {"submitted": True, "image_count": 0})
    with pytest.raises(BridgeError, match="confirm"):
        ap.send("preview", images=paths[:1])


def test_screenshot_attachment_retries_with_same_pixels_and_stays_with_its_chat(tmp_path, monkeypatch, clipboard_spy):
    bridge = FakeNeonBridge(features=("web_chat", "chatgpt_images"))
    session = _session(tmp_path, bridge)
    session.autopilot = ap = ChatAutopilot(bridge, target=chat_targets.BUILT_IN["chatgpt"])
    ap.link({"id": 77}, "https://chatgpt.com/c/1")
    session.runner.mode = ApprovalMode.AUTO_SAFE
    session.runner.session_trusted_tools.add("win_screenshot")  # local capture was previously trusted
    monkeypatch.setattr("win_gemini_cli.tools.desktop.ImageGrab.grab", lambda **_: Image.new("RGB", (37, 19), "red"))
    approvals = []
    monkeypatch.setattr(cli, "_prompt_confirmation", lambda call, *_: approvals.append(call.tool) or "yes")
    bridge.fail = "Image upload interrupted"
    call = json.dumps({"tool_calls": [{"tool": "win_screenshot", "args": {"attach": True}}]})
    cli._handle_inbound_text(call, session, source="browser")
    assert approvals == ["win_screenshot"] and clipboard_spy
    message, = bridge.sent
    preview, = message["images"]
    with Image.open(io.BytesIO(base64.b64decode(preview["data"]))) as decoded:
        assert decoded.size == (37, 19) and decoded.format == "JPEG"
    assert preview["name"] in message["text"] and preview["data"] not in message["text"]
    bridge.fail = None
    cli._web_action(session, "resend")
    assert bridge.sent[-1]["images"] == message["images"] and bridge.sent[-1]["tab_id"] == 77
    cli._apply_target(session, chat_targets.BUILT_IN["clipboard"], start_chat=False)
    assert not session.last_images and session.relay_state.last_outbound_text is None


def test_only_updated_chatgpt_adapter_receives_web_images(tmp_path):
    bridge = FakeNeonBridge(features=("web_chat", "neon_images"))
    ap = ChatAutopilot(bridge, target=chat_targets.BUILT_IN["chatgpt"])
    path = tmp_path / "preview.jpg"
    Image.new("RGB", (2, 2)).save(path)
    with pytest.raises(BridgeError, match="Reload"):
        ap.send("Check", new_chat=True, images=(path,))
    bridge.features += ("chatgpt_images",)
    ap.switch(chat_targets.BUILT_IN["claude"], enabled=True)
    with pytest.raises(BridgeError, match="clipboard"):
        ap.send("Check", new_chat=True, images=(path,))
    assert not bridge.sent


def test_testing_loop_continues_after_progress_and_stops_at_final_report(tmp_path, clipboard_spy):
    bridge = FakeNeonBridge()
    session = _session(tmp_path, bridge)
    session.runner.ctx.test_loop = True
    session.chat_log.submit("Test the app and verify its screen.", new_chat=True)
    cli._deliver_web_messages(session)
    assert session.testing_task and "playwright_test" in bridge.sent[-1]["text"]
    cli._handle_chat_reply(session, _reply("I will rerun the failing check."))
    assert "next tool calls" in bridge.sent[-1]["text"] and session.autopilot.auto_turns == 1
    cli._handle_chat_reply(session, _reply(code=CALL_JSON))
    assert "win-gemini-ok" in bridge.sent[-1]["text"]
    cli._handle_chat_reply(session, _reply(code='{"final_answer":"Blocked: the app has no screen."}'))
    assert not session.testing_task and len(bridge.sent) == 3
    from win_gemini_cli.remote_push import event_kind
    answers = [e for e in session.chat_log.snapshot()["entries"] if e["role"] == "assistant"]
    assert [event_kind(e) for e in answers] == [None, "finished"]


def test_stale_replies_and_cross_source_duplicates():
    ap = GeminiAutopilot(FakeNeonBridge())
    assert ap.is_stale(_reply(finished_at=(ap.started_at - 60) * 1000))
    assert not ap.is_stale(_reply())

    assert not ap.seen_from_other_source(CALL_JSON, "gemini")
    assert not ap.seen_from_other_source(CALL_JSON, "gemini")  # Neon retrying the same call still runs
    compact = json.dumps(json.loads(CALL_JSON))  # what Copy might give, whitespace aside
    assert ap.seen_from_other_source(compact, "clipboard")
    assert not ap.seen_from_other_source(None, "clipboard")


# ---------------------------------------------------------------------------- the CLI loop


def test_reply_from_gemini_runs_tools_and_types_the_result_back(tmp_path: Path, clipboard_spy: list[str]):
    bridge = FakeNeonBridge()
    session = _session(tmp_path, bridge)

    cli._handle_chat_reply(session, _reply("Let me look.", CALL_JSON))

    assert len(bridge.sent) == 1
    sent = bridge.sent[0]
    assert sent["text"].startswith("[WINDOWS TOOL RESULT | chatcode-relay/v1]")
    assert "win-gemini-ok" in sent["text"]
    assert sent["text"].count(COMPACT_REMINDER) == 1
    assert reinforce_gemini_relay(sent["text"]) == sent["text"]
    assert sent["tab_id"] == 41 and sent["chat_path"] == "/app/abc123"  # back to the chat it came from
    assert clipboard_spy == []  # nothing to paste by hand
    assert session.relay_state.last_outbound_text == sent["text"]  # [r] can still copy it
    assert session.autopilot.auto_turns == 1

    # The user also clicked Copy in Gemini out of habit: the same JSON must not run twice.
    session.relay_state.seen_inbound_hashes.clear()
    cli._handle_inbound_text(CALL_JSON, session, source="clipboard")
    assert len(bridge.sent) == 1 and session.runner.total_calls == 1

    # [p] is an explicit request, so it runs again.
    cli._handle_inbound_text(CALL_JSON, session, source="manual")
    assert session.runner.total_calls == 2


def test_a_bug_while_handling_a_message_is_reported_and_the_session_goes_on(tmp_path: Path, clipboard_spy: list[str],
                                                                          capsys, monkeypatch):
    monkeypatch.setenv("WIN_GEMINI_DATA_DIR", str(tmp_path / "data"))
    real_parse = cli.parse_relay_message

    def parse(text: str, *, from_chat: bool = False):
        if "BOOM" in text:
            raise AttributeError("'NoneType' object has no attribute 'group'")
        return real_parse(text, from_chat=from_chat)

    monkeypatch.setattr(cli, "parse_relay_message", parse)
    bridge = FakeNeonBridge()
    session = _session(tmp_path, bridge)

    cli._handle_inbound_text("copied { BOOM }", session, source="clipboard")  # raises nothing
    cli._handle_chat_reply(session, _reply("BOOM", CALL_JSON))
    assert "AttributeError" in capsys.readouterr().out
    notices = [e["text"] for e in session.chat_log.snapshot()["entries"] if e["role"] == "notice"]
    assert [n.split(" and skipped")[0] for n in notices] == ["chatcode hit a bug while handling the copied text",
                                                             "chatcode hit a bug while handling the chat's reply"]
    log = (tmp_path / "data" / "errors.log").read_text(encoding="utf-8")
    assert log.count("Traceback (most recent call last)") == 2 and "has no attribute 'group'" in log

    # The next message is handled as usual.
    cli._handle_inbound_text(CALL_JSON, session, source="clipboard")
    assert session.runner.total_calls == 1 and len(bridge.sent) == 1


@pytest.mark.parametrize("reply", [
    "I don't have direct access to run commands on your local Windows PC in this turn.",
    "I seem to be encountering an error. Can I try something else for you?",
    "I encountered an error doing what you asked. Could you try again?",
    "I can’t access your local files.",
])
def test_gemini_gets_one_local_relay_reminder_per_task(tmp_path, clipboard_spy, reply):
    bridge = FakeNeonBridge()
    session = _session(tmp_path, bridge)
    session.runner.ctx.session_tag = "mine-0000"
    session.autopilot.link(GEMINI_TAB, "/app/abc123")
    cli._handle_chat_reply(session, _reply(reply, turn_id="error-1"))
    assert session.runner.total_calls == 0
    assert len(bridge.sent) == 1 and session.gemini_reminder_sent
    reminder = bridge.sent[-1]
    assert reminder["tab_id"] == 41 and "new_chat" not in reminder
    assert "session: mine-0000" in reminder["text"] and "Do not repeat completed operations" in reminder["text"]
    if "error" in reply:  # what the user would type to get Gemini going again
        assert reminder["text"].startswith(USER_TASK_HEADER) and reminder["text"].endswith("\n\ncontinue")
        assert GEMINI_RELAY_REMINDER in reminder["text"]
    else:
        assert '"session": "mine-0000"' in reminder["text"]
        assert "local Windows PC" in reminder["text"] and "tool_calls" in reminder["text"]
    cli._handle_chat_reply(session, _reply(reply, turn_id="error-2"))
    assert len(bridge.sent) == 1  # no endless automatic reminders
    notice = [e for e in session.chat_log.snapshot()["entries"] if e["role"] == "notice"][-1]
    assert "again, after chatcode's automatic message. Nothing more was sent" in notice["text"]
    assert notice["actions"] == ["resend"] and notice["alert"]
    cli._handle_chat_reply(session, _reply(code=CALL_JSON, turn_id="recovered"))
    assert session.runner.total_calls == 1 and len(bridge.sent) == 2
    # Working again: a later error in the same task has its own reminder.
    cli._handle_chat_reply(session, _reply(reply, turn_id="error-3"))
    assert len(bridge.sent) == 3 and bridge.sent[-1]["text"] == reminder["text"]
    cli._deliver(session, cli._task_message(session, "Check another file"), "your task")
    assert not session.gemini_reminder_sent
    cli._handle_chat_reply(session, _reply(reply, turn_id="new-task-error"))
    assert len(bridge.sent) == 5 and session.gemini_reminder_sent


def test_calls_gemini_asks_for_again_after_its_error_get_their_results_again_once(tmp_path, clipboard_spy):
    bridge = FakeNeonBridge()
    session = _session(tmp_path, bridge)
    session.runner.mode = ApprovalMode.AUTO
    session.autopilot.link(GEMINI_TAB, "/app/abc123")
    notes = tmp_path / "notes.txt"
    notes.write_text("def b():\n", encoding="utf-8")
    edit = _edit_batch("def b():", "def a():\n\n\ndef b():")
    cli._handle_chat_reply(session, _reply("", edit))
    results = bridge.sent[-1]["text"]
    cli._handle_chat_reply(session, _reply("I encountered an error doing what you asked. Could you try again?",
                                           turn_id="error"))
    assert bridge.sent[-1]["text"].endswith("\n\ncontinue")
    # It lost the results to its error and asks for the same edit: the edit does not run twice.
    cli._handle_chat_reply(session, _reply("", edit, turn_id="again"))
    assert session.runner.total_calls == 1 and notes.read_text(encoding="utf-8") == "def a():\n\n\ndef b():\n"
    assert len(bridge.sent) == 3 and session.held_reply is None
    assert COMPACT_REMINDER in results
    assert bridge.sent[-1]["text"] == results.replace(COMPACT_REMINDER, "\n" + GEMINI_RELAY_REMINDER, 1)
    notes_shown = [e["text"] for e in session.chat_log.snapshot()["entries"] if e["role"] == "notice"]
    assert "Gemini gets their results again instead" in notes_shown[-1]
    # Once: the same batch yet again waits for the user, as any repeat.
    cli._handle_chat_reply(session, _reply("", edit, turn_id="again-2"))
    assert len(bridge.sent) == 3 and session.held_reply.reason == "repeat"
    assert session.runner.total_calls == 1


@pytest.mark.parametrize("reply", [
    "I ran the importer and it encountered an error on row 3.",
    "Done. Try again with the new file if something else breaks.",
    "The import encountered an error at first: the header row was missing. I added it, reran the script and all 24 "
    "grades now match. Try again with the next file whenever you like.",
])
def test_an_answer_that_only_mentions_an_error_is_not_a_gemini_error(tmp_path, clipboard_spy, reply):
    bridge = FakeNeonBridge()
    session = _session(tmp_path, bridge)
    session.autopilot.link(GEMINI_TAB, "/app/abc123")
    cli._handle_chat_reply(session, _reply(reply))
    assert not bridge.sent and not session.gemini_reminder_sent


def test_gemini_does_not_send_reminder_for_an_unsolicited_reply(tmp_path, clipboard_spy):
    bridge = FakeNeonBridge()
    session = _session(tmp_path, bridge)
    session.autopilot.link(GEMINI_TAB, "/app/abc123")
    cli._handle_chat_reply(session, _reply("I can't access your local files.", answered_send=False))
    assert not bridge.sent


def test_final_answer_is_shown_and_nothing_is_sent(tmp_path: Path, clipboard_spy: list[str], capsys):
    bridge = FakeNeonBridge()
    session = _session(tmp_path, bridge)
    cli._handle_chat_reply(session, _reply("The repo has 3 files [/bold] and a README."))
    out = capsys.readouterr().out
    assert "The repo has 3 files [/bold] and a README." in out and "Reply complete" in out
    assert bridge.sent == [] and clipboard_spy == []
    from win_gemini_cli.remote_push import event_kind
    answer = [e for e in session.chat_log.snapshot()["entries"] if e["role"] == "assistant"][-1]
    assert answer["final"] is True and event_kind(answer) == "finished"


def test_plain_answer_after_tool_results_triggers_completion_alert(tmp_path, clipboard_spy):
    from win_gemini_cli.remote_push import event_kind
    bridge = FakeNeonBridge()
    session = _session(tmp_path, bridge)
    cli._handle_chat_reply(session, _reply(code=CALL_JSON))
    assert session.runner.total_calls == 1
    assert not any(event_kind(e) == "finished" for e in session.chat_log.snapshot()["entries"])
    cli._handle_chat_reply(session, _reply("Done. The task is complete.", turn_id="t2"))
    finished = [e for e in session.chat_log.snapshot()["entries"] if event_kind(e) == "finished"]
    assert len(finished) == 1 and finished[0]["text"] == "Done. The task is complete."
    assert len(bridge.sent) == 1


def test_an_answer_the_page_gave_as_markdown_is_shown_formatted(tmp_path: Path, clipboard_spy: list[str], capsys):
    session = _session(tmp_path, FakeNeonBridge())
    markdown = "## Files\n\n| File | Records |\n| --- | ---: |\n| `a.csv` | 12 |\n\nNot <b>bold</b>"
    # The page's own text puts every table cell on a line of its own.
    cli._handle_chat_reply(session, _reply("Files\nFile\nRecords\na.csv\n12\nNot bold", markdown=markdown))
    cli._handle_chat_reply(session, _reply("An older extension's *answer*", turn_id="t2"))  # no Markdown with it
    cli._handle_chat_reply(session, _reply(code='{"final_answer": "**Done**: 2 files.\\nNo errors."}', turn_id="t3"))
    first, older, final = [e for e in session.chat_log.snapshot()["entries"] if e["role"] == "assistant"]
    assert first["text"] == markdown
    assert first["final"] is True and older["final"] is True
    html = first["html"]
    assert "<h2>Files</h2>" in html and '<th class="align-right">Records</th>' in html and "style=" not in html
    assert "<td><code>a.csv</code></td>" in html and "Not &lt;b&gt;bold&lt;/b&gt;" in html  # the page's HTML is text
    assert older["text"] == "An older extension's *answer*" and "html" not in older
    assert final["final"] is True and final["html"] == "<p><strong>Done</strong>: 2 files.<br />\nNo errors.</p>\n"
    out = capsys.readouterr().out
    assert "a.csv" in out and "---:" not in out and "## Files" not in out  # the terminal draws the table and heading


@pytest.mark.parametrize("feature,approve", [(True, True), (False, True), (True, False)])
def test_image_view_approval_delivery_and_clipboard(tmp_path, clipboard_spy, monkeypatch, feature, approve):
    bridge = FakeNeonBridge(features=("neon", "neon_images") if feature else ("neon",))
    session = _session(tmp_path, bridge)
    Image.new("RGB", (9, 7), "blue").save(tmp_path / "lesson.png")
    approvals = []

    def confirm(call, *_):
        approvals.append(call.tool)
        return "yes" if approve else "no"

    monkeypatch.setattr(cli, "_prompt_confirmation", confirm)
    call = json.dumps({"tool_calls": [{"tool": "image_view", "args": {"path": "lesson.png"}}]})
    cli._handle_chat_reply(session, _reply(code=call))
    assert approvals == ["image_view"]
    if not approve:
        assert not session.runner.last_artifacts
        assert "DENIED" in bridge.sent[0]["text"] and "images" not in bridge.sent[0]
    elif feature:
        sent, = bridge.sent
        img, = sent["images"]
        with Image.open(io.BytesIO(base64.b64decode(img["data"]))) as decoded:
            assert decoded.size == (9, 7) and decoded.format == "JPEG"
        assert img["name"] in sent["text"] and img["data"] not in sent["text"]
        assert img["data"] not in session.runner.log_path.read_text(encoding="utf-8")
        cli._handle_chat_reply(session, _reply(code=CALL_JSON))
        assert "images" not in bridge.sent[-1]
    else:
        assert not bridge.sent and "lesson.png" in clipboard_spy[-1]
        copied = []
        monkeypatch.setattr(clipboard, "set_image_file", copied.append)
        cli._handle_command_action("i", session)
        assert str(copied[0]) == session.runner.last_artifacts[0]
        cli._handle_command_action("r", session)
        assert clipboard_spy[-1] == clipboard_spy[0]


@pytest.mark.parametrize("target,features,attached", [
    ("gemini", ("neon", "neon_images", "text_attachments"), True),
    ("chatgpt", ("web_chat", "chatgpt_images", "text_attachments"), True),
    ("gemini", ("neon", "neon_images"), False),
    ("claude", ("web_chat", "chatgpt_images", "text_attachments"), False),
    ("clipboard", (), False),
])
def test_full_output_travels_with_the_first_result_when_supported(tmp_path, clipboard_spy, target, features, attached):
    bridge = FakeNeonBridge(features=features)
    session = _session(tmp_path, bridge)
    session.autopilot = ChatAutopilot(bridge, target=chat_targets.BUILT_IN[target])
    if session.autopilot.provider == "web":
        session.autopilot.link({"id": 77}, chat_targets.BUILT_IN[target].url)
    content = "é" * 10000 + "omitted middle" + "z" * 10000
    (tmp_path / "hello.txt").write_text(content, encoding="utf-8")
    cli._handle_inbound_text(CALL_JSON, session, source="browser")
    assert session.runner.total_calls == 1
    if target == "clipboard":
        text, = clipboard_spy
        assert not bridge.sent
        files = []
    else:
        message, = bridge.sent
        assert not clipboard_spy
        text, files = message["text"], message.get("images", [])
    assert "omitted middle" not in text and "file_attach" not in text
    assert "fs_read" in text and "fs_search" in text
    path = Path(text.split("Full output saved to `")[1].split("`")[0])
    assert path.read_text(encoding="utf-8").endswith(content)
    if attached:
        attachment, = files
        assert attachment["name"] == path.name and attachment["mime"] == "text/plain"
        assert base64.b64decode(attachment["data"]) == path.read_bytes()
        assert session.last_images == (path,)
    else:
        assert not files and not session.last_images


@pytest.mark.parametrize("stage,retried", [("attachments", True), (None, False)])
def test_a_txt_the_chat_page_would_not_take_is_left_out_on_one_retry(tmp_path, clipboard_spy, stage, retried):
    bridge = FakeNeonBridge(features=("neon", "neon_images", "text_attachments"))
    session = _session(tmp_path, bridge)
    (tmp_path / "hello.txt").write_text("x" * 30000, encoding="utf-8")
    send = bridge.request

    def refuse_first(method: str, params: dict | None = None, timeout: float = 15.0) -> Any:
        if not bridge.sent:
            bridge.sent.append(dict(params or {}))
            raise BridgeError("Gemini did not confirm the attachments: it shows 1 of 1, still uploading",
                              {"stage": stage} if stage else None)
        return send(method, params, timeout)

    bridge.request = refuse_first
    cli._handle_inbound_text(CALL_JSON, session, source="browser")
    first = bridge.sent[0]
    assert "Read the accompanying .txt." in first["text"] and first["images"][0]["mime"] == "text/plain"
    log = Path(first["text"].split("Full output saved to `")[1].split("`")[0])
    if retried:
        _, second = bridge.sent
        assert not second.get("images") and session.last_images == ()
        assert "accompanying .txt" not in second["text"]
        assert f"Full output saved to `{log.as_posix()}`" in second["text"] and "fs_read" in second["text"]
        assert not clipboard_spy
    else:
        # Not about the attachment (the box may still hold the message): the usual clipboard fallback, file and all.
        assert len(bridge.sent) == 1 and session.last_images == (log,)
        assert "accompanying .txt" in clipboard_spy[-1]
        notes = [e["text"] for e in session.chat_log.snapshot()["entries"] if e["role"] == "notice"]
        assert any(str(log) in note for note in notes), notes


def test_pictures_the_chat_page_would_not_take_are_left_out_and_the_chat_is_told(tmp_path, clipboard_spy):
    """Live, Dec 2026: ChatGPT's new message box took no pasted screenshot, and the tool result waited in it unsent."""
    bridge = FakeNeonBridge(features=("neon", "web_chat", "chat_targets", "chatgpt_images", "chat_retrieve"))
    session = _web_session(tmp_path, bridge)
    session.chat_log.change_target({"target": "chatgpt"})
    cli._deliver_web_messages(session)
    ap = session.autopilot
    pictures = (tmp_path / "preview-1.jpg", tmp_path / "preview-2.jpg")
    for path in pictures:
        path.write_bytes(b"\xff\xd8 not really a jpeg")
    send = bridge.request

    def refuse_attachments(method: str, params: dict | None = None, timeout: float = 15.0) -> Any:
        if (params or {}).get("images"):
            bridge.sent.append(dict(params or {}))
            raise BridgeError("ChatGPT did not take all the attachments: it shows 0 of 2 (tried: paste, then file input, "
                              "then drop). chatcode took its message back out of the message box.", {"stage": "attachments"})
        return send(method, params, timeout)

    bridge.request = refuse_attachments
    via = cli._deliver(session, "[WINDOWS TOOL RESULT | chatcode-relay/v1]\n\nTwo previews.", "[WINDOWS TOOL RESULT]",
                       automatic=True, images=pictures)
    assert via == "browser" and not clipboard_spy
    *_, refused, sent = bridge.sent
    assert len(refused["images"]) == 2 and not sent.get("images") and session.last_images == ()
    assert sent["text"].startswith("[WINDOWS TOOL RESULT | chatcode-relay/v1]\n\nTwo previews.")
    assert "did not take the 2 attachments for this message (preview-1.jpg, preview-2.jpg)" in sent["text"]
    assert "You have not seen them." in sent["text"]
    assert ap.pending_delivery and ap.recover_text == sent["text"]  # its answer is awaited as usual
    notice = session.chat_log.snapshot()["entries"][-1]
    assert notice["role"] == "notice" and "sent it without them" in notice["text"]
    log = session.runner.log_path.read_text(encoding="utf-8")
    assert '"event": "attachments_dropped"' in log and "preview-1.jpg" in log


def test_an_unconfirmed_delivery_with_pictures_is_still_looked_for(tmp_path, clipboard_spy):
    """The answer to a message with pictures is recovered too: before, only text-only messages were."""
    bridge = FakeNeonBridge(features=("neon", "web_chat", "chat_targets", "chatgpt_images", "chat_retrieve"))
    session = _web_session(tmp_path, bridge)
    session.chat_log.change_target({"target": "chatgpt"})
    cli._deliver_web_messages(session)
    ap = session.autopilot
    ap.note_reply({})
    picture = tmp_path / "preview-1.jpg"
    picture.write_bytes(b"\xff\xd8 not really a jpeg")
    bridge.fail = "ChatGPT did not show the message as sent. Check the chat before sending it again."
    bridge.fail_data = {"stage": "acceptance"}
    assert cli._deliver(session, "[WINDOWS TOOL RESULT | chatcode-relay/v1]\n\nOne preview.", "[WINDOWS TOOL RESULT]",
                        automatic=True, images=(picture,)) == "clipboard"
    assert ap.recover_text and ap.recover_after is not None and ap.can_retrieve
    notice = session.chat_log.snapshot()["entries"][-1]
    assert "retrieve" in notice["actions"] and "no need to copy the answer" in notice["text"]
    assert '"event": "delivery_failed"' in session.runner.log_path.read_text(encoding="utf-8")
    bridge.fail = None
    ap.recover_after = 0
    cli._try_auto_recovery(session)
    assert bridge.methods[-1] == "chat.retrieve" and not ap.can_retrieve
    assert session.chat_log.snapshot()["entries"][-1]["text"] == "Recovered answer."


def test_looking_for_a_missing_answer_goes_on_for_twenty_minutes_and_says_each_reason_once(tmp_path, clipboard_spy, capsys):
    bridge = FakeNeonBridge(features=("neon", "web_chat", "chat_targets", "chat_progress", "chat_retrieve"))
    session = _web_session(tmp_path, bridge)
    session.chat_log.change_target({"target": "chatgpt"})
    cli._deliver_web_messages(session)
    ap = session.autopilot
    ap.sent_at -= 20
    bridge.fail = "The chat is still answering. Try again when it has finished."
    for _ in range(MAX_RECOVERY_ATTEMPTS + 5):
        ap.recover_after = 0
        cli._try_auto_recovery(session)
    assert bridge.methods.count("chat.retrieve") == MAX_RECOVERY_ATTEMPTS == 40
    out = _flat(capsys.readouterr().out)
    assert out.count("still answering") == 2  # each look's reason once, and in the last look's notice
    # The last look: the relay waits for the user from here on, and says so once, on the phone too.
    notices = [e for e in session.chat_log.snapshot()["entries"] if e["role"] == "notice" and "stopped looking" in e["text"]]
    assert len(notices) == 1 and notices[0]["alert"]
    assert notices[0]["text"].startswith("chatcode looked for ChatGPT's answer for 20 minutes without sending the "
                                         "message again, and stopped looking: The chat is still answering.")
    assert notices[0]["actions"] == ["retrieve", "show_chat", "resend"]
    assert '"event": "recovery_gave_up"' in session.runner.log_path.read_text(encoding="utf-8")


def test_a_message_found_unsent_in_the_chats_box_is_sent_again_once(tmp_path, clipboard_spy):
    """An older extension left a result whose pictures ChatGPT would not take in its box, unsent. Looking
    for its answer finds the message there instead: it goes again, pictures and all, rather than waiting 20 minutes
    for an answer that cannot come."""
    bridge = FakeNeonBridge(features=("neon", "web_chat", "chat_targets", "chatgpt_images", "chat_retrieve"))
    session = _web_session(tmp_path, bridge)
    session.chat_log.change_target({"target": "chatgpt"})
    cli._deliver_web_messages(session)
    ap = session.autopilot
    ap.note_reply({})
    picture = tmp_path / "preview-1.jpg"
    picture.write_bytes(b"\xff\xd8 not really a jpeg")
    bridge.fail = "ChatGPT did not confirm all attachments. Check the draft before sending again."
    result = "[WINDOWS TOOL RESULT | chatcode-relay/v1]\n\nOne preview."
    assert cli._deliver(session, result, "[WINDOWS TOOL RESULT]", automatic=True, images=(picture,)) == "clipboard"
    assert ap.recover_after is not None
    bridge.fail = None
    bridge.fail_retrieve = ("The last relay message was never sent: it is still in the chat's message box.",
                            {"stage": "in-box"})
    ap.recover_after = 0
    cli._try_auto_recovery(session)
    assert bridge.methods[-3:] == ["chat.send", "chat.retrieve", "chat.send"]
    assert bridge.sent[-1]["text"] == bridge.sent[-3]["text"] == result and len(bridge.sent[-1]["images"]) == 1
    notices = [e for e in session.chat_log.snapshot()["entries"] if e["role"] == "notice"]
    assert notices[-1]["text"] == "The last message was never sent: it was still in ChatGPT's message box. Sending it again."
    assert '"event": "unsent_message_resent"' in session.runner.log_path.read_text(encoding="utf-8")
    # Sent, it is looked for like any new message.
    assert ap.recover_after is not None and ap.can_retrieve

    # Still in the box after that: the user is told, and it does not go a third time. Nor from the web UI's button.
    ap.recover_after = 0
    ap.sent_at -= 60
    cli._try_auto_recovery(session)
    cli._web_action(session, "retrieve")
    assert bridge.methods[-2:] == ["chat.retrieve", "chat.retrieve"] and bridge.methods.count("chat.send") == 3
    last = session.chat_log.snapshot()["entries"][-1]
    assert last["alert"] and last["text"].startswith("The last message is still unsent in ChatGPT's message box")
    assert ap.recover_after is None


def test_batch_preserves_requested_attachments_when_overflow_log_would_exceed_budget(tmp_path, clipboard_spy, monkeypatch):
    bridge = FakeNeonBridge(features=("neon", "neon_images", "text_attachments"))
    session = _session(tmp_path, bridge)
    (tmp_path / "hello.txt").write_text("x" * 13000)
    (tmp_path / "notes.txt").write_text("y" * 8000)
    monkeypatch.setattr("win_gemini_cli.autopilot.MAX_IMAGE_BATCH_BYTES", 18000)
    monkeypatch.setattr(cli, "_prompt_confirmation", lambda *_: "yes")
    request = json.loads(CALL_JSON)
    request["tool_calls"].append({"tool": "file_attach", "args": {"path": "notes.txt"}})
    cli._handle_chat_reply(session, _reply(code=json.dumps(request)))
    message, = bridge.sent
    assert [file["name"] for file in message["images"]] == ["notes.txt"]
    assert "fs_read" in message["text"] and "fs_search" in message["text"] and not clipboard_spy
    log, = session.runner.ctx.session_dir.glob("*.txt")
    assert log.name.startswith("tool_results_") and "x" * 13000 in log.read_text(encoding="utf-8")


def test_replies_are_ignored_when_stale_or_with_the_autopilot_off(tmp_path: Path, clipboard_spy: list[str]):
    bridge = FakeNeonBridge()
    session = _session(tmp_path, bridge)
    cli._handle_chat_reply(session, _reply("x", CALL_JSON, finished_at=1000))
    session.autopilot.enabled = False
    cli._handle_chat_reply(session, _reply("x", CALL_JSON))
    assert session.runner.total_calls == 0 and bridge.sent == []


def test_send_failure_falls_back_to_the_clipboard(tmp_path: Path, clipboard_spy: list[str], capsys):
    bridge = FakeNeonBridge(fail="The Gemini tab chatcode was using now shows a different chat.")
    session = _session(tmp_path, bridge)
    cli._handle_chat_reply(session, _reply("", CALL_JSON))
    assert len(bridge.sent) == 1
    assert len(clipboard_spy) == 1 and "win-gemini-ok" in clipboard_spy[0]
    out = capsys.readouterr().out
    assert "different chat" in out and "Ctrl+V" in out


def test_malformed_json_gets_a_few_automatic_corrections_then_the_clipboard(tmp_path: Path, clipboard_spy: list[str]):
    bridge = FakeNeonBridge()
    session = _session(tmp_path, bridge)
    broken = '{"protocol": "chatcode-relay/v1", "tool_calls": [{"id": "c1", "tool": "fs_read", "args": {"path": }}]}'
    for attempt in range(cli.MAX_AUTO_PARSE_RETRIES + 1):
        cli._handle_chat_reply(session, _reply(f"try {attempt}", broken, turn_id=f"t{attempt}"))
    assert len(bridge.sent) == cli.MAX_AUTO_PARSE_RETRIES
    assert all(s["text"].startswith("[RELAY PARSE ERROR") for s in bridge.sent)
    assert len(clipboard_spy) == 1 and clipboard_spy[0].startswith("[RELAY PARSE ERROR")

    cli._handle_chat_reply(session, _reply("fixed", CALL_JSON))  # a good reply resets the count
    assert session.parse_errors_in_row == 0


def test_default_autopilot_continues_past_thirty_turns(tmp_path, clipboard_spy):
    bridge = FakeNeonBridge()
    session = _session(tmp_path, bridge)
    session.autopilot.auto_turns = 30
    cli._handle_chat_reply(session, _reply("", CALL_JSON))
    assert len(bridge.sent) == 1
    assert session.autopilot.enabled and session.held_outbound is None


def test_autopilot_pauses_after_max_turns_and_g_resumes(tmp_path: Path, clipboard_spy: list[str]):
    bridge = FakeNeonBridge()
    session = _session(tmp_path, bridge, max_auto_turns=2)
    for n in range(3):
        cli._handle_chat_reply(session, _reply("", CALL_JSON.replace("hello.txt", f"hello.txt?{n}")))
    assert len(bridge.sent) == 2
    assert not session.autopilot.enabled
    assert len(clipboard_spy) == 1 and session.held_outbound is not None

    assert cli._handle_command_action("g", session)
    assert session.autopilot.enabled and session.autopilot.auto_turns == 0
    assert len(bridge.sent) == 3 and session.held_outbound is None
    assert bridge.sent[-1]["text"].count(GEMINI_RELAY_REMINDER) == 1


def test_the_web_ui_can_turn_a_paused_autopilot_back_on(tmp_path: Path, clipboard_spy: list[str]):
    bridge = FakeNeonBridge()
    session = _session(tmp_path, bridge, max_auto_turns=1)
    for n in range(2):
        cli._handle_chat_reply(session, _reply("", CALL_JSON.replace("hello.txt", f"hello.txt?{n}")))
    snapshot = session.chat_log.snapshot()
    notice = snapshot["entries"][-1]
    assert notice["role"] == "notice" and notice["actions"] == ["resume"]
    assert notice["text"].endswith("Turn it back on to send the waiting message and carry on.")
    assert snapshot["status"]["paused"] is True
    assert snapshot["status"]["label"] == "The browser autopilot is paused, so messages are copied to the clipboard."

    session.chat_log.request_action("resume")
    cli._deliver_web_messages(session)
    assert session.autopilot.enabled and len(bridge.sent) == 2 and session.held_outbound is None
    assert session.chat_log.snapshot()["entries"][-1]["text"] == "Browser autopilot on: messages are typed into Gemini again."
    assert session.chat_log.snapshot()["status"]["paused"] is False


def test_tool_reminder_keeps_current_chat_and_goal(tmp_path, clipboard_spy):
    bridge = FakeNeonBridge()
    session = _session(tmp_path, bridge)
    session.runner.ctx.session_tag = "abc123"
    session.chat_log.submit("edit hello.txt")
    cli._deliver_web_messages(session)
    goal = session.active_goal
    assert goal
    for action in ("remind_tools", "resend"):
        session.chat_log.request_action(action)
        cli._deliver_web_messages(session)
        sent = bridge.sent[-1]
        assert not sent.get("new_chat")
        assert sent["text"].startswith(cli.RECONNECT_HEADER)
        assert all(word in sent["text"] for word in ("fs_edit", "fs_write", "abc123", "Continue"))
        assert session.active_goal == goal
    assert len(bridge.sent) == 3


def test_the_web_ui_recovery_menu_does_what_the_terminal_keys_do(tmp_path: Path, clipboard_spy: list[str], monkeypatch):
    bridge = FakeNeonBridge()
    session = _session(tmp_path, bridge)
    log = session.chat_log
    offered = lambda: [action for action, *_ in log.snapshot()["status"]["actions"]]
    last_notice = lambda: log.snapshot()["entries"][-1]["text"]

    assert offered() == ["new_chat", "clipboard", "pause"]
    for wrong in ("format", None, ["resend"]):
        with pytest.raises(ValueError, match="cannot do that"):
            log.request_action(wrong)
    log.request_action("resend")
    cli._deliver_web_messages(session)
    assert last_notice() == "Nothing has been sent to the chat yet." and bridge.sent == []

    log.submit("list the scripts")
    cli._deliver_web_messages(session)
    assert offered() == ["new_chat", "remind_tools", "resend", "copy", "clipboard", "pause"]
    log.request_action("resend")
    cli._deliver_web_messages(session)
    assert len(bridge.sent) == 2 and bridge.sent[1]["text"] == bridge.sent[0]["text"]
    assert not bridge.sent[1].get("new_chat") and last_notice() == "Sent the last message to Gemini again."

    log.request_action("copy")
    cli._deliver_web_messages(session)
    assert clipboard_spy == [bridge.sent[0]["text"]]
    assert last_notice().startswith("Copied the last message (")

    # A startup prompt sent again starts a new chat again.
    log.submit("", new_chat=True)
    cli._deliver_web_messages(session)
    log.request_action("resend")
    cli._deliver_web_messages(session)
    assert bridge.sent[-1]["new_chat"] is True and bridge.sent[-1]["text"].startswith("# CHATCODE RELAY BOOTSTRAP")

    # Typing it in fails: the notice says why, once, and offers to try again.
    bridge.fail = "the Gemini tab is gone"
    entries = len(log.snapshot()["entries"])
    log.request_action("resend")
    cli._deliver_web_messages(session)
    added = log.snapshot()["entries"][entries:]
    assert [entry["text"].split(":")[0] for entry in added] == ["Could not type into Gemini"]
    assert added[0]["actions"] == ["resend", "show_chat"]
    bridge.fail = None

    log.request_action("pause")
    cli._deliver_web_messages(session)
    assert not session.autopilot.enabled and log.snapshot()["status"]["paused"] is True
    assert offered() == ["new_chat", "remind_tools", "resend", "copy", "clipboard", "resume"]
    sent = len(bridge.sent)
    log.request_action("resend")
    cli._deliver_web_messages(session)
    assert len(bridge.sent) == sent and last_notice() == "Copied the last message to the clipboard: paste it into the chat."
    log.request_action("resume")
    cli._deliver_web_messages(session)
    assert session.autopilot.enabled

    # [p] from the web UI: the tool calls the user copied from the chat run here.
    monkeypatch.setattr(clipboard, "get_text", lambda: "Sure, here you go.")
    log.request_action("clipboard")
    cli._deliver_web_messages(session)
    assert last_notice() == "The clipboard has no tool calls. Copy the chat's answer, then try again."
    monkeypatch.setattr(clipboard, "get_text", lambda: "```json\n" + CALL_JSON + "\n```")
    log.request_action("clipboard")
    cli._deliver_web_messages(session)
    assert bridge.sent[-1]["text"].startswith("[WINDOWS TOOL RESULT") and "win-gemini-ok" in bridge.sent[-1]["text"]


def test_a_session_without_the_browser_offers_only_the_clipboard_actions(tmp_path: Path, clipboard_spy: list[str]):
    session = _session(tmp_path, None)
    session.relay_state.remember_outbound("hello")
    assert [action for action, *_ in session.chat_log.snapshot()["status"]["actions"]] == [
        "new_chat", "remind_tools", "resend", "copy", "clipboard"]
    assert session.chat_log.snapshot()["status"]["paused"] is False
    session.chat_log.request_action("resend")
    cli._deliver_web_messages(session)
    assert clipboard_spy == ["hello"]
    assert session.chat_log.snapshot()["entries"][-1]["text"] == "Copied the last message to the clipboard: paste it into the chat."


def test_user_commands_go_through_gemini(tmp_path: Path, clipboard_spy: list[str], monkeypatch):
    bridge = FakeNeonBridge()
    session = _session(tmp_path, bridge)

    monkeypatch.setattr("builtins.input", lambda _prompt="": "list the scripts")
    assert cli._handle_command_action("t", session)
    assert bridge.sent[-1]["text"].startswith("[USER TASK | chatcode-relay/v1]")
    assert bridge.sent[-1].get("submit") is True

    monkeypatch.setattr("builtins.input", lambda _prompt="": "")
    assert cli._handle_command_action("b", session)
    assert bridge.sent[-1].get("new_chat") is True
    assert bridge.sent[-1]["text"].startswith("# CHATCODE RELAY BOOTSTRAP")

    bridge.last_picked = {"tab": {"id": 3, "title": "Quiz", "url": "https://example.com/"}, "element": {"tag": "button"}}
    assert cli._handle_command_action("e", session)
    assert bridge.sent[-1]["submit"] is False
    assert bridge.sent[-1]["text"].startswith("[BROWSER ELEMENT | chatcode-relay/v1]")
    assert clipboard_spy == []

    assert cli._handle_command_action("g", session)
    assert not session.autopilot.enabled
    assert cli._handle_command_action("e", session)
    assert len(clipboard_spy) == 1  # autopilot off: back to copy and paste


def test_web_ui_chat_records_the_conversation_and_delivers_messages(tmp_path: Path, clipboard_spy: list[str]):
    bridge = FakeNeonBridge()
    session = _session(tmp_path, bridge)
    status = session.chat_log.snapshot()["status"]
    # Typed into the chat: the strip pairing this terminal with it says which chat, so there is nothing to add.
    assert (status["delivery"], status["label"], status["mode"]) == ("browser", "", "tiered")
    assert [mode for mode, _name, _note in status["modes"]] == ["tiered", "ask-all", "auto-safe", "auto-guarded", "auto"]

    task = session.chat_log.submit("read hello.txt")
    cli._deliver_web_messages(session)
    assert bridge.sent[-1]["text"].startswith("[USER TASK | chatcode-relay/v1]")
    assert bridge.sent[-1]["text"].endswith("read hello.txt")
    assert bridge.sent[-1]["text"].count(GEMINI_RELAY_REMINDER) == 1
    cli._handle_chat_reply(session, _reply("Let me look.", CALL_JSON))
    cli._handle_chat_reply(session, _reply("It says win-gemini-ok."))
    session.chat_log.submit("", new_chat=True)
    cli._deliver_web_messages(session)
    assert bridge.sent[-1].get("new_chat") is True
    cli._deliver_web_messages(session)
    assert len(bridge.sent) == 3  # task, tool result, new chat: each queued message goes once

    entries = session.chat_log.snapshot()["entries"]
    user, tool, answer, new_chat = entries
    assert (user["id"], user["state"]) == (task, "browser")
    assert tool["role"] == "tool" and tool["state"] == "done" and tool["delivery"] == "browser"
    assert tool["text"] == "Read it" and tool["calls"][0]["tool"] == "fs_read" and tool["calls"][0]["status"] == "ok"
    assert answer["role"] == "assistant" and answer["text"] == "It says win-gemini-ok."
    assert new_chat["new_chat"] and new_chat["state"] == "browser"

    session.autopilot.enabled = False
    assert session.chat_log.snapshot()["status"]["delivery"] == "clipboard"
    session.chat_log.submit("now by clipboard")
    cli._deliver_web_messages(session)
    assert clipboard_spy[-1].endswith("now by clipboard")
    assert clipboard_spy[-1].count(GEMINI_RELAY_REMINDER) == 1
    assert session.chat_log.snapshot()["entries"][-1]["state"] == "clipboard"


WRITE_CALL = json.dumps({"tool_calls": [{"tool": "fs_write", "args": {"path": "x.txt", "content": "fresh text"}}]})


class FakeKeyboard:
    """msvcrt for a terminal where ``keys`` are typed once the approval prompt is showing."""

    def __init__(self, keys: str = "") -> None:
        self.keys = list(keys)
        self.checks = 0

    def kbhit(self) -> bool:
        self.checks += 1  # the first check is the flush before the prompt: nothing typed yet
        return self.checks > 1 and bool(self.keys)

    def getwch(self) -> str:
        return self.keys.pop(0)


def _answer_from_web(session: cli.RelaySession, decision: str, seen: list[dict]) -> Thread:
    """Answer the first approval card from another thread, as the web UI's request handler does."""

    def run() -> None:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            entries = session.chat_log.snapshot()["entries"]
            cards = [e for e in entries if e["role"] == "approval"]
            if cards:
                seen.extend(entries)
                session.chat_log.answer(cards[0]["id"], decision)
                return
            time.sleep(0.01)

    thread = Thread(target=run, daemon=True)
    thread.start()
    return thread


def test_approval_cards_without_a_pollable_terminal_are_answered_there(tmp_path, clipboard_spy, monkeypatch):
    session = _session(tmp_path, FakeNeonBridge())
    monkeypatch.setattr(cli, "_prompt_confirmation", lambda *_: "no")
    cli._handle_chat_reply(session, _reply(code=WRITE_CALL))
    tool, approval = session.chat_log.snapshot()["entries"]
    assert approval["role"] == "approval" and approval["tool"] == "fs_write" and approval["risk"] == "write"
    assert not approval["web"] and (approval["state"], approval["by"]) == ("no", "terminal")
    assert '"x.txt"' in approval["args"] and approval["preview"] == "fresh text"
    assert approval["options"] == ["yes", "no", "always"]
    assert tool["state"] == "done" and tool["calls"][0]["status"] == "denied"
    with pytest.raises(ValueError, match="already been answered"):
        session.chat_log.answer(approval["id"], "yes")


def test_the_web_ui_can_approve_while_the_terminal_waits(tmp_path, clipboard_spy, monkeypatch, capsys):
    session = _session(tmp_path, FakeNeonBridge())
    monkeypatch.setattr(cli, "msvcrt", FakeKeyboard())
    monkeypatch.setattr(cli, "_web_approvals", lambda _session: True)
    seen: list[dict] = []
    thread = _answer_from_web(session, "yes", seen)
    cli._handle_chat_reply(session, _reply(code=WRITE_CALL))
    thread.join()
    assert (tmp_path / "x.txt").read_text(encoding="utf-8") == "fresh text"
    waiting_tool = next(e for e in seen if e["role"] == "tool")
    assert waiting_tool["calls"][0]["status"] == "pending"  # the card appears before the call runs
    tool, approval = session.chat_log.snapshot()["entries"]
    assert approval["web"] and (approval["state"], approval["by"]) == ("yes", "web")
    assert tool["calls"][0]["status"] == "ok"
    assert "Answered in the web UI: approved." in capsys.readouterr().out


def test_a_terminal_answer_closes_the_web_card(tmp_path, clipboard_spy, monkeypatch):
    session = _session(tmp_path, FakeNeonBridge())
    monkeypatch.setattr(cli, "msvcrt", FakeKeyboard("yx\x08\r"))  # "yx", Backspace, Enter
    monkeypatch.setattr(cli, "_web_approvals", lambda _session: True)
    cli._handle_chat_reply(session, _reply(code=WRITE_CALL))
    approval = session.chat_log.snapshot()["entries"][1]
    assert (approval["state"], approval["by"]) == ("yes", "terminal")
    assert (tmp_path / "x.txt").exists()
    with pytest.raises(ValueError, match="already been answered"):
        session.chat_log.answer(approval["id"], "no")


def test_the_web_ui_can_only_deny_a_high_risk_call(tmp_path, clipboard_spy, monkeypatch):
    session = _session(tmp_path, FakeNeonBridge())
    monkeypatch.setattr(cli, "msvcrt", FakeKeyboard())
    monkeypatch.setattr(cli, "_web_approvals", lambda _session: True)
    (tmp_path / "keep.txt").write_text("keep", encoding="utf-8")
    call = json.dumps({"tool_calls": [{"tool": "fs_manage", "args": {"action": "delete", "source": "keep.txt", "permanent": True}}]})
    seen: list[dict] = []
    original_answer = session.chat_log.answer

    def answer(entry_id: int, decision: str) -> None:
        with pytest.raises(ValueError, match="only be approved in the terminal"):
            original_answer(entry_id, "yes")
        original_answer(entry_id, decision)

    monkeypatch.setattr(session.chat_log, "answer", answer)
    thread = _answer_from_web(session, "no", seen)
    cli._handle_chat_reply(session, _reply(code=call))
    thread.join()
    approval = session.chat_log.snapshot()["entries"][1]
    assert approval["high_danger"] and approval["options"] == ["no"]
    assert (approval["state"], approval["by"]) == ("no", "web")
    assert (tmp_path / "keep.txt").exists()


def test_guarded_auto_runs_calls_without_asking_unless_they_carry_a_warning(tmp_path, clipboard_spy, monkeypatch, capsys):
    session = _session(tmp_path, FakeNeonBridge())
    asked = []
    monkeypatch.setattr(cli, "_prompt_confirmation", lambda call, *_: asked.append(call.tool) or "no")
    session.chat_log.change_mode("auto-guarded")  # as the web UI's mode menu does
    assert session.runner.mode is ApprovalMode.AUTO_GUARDED
    cli._deliver_web_messages(session)  # the main loop reports the change in the terminal
    assert "Approval mode: auto-guarded" in capsys.readouterr().out
    cli._deliver_web_messages(session)
    assert "Approval mode" not in capsys.readouterr().out  # reported once

    cli._handle_chat_reply(session, _reply(code=WRITE_CALL))
    assert asked == [] and (tmp_path / "x.txt").read_text(encoding="utf-8") == "fresh text"
    assert "auto-run fs_write" in capsys.readouterr().out
    risky = json.dumps({"tool_calls": [{"tool": "win_powershell", "args": {"command": "Remove-Item x.txt -Force"}}]})
    cli._handle_chat_reply(session, _reply(code=risky, turn_id="t2"))
    assert asked == ["win_powershell"] and (tmp_path / "x.txt").exists()

    notices = [e["text"] for e in session.chat_log.snapshot()["entries"] if e["role"] == "notice"]
    assert notices == ["Approval mode: Guarded Auto. Tool calls run without asking, except calls with a safety warning."]
    with pytest.raises(ValueError, match="listed approval modes"):
        session.chat_log.change_mode("yolo")
    assert cli._handle_command_action("a", session)
    assert session.runner.mode is ApprovalMode.AUTO
    assert cli._handle_command_action("a", session)
    assert session.runner.mode is ApprovalMode.TIERED


def test_manual_mode_main_keeps_the_clipboard_relay(tmp_path: Path, clipboard_spy: list[str], monkeypatch):
    monkeypatch.setenv("WIN_GEMINI_DATA_DIR", str(tmp_path / "appdata"))
    (tmp_path / "hello.txt").write_text("win-gemini-ok", encoding="utf-8")
    inputs = iter(["g", "q"])
    registered: list[dict] = []

    def answer(_prompt: str = "") -> str:
        # While the relay runs, it is registered for other terminals to see.
        registered.extend(json.loads(p.read_text(encoding="utf-8")) for p in (tmp_path / "appdata" / "sessions").glob("*.json"))
        return next(inputs)

    monkeypatch.setattr("builtins.input", answer)
    # Bridge on (port 0 = any free port), but --manual: the autopilot stays off and [g] still works.
    rc = cli.main(["--cwd", str(tmp_path), "--manual", "--no-clipboard-init", "--bridge-port", "0"])
    assert rc == 0
    assert registered and registered[0]["folder"] == tmp_path.as_posix() and registered[0]["bridge_port"] > 0
    assert list((tmp_path / "appdata" / "sessions").glob("*.json")) == []  # gone once it exits


# ---------------------------------------------------------------------------- several terminals


class FakeRegistry:
    def __init__(self, *others: SessionInfo) -> None:
        self.running = list(others)

    def others(self) -> list[SessionInfo]:
        return list(self.running)


OTHER = SessionInfo(tag="other-1a2b", folder="D:/other", pid=1, bridge_port=17337)
OTHER_TAB = {**GEMINI_TAB, "id": 77, "title": "Other chat - Gemini", "url": "https://gemini.google.com/app/zzz"}


def _tagged(tag: str, path: str = "hello.txt") -> str:
    return json.dumps({"protocol": "chatcode-relay/v1", "session": tag,
                       "tool_calls": [{"id": "c1", "tool": "fs_read", "args": {"path": path}}]})


def _flat(text: str) -> str:
    return " ".join(text.split())


def test_same_chat_follows_a_new_chat_to_its_own_path():
    assert same_chat("/app", "/app/abc") and same_chat("/u/1/app/", "/u/1/app/abc") and same_chat(None, "/app/x")
    assert same_chat("/app/abc", "/app/abc")
    assert not same_chat("/app/abc", "/app/def") and not same_chat("/u/1/app", "/app/abc")


def test_copied_tool_calls_run_only_in_the_terminal_they_are_for(tmp_path, clipboard_spy, capsys):
    session = _session(tmp_path, None, enabled=False)
    session.runner.ctx.session_tag = "mine-0000"
    # Alone, untagged calls run as before.
    cli._handle_inbound_text(CALL_JSON, session, source="clipboard")
    assert session.runner.total_calls == 1
    # Calls tagged for a session no running terminal has were set up for another folder or an earlier run: they wait.
    cli._handle_inbound_text(_tagged("old-9999"), session, source="clipboard")
    assert session.runner.total_calls == 1 and session.held_reply.reason == "tag"
    notice = session.chat_log.snapshot()["entries"][-1]
    assert notice["alert"] and notice["actions"] == ["run_held", "retag"]
    assert notice["text"] == ("The chat sent 1 tool call for session `old-9999`, not this terminal's `mine-0000`: it "
                              "was set up for another folder or an earlier run. They did not run.")
    assert "copy the calls and press [p] to run them here" in _flat(capsys.readouterr().out)

    session.registry = FakeRegistry(OTHER)
    cli._handle_inbound_text(CALL_JSON.replace("hello", "x"), session, source="clipboard")
    assert session.runner.total_calls == 1
    assert "other chatcode terminals are running (D:/other), so it did not run here. Press [p]" in _flat(capsys.readouterr().out)

    cli._handle_inbound_text(_tagged(OTHER.tag), session, source="clipboard")
    assert session.runner.total_calls == 1
    assert "its session tag other-1a2b belongs to the terminal in D:/other" in _flat(capsys.readouterr().out)

    cli._handle_inbound_text(_tagged("mine-0000"), session, source="clipboard")
    assert session.runner.total_calls == 2
    # [p] and [m] run whatever the tag says.
    cli._handle_inbound_text(_tagged(OTHER.tag), session, source="manual")
    assert session.runner.total_calls == 3

    # The user runs the held calls here after all: that chat's tag counts as this terminal's from now on.
    session.chat_log.request_action("run_held")
    cli._deliver_web_messages(session)
    assert session.runner.total_calls == 4 and session.held_reply is None and session.accepted_tags == {"old-9999"}
    cli._handle_inbound_text(_tagged("old-9999", "y.txt"), session, source="clipboard")
    assert session.runner.total_calls == 5


def _edit_batch(old: str, new: str, path: str = "notes.txt") -> str:
    return json.dumps({"protocol": "chatcode-relay/v1", "tool_calls": [
        {"id": "call_1", "tool": "fs_edit", "args": {"path": path, "old_text": old, "new_text": new}}]})


def test_the_same_edits_sent_again_straight_after_wait_for_the_user(tmp_path, clipboard_spy, capsys):
    bridge = FakeNeonBridge()
    session = _session(tmp_path, bridge)
    session.runner.mode = ApprovalMode.AUTO
    notes = tmp_path / "notes.txt"
    notes.write_text("def b():\n", encoding="utf-8")
    session.autopilot.send("bootstrap", new_chat=True)
    # An edit that keeps its old text: run twice, it adds the same lines twice (as on 2026-12-11, in protocol.py).
    edit = _edit_batch("def b():", "def a():\n\n\ndef b():")
    cli._handle_chat_reply(session, _reply("", edit))
    assert session.runner.total_calls == 1 and notes.read_text(encoding="utf-8") == "def a():\n\n\ndef b():\n"
    results = bridge.sent[-1]["text"]
    assert "[WINDOWS TOOL RESULT" in results

    # The chat sends the same batch again: it may not have seen the results, or the page reported its answer twice.
    cli._handle_chat_reply(session, _reply("", edit, turn_id="t2"))
    assert session.runner.total_calls == 1 and notes.read_text(encoding="utf-8") == "def a():\n\n\ndef b():\n"
    assert session.held_reply.reason == "repeat" and bridge.sent[-1]["text"] == results
    notice = session.chat_log.snapshot()["entries"][-1]
    assert notice["alert"] and notice["actions"] == ["run_again", "resend"]
    assert _flat(notice["text"]).startswith("The chat sent the same 1 tool call that ran here at ")
    assert "did not run a second time" in _flat(capsys.readouterr().out)
    status = session.chat_log.snapshot()["status"]
    assert status["pair"]["state"] == "held" and status["pair"]["held"]["reason"] == "repeat"
    assert "run_again" in {action for action, *_ in status["actions"]}

    # Sending it the results again answers the chat without running anything twice.
    session.chat_log.request_action("resend")
    cli._deliver_web_messages(session)
    assert session.held_reply is None and session.runner.total_calls == 1 and bridge.sent[-1]["text"] == results

    # It sends the batch once more, and the user says it means to: it runs.
    cli._handle_chat_reply(session, _reply("", edit, turn_id="t3"))
    assert session.held_reply.reason == "repeat"
    session.chat_log.request_action("run_again")
    cli._deliver_web_messages(session)
    assert session.runner.total_calls == 2 and session.held_reply is None
    assert notes.read_text(encoding="utf-8").count("def a():") == 2


def test_repeats_that_only_read_retry_a_failure_or_follow_the_users_message_still_run(tmp_path, clipboard_spy):
    session = _session(tmp_path, FakeNeonBridge())
    session.runner.mode = ApprovalMode.AUTO
    session.autopilot.send("bootstrap", new_chat=True)
    # Reading again does no harm.
    cli._handle_chat_reply(session, _reply("", CALL_JSON))
    cli._handle_chat_reply(session, _reply("", CALL_JSON, turn_id="t2"))
    assert session.runner.total_calls == 2 and session.held_reply is None
    # So is a PowerShell command made only of reading commands.
    listing = json.dumps({"protocol": "chatcode-relay/v1", "tool_calls": [
        {"id": "call_1", "tool": "win_powershell", "args": {"command": "Get-ChildItem -Name"}}]})
    cli._handle_chat_reply(session, _reply("", listing, turn_id="t3"))
    cli._handle_chat_reply(session, _reply("", listing, turn_id="t4"))
    assert session.runner.total_calls == 4 and session.held_reply is None
    # An edit that failed may be tried again as it was.
    failing = _edit_batch("not in the file", "x", path="hello.txt")
    cli._handle_chat_reply(session, _reply("", failing, turn_id="t5"))
    cli._handle_chat_reply(session, _reply("", failing, turn_id="t6"))
    assert session.runner.total_calls == 6 and session.held_reply is None
    # After the user's next message, the chat may have been asked to do the same again.
    edit = _edit_batch("win-gemini-ok", "win-gemini-ok!", path="hello.txt")
    cli._handle_chat_reply(session, _reply("", edit, turn_id="t7"))
    cli._deliver(session, cli._format_followup_task("Add another one.", session.runner.ctx), "your task")
    cli._handle_chat_reply(session, _reply("", edit, turn_id="t8"))
    assert session.runner.total_calls == 8 and session.held_reply is None
    assert (tmp_path / "hello.txt").read_text(encoding="utf-8") == "win-gemini-ok!!"


def test_copies_made_while_the_page_is_read_run_only_when_new_and_tagged(tmp_path, clipboard_spy, capsys, monkeypatch):
    monkeypatch.setattr("win_gemini_cli.autopilot.DUPLICATE_WINDOW_SEC", 0.0)  # as minutes after the answer
    session = _session(tmp_path, FakeNeonBridge())
    session.runner.mode = ApprovalMode.AUTO
    session.runner.ctx.session_tag = "mine-0000"
    session.autopilot.send("bootstrap", new_chat=True)
    write = json.dumps({"protocol": "chatcode-relay/v1", "session": "mine-0000", "tool_calls": [
        {"id": "call_1", "tool": "fs_write", "args": {"path": "log.txt", "content": "one", "overwrite": True}}]})
    cli._handle_chat_reply(session, _reply("", write))  # the extension read the answer from the page: it ran
    cli._deliver(session, cli._format_followup_task("Next one.", session.runner.ctx), "your task")
    assert session.runner.total_calls == 1
    capsys.readouterr()

    # Later, the user copies that earlier answer from the page, Ctrl+C on the whole turn: it does not run again.
    cli._handle_inbound_text(f"Here you go.\n\n```json\n{write}\n```", session, source="clipboard")
    assert session.runner.total_calls == 1
    out = _flat(capsys.readouterr().out)
    assert "The copied tool calls already ran here at " in out and "Press [p] to run them anyway." in out
    assert session.chat_log.snapshot()["entries"][-1]["actions"] == ["clipboard"]
    # Nor does untagged relay JSON, as in chatcode's own tests.
    cli._handle_inbound_text(CALL_JSON.replace("hello", "other"), session, source="clipboard")
    assert session.runner.total_calls == 1 and "have no session tag" in _flat(capsys.readouterr().out)
    # A new batch tagged for this terminal runs: the user copies it when the page could not be read.
    cli._handle_inbound_text(_tagged("mine-0000", "x.txt"), session, source="clipboard")
    assert session.runner.total_calls == 2
    # [p] runs a copy anyway.
    cli._handle_inbound_text(f"```json\n{write}\n```", session, source="manual")
    assert session.runner.total_calls == 3


def test_another_terminals_message_copied_over_this_ones_is_pointed_out(tmp_path, clipboard_spy, capsys):
    session = _session(tmp_path, FakeNeonBridge(fail="Gemini did not confirm all image previews."))
    session.runner.ctx.session_tag = "mine-0000"
    session.registry = FakeRegistry(OTHER)
    assert cli._deliver(session, cli._format_followup_task("Do it.", session.runner.ctx), "your task") == "clipboard"
    assert session.awaiting_paste
    # The user copies something of their own: nothing to say, they see what they paste.
    cli._handle_inbound_text("some notes", session, source="clipboard")
    assert session.awaiting_paste
    capsys.readouterr()

    # The other terminal could not type either, and copied its result over this terminal's message.
    theirs = ("[WINDOWS TOOL RESULT | chatcode-relay/v1]\n\ncwd: `D:/other` | session: other-1a2b | time: 20:09:55 | "
              "calls: 1\n\n### call_1: `fs_read` -> OK (1ms)\n```text\nhi\n```")
    cli._handle_inbound_text(theirs, session, source="clipboard")
    out = _flat(capsys.readouterr().out)
    assert "The terminal in D:/other copied its message for its own chat over this terminal's message" in out
    assert "press [r], or choose Copy the last message" in out
    notice = session.chat_log.snapshot()["entries"][-1]
    assert notice["alert"] and notice["actions"] == ["copy"] and not session.awaiting_paste
    cli._handle_inbound_text(theirs.replace("20:09:55", "20:10:01"), session, source="clipboard")
    assert "copied its message" not in capsys.readouterr().out  # said once

    # [r] puts this terminal's message back, and the chat's answer ends the wait.
    cli._handle_command_action("r", session)
    assert session.awaiting_paste and clipboard_spy[-1] == clipboard_spy[0]
    cli._handle_inbound_text('```json\n{"final_answer": "Done."}\n```', session, source="clipboard")
    assert not session.awaiting_paste


def test_a_chat_tagged_for_another_session_can_be_asked_to_use_this_ones(tmp_path, clipboard_spy):
    bridge = FakeNeonBridge()
    session = _session(tmp_path, bridge)
    session.runner.ctx.session_tag = "mine-0000"
    ap = session.autopilot
    ap.send("bootstrap", new_chat=True)
    cli._handle_chat_reply(session, _reply("", _tagged("old-9999")))  # its own chat, set up for another folder
    assert session.runner.total_calls == 0 and session.held_reply is not None and ap.chat_path == "/app/abc123"
    status = session.chat_log.snapshot()["status"]
    assert status["pair"]["state"] == "held" and status["pair"]["held"] == {"reason": "tag", "tag": "old-9999", "calls": 1}
    assert {"run_held", "retag"} <= {action for action, *_ in status["actions"]}

    session.chat_log.request_action("retag")
    cli._deliver_web_messages(session)
    assert session.held_reply is None and session.runner.total_calls == 0
    sent = bridge.sent[-1]
    assert sent["text"].startswith("[SESSION CHANGE | chatcode-relay/v1]") and sent["tab_id"] == 41
    assert '`"session": "mine-0000"`' in sent["text"]
    assert session.chat_log.snapshot()["status"]["pair"]["state"] == "linked"


def test_replies_from_the_extension_reach_only_the_terminal_whose_chat_they_are_from(tmp_path, clipboard_spy, capsys):
    bridge = FakeNeonBridge()
    session = _session(tmp_path, bridge)
    session.runner.ctx.session_tag = "mine-0000"
    session.registry = FakeRegistry(OTHER)
    ap = session.autopilot
    ap.send("bootstrap", new_chat=True)  # this terminal's chat: tab 41, a new chat at /app
    bridge.sent.clear()
    capsys.readouterr()

    # Another terminal's chat: its calls, its plain answers, and calls tagged for it are left alone, quietly.
    for data in (
        _reply("", CALL_JSON, tab=OTHER_TAB, chat_path="/app/zzz"),
        _reply("Just an answer.", tab=OTHER_TAB, chat_path="/app/zzz"),
        _reply("", _tagged(OTHER.tag)),
    ):
        cli._handle_chat_reply(session, data)
    assert session.runner.total_calls == 0 and not bridge.sent and ap.tab_id == 41
    assert "Just an answer" not in capsys.readouterr().out

    # Its own chat (now at /app/abc123): untagged calls run and the results go back there.
    cli._handle_chat_reply(session, _reply("", CALL_JSON))
    assert session.runner.total_calls == 1 and bridge.sent[-1]["tab_id"] == 41
    # Calls tagged for it from another Gemini chat, such as an old one for this folder, wait: that chat is not linked.
    capsys.readouterr()
    cli._handle_chat_reply(session, _reply("", _tagged("mine-0000", "y.txt"), tab=OTHER_TAB, chat_path="/app/zzz"))
    assert session.runner.total_calls == 1 and ap.tab_id == 41 and session.held_reply.reason == "unlinked"
    notice = session.chat_log.snapshot()["entries"][-1]
    assert notice["actions"] == ["link_held"] and notice["text"] == (
        "The Gemini chat “Other chat - Gemini” is not linked to this terminal, but it sent 1 tool call. "
        "They did not run.")
    # The user links it: the calls run, and the relay follows them there.
    session.chat_log.request_action("link_held")
    cli._deliver_web_messages(session)
    assert session.runner.total_calls == 2 and ap.tab_id == 77 and bridge.sent[-1]["tab_id"] == 77
    assert "Linked the Gemini chat “Other chat - Gemini” to this terminal" in _flat(capsys.readouterr().out)
    # A plain answer in the chat it left is none of its business now.
    cli._handle_chat_reply(session, _reply("An old answer.", chat_path="/app/abc123"))
    assert "An old answer" not in capsys.readouterr().out and session.held_reply is None

    # Clicking Copy on those replies as well runs nothing twice, and nothing from the other terminal's chat.
    capsys.readouterr()
    cli._handle_inbound_text(f"```json\n{CALL_JSON}\n```", session, source="clipboard")
    assert "Skipped a duplicate copy" in _flat(capsys.readouterr().out)
    cli._handle_inbound_text(f"```json\n{_tagged(OTHER.tag)}\n```", session, source="clipboard")
    assert "it comes from another terminal's chat" in _flat(capsys.readouterr().out)
    assert session.runner.total_calls == 2


def test_a_reply_the_extension_says_is_another_terminals_is_left_alone(tmp_path, clipboard_spy):
    bridge = FakeNeonBridge()
    session = _session(tmp_path, bridge)
    session.runner.ctx.session_tag = "mine-0000"
    ap = session.autopilot
    ap.send("bootstrap", new_chat=True)
    # The user linked this terminal's tab to another terminal meanwhile: the extension says whose chat it is now.
    cli._handle_chat_reply(session, _reply("", CALL_JSON, owner_session=OTHER.tag))
    assert session.runner.total_calls == 0 and session.held_reply is None
    # The extension names this terminal as the owner of a chat it never typed into: the user linked it from the popup.
    cli._handle_chat_reply(session, _reply("", CALL_JSON, tab=OTHER_TAB, chat_path="/app/zzz", owner_session="mine-0000"))
    assert session.runner.total_calls == 1 and ap.tab_id == 77


# ---------------------------------------------------------------------------- linking open chats


LINK_FEATURES = ("neon", "web_chat", "chat_targets", "chat_progress", "chat_link", "chat_window")
OLD_CHAT = {"id": 90, "title": "Old project chat", "url": "https://chatgpt.com/c/old"}


class FakeLinkBridge(FakeNeonBridge):
    """An extension 0.9+: it lists the chats open in Chrome and links one to this terminal."""

    def __init__(self, tabs: list[dict] | None = None) -> None:
        super().__init__(features=LINK_FEATURES)
        self.tabs = tabs or []
        self.fail_link: str | None = None
        self.events: list[BridgeEvent] = []

    def request(self, method: str, params: dict | None = None, timeout: float = 15.0) -> Any:
        if method in ("chat.show", "chat.reload"):
            self.sent.append(dict(params or {}))
            self.methods.append(method)
            if self.fail_link:
                raise BridgeError(self.fail_link)
            if method == "chat.show" and params.get("tab_id") is None:  # its tab was closed: opened again
                return {"tab": {**GEMINI_TAB, "id": 70, "url": params["url"]}, "opened": True,
                        "chat_path": urlsplit(params["url"]).path}
            return {"tab": {**GEMINI_TAB, "id": params["tab_id"]}, "opened": False}
        if method not in ("chat.tabs", "chat.link"):
            result = super().request(method, params, timeout)
            if (params or {}).get("tab_id") == CLOSED_TAB:
                result["tab"] = {**result["tab"], "id": 55}  # the conversation, opened again in a tab of its own
            return result
        params = dict(params or {})
        self.sent.append(params)
        self.methods.append(method)
        if self.fail_link:
            raise BridgeError(self.fail_link)
        if method == "chat.tabs":
            return {"tabs": self.tabs}
        tab = next(tab for tab in self.tabs if tab["id"] == params["tab_id"])
        # The conversation: its path on Gemini, its whole address elsewhere.
        url = tab["url"]
        path = urlsplit(url).path if url.startswith(chat_targets.GEMINI_ORIGIN) else url
        return {"tab": {key: tab[key] for key in ("id", "title", "url")}, "chat_path": path}

    def poll_events(self) -> list:
        events, self.events = self.events, []
        return events


def test_the_web_ui_lists_the_open_chats_by_whose_they_are(tmp_path, clipboard_spy):
    blue = SessionInfo(tag=OTHER.tag, folder="D:/other", pid=1, color="blue")
    bridge = FakeLinkBridge([
        {"id": 77, **{k: OTHER_TAB[k] for k in ("title", "url")},
         "owner": {"session": OTHER.tag, "folder": "D:/other", "color": "blue"}, "session_tag": OTHER.tag},
        {**OLD_CHAT, "owner": None, "session_tag": "mine-0000"},  # set up for this folder in an earlier run
        {"id": 91, "title": "Their old chat", "url": "https://claude.ai/chat/x", "owner": None, "session_tag": OTHER.tag},
        {"id": 92, "title": "Blank", "url": "https://chatgpt.com/", "owner": None, "session_tag": None},
        {"id": 41, **{k: GEMINI_TAB[k] for k in ("title", "url")},
         "owner": {"session": "mine-0000", "folder": str(tmp_path), "color": "green"}, "session_tag": "mine-0000"},
        {"id": 93, "title": "Not a chat", "url": "https://example.com/", "owner": None, "session_tag": None},
        {"id": "94", "title": "Malformed", "url": "https://chatgpt.com/c/y"},
    ])
    session = _session(tmp_path, bridge)
    session.runner.ctx.session_tag = "mine-0000"
    session.registry = FakeRegistry(blue)
    session.autopilot.send("bootstrap", new_chat=True)

    tabs = session.chat_log.chat_tabs()
    assert bridge.methods[-1] == "chat.tabs" and bridge.sent[-1] == {"origins": []}
    # This terminal's chat first, then the free ones, then the other terminals' chats; other sites are left out.
    assert [tab["id"] for tab in tabs] == [41, 90, 91, 92, 77]
    here, old, theirs, blank, other = tabs
    assert here["here"] and here["owner"] is None and here["site"] == "Gemini"
    assert old == {"id": 90, "title": "Old project chat", "url": "https://chatgpt.com/c/old", "site": "ChatGPT",
                   "here": False, "owner": None, "tag": "mine-0000", "tag_state": "mine", "tag_owner": None,
                   "last": False, "closed": False}
    assert theirs["site"] == "Claude" and theirs["tag_state"] == "running"
    assert theirs["tag_owner"] == {"folder": "D:/other", "color": "blue"}
    assert blank["tag"] is None and blank["tag_state"] is None
    assert other["owner"] == {"session": OTHER.tag, "folder": "D:/other", "color": "blue"} and not other["here"]
    session.accepted_tags.add("gone-1234")
    bridge.tabs = [{**OLD_CHAT, "owner": None, "session_tag": "gone-1234"}]
    assert session.chat_log.chat_tabs()[0]["tag_state"] == "mine"  # the user ran that tag's calls here
    bridge.tabs[0]["session_tag"] = "older-5678"
    assert session.chat_log.chat_tabs()[0]["tag_state"] == "old"

    pair = session.chat_log.snapshot()["status"]["pair"]
    assert pair["can_link"] and pair["palette"] == COLOR_HEX and pair["state"] == "linked"

    # Why the list cannot be shown.
    bridge.fail_link = "The extension timed out."
    with pytest.raises(ValueError, match="Could not list the chats open in Chrome: The extension timed out."):
        session.chat_log.chat_tabs()
    bridge.features = ("neon",)
    with pytest.raises(ValueError, match="Reload the chatcode bridge extension"):
        session.chat_log.chat_tabs()
    assert not session.chat_log.snapshot()["status"]["pair"]["can_link"]
    bridge.is_connected = False
    with pytest.raises(ValueError, match="not connected"):
        session.chat_log.chat_tabs()
    session.runner.ctx.bridge = None
    with pytest.raises(ValueError, match="--no-bridge"):
        session.chat_log.chat_tabs()


def test_linking_an_open_chat_makes_it_this_terminals_and_tells_it_how_to_reach_this_pc(tmp_path, clipboard_spy):
    bridge = FakeLinkBridge([dict(OLD_CHAT)])
    session = _web_session(tmp_path, bridge)
    session.runner.ctx.session_tag = "mine-0000"
    ap = session.autopilot
    ap.send("bootstrap", new_chat=True)  # a Gemini chat, tab 41
    bridge.sent.clear()
    with pytest.raises(ValueError, match="listed chats"):
        session.chat_log.link_chat("90")

    session.chat_log.link_chat(90)
    cli._deliver_web_messages(session)
    assert bridge.methods[-1] == "chat.link" and bridge.sent[-1] == {"tab_id": 90, "origins": []}
    # The old ChatGPT conversation is this terminal's chat now: chatcode switched to ChatGPT, and remembers it.
    assert (ap.provider, ap.name, ap.tab_id, ap.chat_path) == ("web", "ChatGPT", 90, "https://chatgpt.com/c/old")
    assert bridge.providers == ["web"] and chat_targets.load(session.target_file).id == "chatgpt"
    notice = session.chat_log.snapshot()["entries"][-1]
    assert notice["linked"] and notice["text"] == ("Linked the ChatGPT chat “Old project chat” to this terminal. "
                                                   "Your next message also tells it how to reach this PC.")
    pair = session.chat_log.snapshot()["status"]["pair"]
    assert (pair["state"], pair["site"], pair["title"], pair["relink"]) == ("linked", "ChatGPT", "Old project chat", True)

    # The next message goes into that conversation, with the startup prompt for a chat that is under way.
    session.chat_log.submit("carry on with the refactor")
    cli._deliver_web_messages(session)
    sent = bridge.sent[-1]
    assert bridge.methods[-1] == "chat.send" and "new_chat" not in sent
    assert (sent["tab_id"], sent["chat_path"]) == (90, "https://chatgpt.com/c/old")
    assert sent["text"].startswith(f"{RECONNECT_HEADER}\nThis conversation is now linked to chatcode")
    assert '`"session": "mine-0000"`' in sent["text"] and sent["text"].endswith("## Task\ncarry on with the refactor")
    assert not session.chat_log.snapshot()["status"]["pair"]["relink"]
    # Only once.
    cli._handle_chat_reply(session, {"provider": "web", "tab": {"id": 90}, "chat_path": "https://chatgpt.com/c/old",
                                     "delivery_id": ap.pending_delivery, "text": "On it.", "code_blocks": []})
    session.chat_log.submit("and run the tests")
    cli._deliver_web_messages(session)
    assert bridge.sent[-1]["text"].startswith(USER_TASK_HEADER) and bridge.sent[-1]["tab_id"] == 90

    # A chat the extension cannot link stays where it was.
    bridge.fail_link = "That tab has been closed."
    session.chat_log.link_chat(90)
    cli._deliver_web_messages(session)
    notice = session.chat_log.snapshot()["entries"][-1]
    assert notice["alert"] and notice["text"] == "Could not link that chat: That tab has been closed."
    assert ap.tab_id == 90 and not session.relink


def test_links_made_in_the_popup_or_for_another_terminal_reach_this_one(tmp_path, clipboard_spy):
    bridge = FakeLinkBridge([dict(OTHER_TAB)])
    session = _session(tmp_path, bridge)
    session.runner.ctx.session_tag = "mine-0000"
    ap = session.autopilot
    ap.send("bootstrap", new_chat=True)  # tab 41
    on_link = lambda kind, data: cli._on_link_event(session, kind, data)

    # The popup linked another Gemini chat to this terminal.
    bridge.events = [BridgeEvent("chat_linked", {"tab": OTHER_TAB, "chat_path": "/app/zzz"})]
    cli._process_bridge_events(bridge, on_link=on_link)
    assert (ap.tab_id, ap.chat_path, session.relink) == (77, "/app/zzz", True)
    assert session.chat_log.snapshot()["entries"][-1]["text"].startswith(
        "Linked the Gemini chat “Other chat - Gemini” to this terminal.")

    # The extension reloaded: this terminal claims its chat again, so the tab gets its color back.
    bridge.sent.clear()
    bridge.events = [BridgeEvent("connected", {"extension_version": "0.9.0"})]
    cli._process_bridge_events(bridge, on_link=on_link)
    assert bridge.methods[-1] == "chat.link" and bridge.sent == [{"tab_id": 77, "chat_path": "/app/zzz", "origins": []}]
    bridge.fail_link = "That tab shows another conversation now."
    bridge.events = [BridgeEvent("connected", {"extension_version": "0.9.0"})]
    cli._process_bridge_events(bridge, on_link=on_link)  # nothing to do: the next message finds the chat again
    bridge.fail_link = None

    # Another tab given to another terminal is none of this one's business.
    cli._on_link_event(session, "chat_unlinked", {"tab": GEMINI_TAB, "by": {"folder": "D:/other"}})
    assert ap.tab_id == 77
    # This terminal's chat was linked to the terminal in D:/other: it says so, in red, with a way to link another.
    bridge.events = [BridgeEvent("chat_unlinked", {"tab": OTHER_TAB, "by": {"folder": "D:/other"}})]
    cli._process_bridge_events(bridge, on_link=on_link)
    assert ap.tab_id is None and not ap.linked
    notice = session.chat_log.snapshot()["entries"][-1]
    assert notice["alert"] and notice["actions"] == ["pick_chat"] and notice["text"] == (
        "Your Gemini chat is now linked to the terminal in D:/other. Start a new chat, or link another one.")
    assert session.chat_log.snapshot()["status"]["pair"]["state"] == "none"
    bridge.sent.clear()
    cli._on_link_event(session, "connected", {})
    assert not bridge.sent  # no chat to claim


# ---------------------------------------------------------------------------- each folder's last chat


def test_the_chat_window_can_be_shown_reloaded_or_opened_again_from_the_web_ui(tmp_path, clipboard_spy):
    bridge = FakeLinkBridge()
    session = _session(tmp_path, bridge)
    log, ap = session.chat_log, session.autopilot
    offered = lambda: [action for action, *_ in log.snapshot()["status"]["actions"]]
    assert "show_chat" not in offered()  # no chat yet

    # The page could not take the message: the extension names the tab it was meant for, which is this terminal's.
    bridge.fail = "Gemini's prompt box already holds text that chatcode did not type (\"my notes\")."
    bridge.fail_data = {"tab": {**GEMINI_TAB, "id": 52, "title": "Gemini"}, "chat_path": "/app"}
    log.submit("", new_chat=True)
    cli._deliver_web_messages(session)
    assert (ap.tab_id, ap.chat_path) == (52, "/app") and log.snapshot()["status"]["pair"]["state"] == "linked"
    notice = log.snapshot()["entries"][-1]
    assert notice["actions"] == ["resend", "show_chat"] and "(\"my notes\")" in notice["text"]
    assert offered()[:3] == ["show_chat", "reload_chat", "new_chat"]
    sections = {action: section for action, _, section in log.snapshot()["status"]["actions"]}
    assert sections["show_chat"] == "The chat" and sections["resend"] == "Messages"
    bridge.fail = bridge.fail_data = None

    log.request_action("show_chat")
    cli._deliver_web_messages(session)
    assert bridge.methods[-1] == "chat.show" and bridge.sent[-1] == {"tab_id": 52, "url": None, "origins": []}
    assert log.snapshot()["entries"][-1]["text"] == "The Gemini chat window is in front now. chatcode goes on typing into it there."
    log.request_action("reload_chat")
    cli._deliver_web_messages(session)
    assert bridge.methods[-1] == "chat.reload" and bridge.sent[-1] == {"tab_id": 52}
    assert log.snapshot()["entries"][-1]["text"] == "Reloaded the Gemini page."

    # A conversation whose tab was closed opens again at its address; it has no page to reload until then.
    ap.link({"id": CLOSED_TAB, "title": "Old chat"}, "/app/abc123")
    assert "show_chat" in offered() and "reload_chat" not in offered()
    log.request_action("show_chat")
    cli._deliver_web_messages(session)
    assert bridge.sent[-1] == {"tab_id": None, "url": GEMINI_CHAT, "origins": []}
    assert ap.tab_id == 70 and not ap.closed
    assert log.snapshot()["entries"][-1]["text"] == "Opened the Gemini chat again, in a new browser tab."
    bridge.fail_link = "The chat window has been closed. Start a new chat."
    log.request_action("reload_chat")
    cli._deliver_web_messages(session)
    notice = log.snapshot()["entries"][-1]
    assert notice["alert"] and notice["text"] == "Could not reload the chat page: The chat window has been closed. Start a new chat."
    bridge.fail_link = None

    # An extension older than 0.9.1 cannot: the menu leaves it out.
    bridge.features = LINK_FEATURES[:-1]
    assert "show_chat" not in offered() and "reload_chat" not in offered()


def test_the_web_ui_can_open_the_pc_browser_again_while_chrome_is_disconnected(tmp_path, clipboard_spy, monkeypatch):
    # Remote: Chrome was closed on the PC, and nobody there can press [w].
    from types import SimpleNamespace

    bridge = FakeNeonBridge()
    session = _session(tmp_path, bridge)
    log = session.chat_log
    offered = lambda: [action for action, *_ in log.snapshot()["status"]["actions"]]
    opened, works = [], [True]
    monkeypatch.setattr(cli.webbrowser, "open", lambda url: opened.append(url) or works[0])
    bridge.is_connected = False
    assert "open_browser" not in offered()  # no web UI to open
    session.workspace_ui = SimpleNamespace(url="http://127.0.0.1:5000")
    assert "open_browser" in offered()
    sections = {action: section for action, _, section in log.snapshot()["status"]["actions"]}
    assert sections["open_browser"] == "Browser autopilot"

    log.request_action("open_browser")
    cli._deliver_web_messages(session)
    assert opened == ["http://127.0.0.1:5000"]
    assert log.snapshot()["entries"][-1]["text"].startswith("Opened chatcode's page in the browser on the PC.")

    works[0] = False
    log.request_action("open_browser")
    cli._deliver_web_messages(session)
    notice = log.snapshot()["entries"][-1]
    assert notice["alert"] and notice["text"].startswith("Could not open the browser on the PC.")

    # Once the extension is back, nothing more opens.
    bridge.is_connected = True
    assert "open_browser" not in offered()
    log.request_action("open_browser")
    cli._deliver_web_messages(session)
    assert len(opened) == 2 and log.snapshot()["entries"][-1]["text"] == "The chatcode bridge extension is connected already."


def test_a_message_chatcode_left_unsent_in_the_chat_is_replaced_and_mentioned(tmp_path, clipboard_spy):
    bridge = FakeNeonBridge()
    bridge.cleared_draft = "# CHATCODE RELAY BOOTSTRAP (v1)\nWindows working directory: `D:/Admin/PINPLAY-QUIZZES`"
    session = _session(tmp_path, bridge)
    session.chat_log.submit("what do you see in the repo?", new_chat=True)
    cli._deliver_web_messages(session)
    texts = [e["text"] for e in session.chat_log.snapshot()["entries"] if e["role"] == "notice"]
    assert texts == ["Gemini's message box still held an unsent chatcode message from an earlier run (“# CHATCODE "
                     "RELAY BOOTSTRAP (v1) Windows working directory: `D:/Admin/PINPLAY-QUIZZES`”). chatcode "
                     "replaced it with this one."]




GEMINI_CHAT = "https://gemini.google.com/app/abc123"


def _remembered(folder: Path) -> Path:
    """The folder's last chat, as a run three hours ago left it."""
    chats_file = cli._chats_file()
    last_chats.save(chats_file, folder, LastChat(chat_targets.BUILT_IN["gemini"], GEMINI_CHAT, "Neon chat - Gemini",
                                                 "mine-0000", time.time() - 3 * 3600))
    return chats_file


class _Tty:
    @staticmethod
    def isatty() -> bool:
        return True


def test_each_folder_keeps_its_last_chat_for_the_next_run(tmp_path, clipboard_spy, monkeypatch):
    saved: list[LastChat] = []
    save = last_chats.save
    monkeypatch.setattr(last_chats, "save", lambda path, folder, chat: (saved.append(chat), save(path, folder, chat)))
    session = _session(tmp_path, FakeNeonBridge())
    session.chats_file = cli._chats_file()
    session.runner.ctx.session_tag = "mine-0000"
    session.autopilot.send("bootstrap", new_chat=True)
    cli._remember_chat(session)
    assert not saved  # a new chat has no address of its own yet
    cli._handle_chat_reply(session, _reply("", CALL_JSON))  # it has now: /app/abc123
    cli._remember_chat(session)
    cli._remember_chat(session)  # every turn of the relay loop: written only when something changed
    last = last_chats.load(session.chats_file, tmp_path)
    assert len(saved) == 1 and (last.target.id, last.url, last.title, last.tag) == (
        "gemini", GEMINI_CHAT, "Neon chat - Gemini", "mine-0000")
    cli._remember_chat(session, touch=True)  # at exit: when it was used last
    assert len(saved) == 2
    # [c] moves the terminal to another folder: its chat works there now, so it is that folder's last chat too.
    session.runner.ctx.cwd = tmp_path / "logs"
    cli._remember_chat(session)
    assert last_chats.load(session.chats_file, tmp_path / "logs").url == GEMINI_CHAT and len(saved) == 3


def test_a_new_run_offers_the_folders_last_chat_and_carries_on_there(tmp_path, clipboard_spy, monkeypatch):
    _remembered(tmp_path)
    bridge = FakeLinkBridge()  # no tab shows that chat now
    args = cli.build_arg_parser().parse_args(["--no-open"])
    ctx = ExecutionContext(tmp_path, tmp_path, tmp_path, bridge=bridge)
    ctx.session_tag = "mine-0000"
    seen: dict[str, Any] = {}
    offer = cli._offer_last_chat

    def offered(session: cli.RelaySession) -> None:
        offer(session)
        snapshot = session.chat_log.snapshot()
        seen.update(session=session, notice=snapshot["entries"][-1], status=snapshot["status"])
        # In the web UI, the user presses Carry on, then sends the first task.
        session.chat_log.request_action("resume_last")
        session.chat_log.submit("carry on with the tests")

    monkeypatch.setattr(cli.sys, "stdin", _Tty())
    monkeypatch.setattr(cli, "msvcrt", _Keys(pressed=False))
    monkeypatch.setattr(cli, "_offer_last_chat", offered)
    monkeypatch.setattr(cli, "_relay_commands", lambda session: 0)
    assert cli._run_relay_session(args, ctx, ApprovalMode.TIERED, [], True) == 0

    notice, status = seen["notice"], seen["status"]
    assert notice["actions"] == ["resume_last"] and notice["linked"] and notice["text"] == (
        "Your last chat in this folder: Gemini “Neon chat - Gemini”, 3 hours ago. Carry on there, or send a task to "
        "reuse its open tab if available. Use New chat to start afresh.")
    assert status["pair"]["state"] == "none" and status["pair"]["resume"] == {
        "site": "Gemini", "title": "Neon chat - Gemini", "url": GEMINI_CHAT, "ago": "3 hours ago"}
    assert "resume_last" in [action for action, *_ in status["actions"]]
    # No tab shows it, so the first task goes to its address, which opens it again, with the reconnect prompt.
    assert bridge.methods == ["chat.tabs", "neon.send"]
    sent = bridge.sent[-1]
    assert (sent["tab_id"], sent["chat_path"]) == (CLOSED_TAB, "/app/abc123") and "new_chat" not in sent
    assert sent["text"].startswith(RECONNECT_HEADER) and sent["text"].endswith("## Task\ncarry on with the tests")
    session = seen["session"]
    assert session.autopilot.tab_id == 55 and not session.autopilot.closed
    notices = [e["text"] for e in session.chat_log.snapshot()["entries"] if e["role"] == "notice"]
    assert ("Carrying on with the Gemini chat “Neon chat - Gemini”. Your next message opens it again in a new browser "
            "tab and tells it how to reach this PC.") in notices


def test_startup_reuses_the_folders_open_chat(tmp_path, clipboard_spy, monkeypatch):
    _remembered(tmp_path)
    tab = {"id": 63, "title": "Neon chat - Gemini", "url": GEMINI_CHAT, "owner": None}
    bridge = FakeLinkBridge([tab])
    args = cli.build_arg_parser().parse_args(["--no-open", "--task", "Continue working"])
    ctx = ExecutionContext(tmp_path, tmp_path, tmp_path, bridge=bridge)
    ctx.session_tag = "mine-0000"
    monkeypatch.setattr(cli, "_relay_commands", lambda session: 0)
    assert cli._run_relay_session(args, ctx, ApprovalMode.TIERED, [], True) == 0
    assert bridge.methods == ["chat.tabs", "chat.link", "neon.send"]
    assert bridge.sent[-1]["tab_id"] == 63
    assert "new_chat" not in bridge.sent[-1]
    assert bridge.sent[-1]["text"].startswith(RECONNECT_HEADER)


def test_carrying_on_links_the_last_chat_where_it_is_open_unless_another_terminal_has_it(tmp_path, clipboard_spy):
    _remembered(tmp_path)
    tab = {"id": 63, "title": "Neon chat - Gemini", "url": GEMINI_CHAT + "?hl=en", "owner": None, "session_tag": "mine-0000"}
    bridge = FakeLinkBridge([tab])
    session = _session(tmp_path, bridge)
    session.chats_file = cli._chats_file()
    session.runner.ctx.session_tag = "mine-0000"
    (listed,) = session.chat_log.chat_tabs()
    assert listed["id"] == 63 and listed["last"] and not listed["closed"]

    # Another terminal has it now: it stays there, and the user hears how to move it here.
    tab["owner"] = {"session": OTHER.tag, "folder": "D:/other", "color": "blue"}
    session.chat_log.request_action("resume_last")
    cli._deliver_web_messages(session)
    notice = session.chat_log.snapshot()["entries"][-1]
    assert notice["alert"] and notice["actions"] == ["pick_chat"] and notice["text"] == (
        "The terminal in D:/other uses that chat now. To move it here, pick it under Link a chat…")
    assert not session.autopilot.linked and bridge.methods == ["chat.tabs", "chat.tabs"]

    # Free: carrying on links its tab, which takes this terminal's color.
    tab["owner"] = None
    session.chat_log.request_action("resume_last")
    cli._deliver_web_messages(session)
    ap = session.autopilot
    assert bridge.methods[-1] == "chat.link" and bridge.sent[-1] == {"tab_id": 63, "origins": []}
    assert (ap.tab_id, ap.chat_path, ap.closed, session.relink) == (63, "/app/abc123", False, True)
    assert session.chat_log.snapshot()["entries"][-1]["text"].startswith(
        "Linked the Gemini chat “Neon chat - Gemini” to this terminal.")
    status = session.chat_log.snapshot()["status"]
    assert status["pair"]["resume"] is None and "resume_last" not in [action for action, *_ in status["actions"]]


def test_the_closed_last_chat_is_listed_but_not_offered_beside_another_terminal_in_the_folder(tmp_path, clipboard_spy):
    _remembered(tmp_path)
    bridge = FakeLinkBridge()
    session = _session(tmp_path, bridge)
    session.chats_file = cli._chats_file()
    session.runner.ctx.session_tag = "mine-0000-2"  # a second terminal in this folder
    session.registry = FakeRegistry(SessionInfo(tag="mine-0000", folder=tmp_path.as_posix(), pid=1, color="green"))
    cli._offer_last_chat(session)
    snapshot = session.chat_log.snapshot()
    assert snapshot["entries"] == [] and snapshot["status"]["pair"]["resume"] is None  # most likely that one's chat

    # The list of chats still shows it, for the user to decide.
    (closed,) = session.chat_log.chat_tabs()
    assert closed == {"id": None, "title": "Neon chat - Gemini", "url": GEMINI_CHAT, "site": "Gemini", "here": False,
                      "owner": None, "tag": "mine-0000", "tag_state": "running",
                      "tag_owner": {"folder": tmp_path.as_posix(), "color": "green"},
                      "last": True, "closed": True, "ago": "3 hours ago"}
    session.chat_log.request_action("resume_last")  # its Carry on here button
    cli._deliver_web_messages(session)
    assert session.autopilot.closed and session.autopilot.chat_path == "/app/abc123"
    assert session.chat_log.snapshot()["status"]["pair"]["closed"]
    (closed,) = session.chat_log.chat_tabs()
    assert closed["here"] and closed["closed"]
    # A chat with no tab is not claimed when the extension reconnects: the next message opens it.
    bridge.sent.clear()
    cli._on_link_event(session, "connected", {})
    assert not bridge.sent
    session.chat_log.request_action("resume_last")
    cli._deliver_web_messages(session)
    assert session.chat_log.snapshot()["entries"][-1]["text"] == "That is this terminal's chat already."


# ---------------------------------------------------------------------------- bridge wire format


def test_bridge_records_features_and_queues_neon_replies():
    origin = "chrome-extension://testextensionid"
    bridge = BrowserBridge(port=0, allowed_origins={origin})
    bridge.start()
    try:
        with connect(bridge.url, origin=origin, open_timeout=3) as ws:
            ws.recv(timeout=3)  # welcome
            ws.send(json.dumps({"type": "hello", "protocol": BRIDGE_PROTOCOL, "extension_version": "0.2.0", "features": ["neon", 7]}))
            reply = _reply("hi", CALL_JSON)
            ws.send(json.dumps({"type": "event", "event": "neon_reply", "data": reply}))
            deadline = time.monotonic() + 3
            events: list = []
            while time.monotonic() < deadline and not any(e.kind == "neon_reply" for e in events):
                events += bridge.poll_events()
                time.sleep(0.01)
            assert bridge.supports("neon") and not bridge.supports("other")
            assert bridge.client_info["features"] == ["neon"]
            (neon,) = [e for e in events if e.kind == "neon_reply"]
            assert neon.data["code_blocks"][0]["code"].startswith("{")
    finally:
        bridge.stop()
    assert not bridge.supports("neon")


def test_a_chrome_extension_out_of_step_with_chatcode_is_reported_once_per_version(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "__version__", "0.9.2")
    bridge = FakeNeonBridge()
    session = _session(tmp_path, bridge)

    def notices() -> list[dict]:
        return [e for e in session.chat_log.snapshot()["entries"] if e["role"] == "notice"]

    cli._check_extension(session)  # not connected yet, or an extension too old to say its version
    bridge.client_info = {"extension_version": "test", "features": []}
    cli._check_extension(session)
    assert notices() == []

    # Chrome still runs the extension from before the update: say how to reload it, once.
    bridge.client_info = {"extension_version": "0.9.0", "features": ["neon"]}
    for _ in range(3):
        cli._check_extension(session)
    (notice,) = notices()
    assert notice["alert"] and notice["text"].startswith(
        "Chrome is still running chatcode bridge 0.9.0, older than this chatcode (0.9.2). Open chrome://extensions, "
        "click the reload icon on chatcode bridge")
    bridge.client_info = None  # it reconnects, as a reloaded extension does
    cli._check_extension(session)
    bridge.client_info = {"extension_version": "0.9.2", "features": ["neon"]}
    cli._check_extension(session)
    assert len(notices()) == 1

    # Chrome reads the version from the folder, but runs the code it loaded last, even after a restart. Code from
    # 0.10.4 on says that it reloads itself; without that, the code is older than the folder.
    monkeypatch.setattr(cli, "__version__", "0.10.5")
    bridge.client_info = {"extension_version": "0.10.5", "features": ["neon", "chat_retrieve"]}
    for _ in range(3):
        cli._check_extension(session)
    assert notices()[-1]["alert"] and notices()[-1]["text"].startswith(
        "Chrome is running older chatcode bridge code than its folder holds, although it reports 0.10.5")
    assert len(notices()) == 2
    bridge.client_info = {"extension_version": "0.10.5", "features": ["neon", "chat_retrieve", "self_update"]}
    cli._check_extension(session)
    assert len(notices()) == 2
    monkeypatch.setattr(cli, "__version__", "0.9.2")

    # A chatcode older than the extension needs install.bat run again.
    bridge.client_info = {"extension_version": "0.10.0", "features": ["neon"]}
    cli._check_extension(session)
    assert notices()[-1]["text"] == ("Chrome is running chatcode bridge 0.10.0, newer than this chatcode (0.9.2). "
                                     "Run install.bat again, then restart chatcode.")


def test_a_failed_tool_call_says_why_in_the_chat_view_and_the_relay_log(tmp_path: Path, clipboard_spy: list[str]):
    bridge = FakeNeonBridge()
    session = _session(tmp_path, bridge)
    session.chat_log.submit("read missing.txt")
    cli._deliver_web_messages(session)
    missing = CALL_JSON.replace("hello.txt", "missing.txt")
    cli._handle_chat_reply(session, _reply("Let me look.", missing))

    tool = next(e for e in session.chat_log.snapshot()["entries"] if e["role"] == "tool")
    (call,) = tool["calls"]
    assert call["status"] == "error" and call["error"].startswith("File does not exist:") and "missing.txt" in call["error"]
    assert "File does not exist:" in bridge.sent[-1]["text"]  # the chat is told too
    (log,) = (tmp_path / "logs").glob("*.jsonl")
    (record,) = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert record["status"] == "error" and "File does not exist:" in record["error"]


def test_another_chrome_profile_taking_the_terminal_over_unlinks_its_chat(tmp_path: Path, clipboard_spy: list[str]):
    bridge = FakeNeonBridge()
    session = _session(tmp_path, bridge)

    def notices() -> list[dict]:
        return [e for e in session.chat_log.snapshot()["entries"] if e["role"] == "notice"]

    bridge.client_info = {"browser_id": "home"}
    cli._check_extension(session)  # the profile it started with: nothing to say
    session.chat_log.submit("read hello.txt")
    cli._deliver_web_messages(session)
    assert session.autopilot.linked
    cli._on_link_event(session, "connected", {"browser_id": "home"})  # the same profile, reconnecting
    assert session.autopilot.linked and notices() == []

    # "Connect here" in the popup of the School profile: the chat is a tab of the other profile.
    bridge.client_info = {"browser_id": "school"}
    cli._on_link_event(session, "connected", {"browser_id": "school"})
    assert not session.autopilot.linked
    (notice,) = notices()
    assert notice["actions"] == ["pick_chat", "new_chat"]
    assert notice["text"].startswith("chatcode now works with Chrome in the profile that connected last. Its Gemini "
                                     "chat stays in the other profile. Link a chat in this profile (the extension's "
                                     "popup, This chat, Link to ")
    cli._check_extension(session)
    assert len(notices()) == 1


def test_compact_result_and_relink_preserve_goal(tmp_path, clipboard_spy):
    bridge = FakeNeonBridge()
    session = _session(tmp_path, bridge)
    assert session.compact_results
    cli._task_message(session, "Inspect hello.txt")
    cli._handle_chat_reply(session, _reply("Checking", CALL_JSON))
    result = bridge.sent[-1]["text"]
    assert result.count(COMPACT_REMINDER) == 1 and GEMINI_RELAY_REMINDER not in result
    assert "Task: Inspect hello.txt" in result and reinforce_gemini_relay(result) == result
    session.relink = True
    prompt = cli._task_message(session, "continue")
    assert prompt.startswith(RECONNECT_HEADER) and "Inspect hello.txt" in prompt
    session.changed_conversation()
    assert not session.active_goal


def test_gemini_compact_default_and_full_override(tmp_path, clipboard_spy):
    parser = cli.build_arg_parser()
    assert parser.parse_args([]).compact_results
    assert parser.parse_args(["--compact-results"]).compact_results
    bridge = FakeNeonBridge()
    session = _session(tmp_path, bridge)
    session.compact_results = parser.parse_args(["--no-compact-results"]).compact_results
    assert not session.compact_results
    cli._handle_chat_reply(session, _reply("Checking", CALL_JSON))
    result = bridge.sent[-1]["text"]
    assert "win-gemini-ok" in result
    assert result.count(GEMINI_RELAY_REMINDER) == 1 and COMPACT_REMINDER not in result


def test_visuals_and_commentary_survive_browser_tool_reply(tmp_path, clipboard_spy):
    _, session, reply = _chatgpt_relay(tmp_path)
    ap = session.autopilot
    src = "data:image/png;base64,AAAA"
    data = {**reply, "delivery_id": ap.pending_delivery, "chars": 12, "text": "93% drafted.",
            "visuals": [src, "https://example.com/image", "data:image/svg+xml;base64,AAAA"],
            "markdown": "**93%** drafted."}
    ap.note_progress(data)
    waiting = session.chat_log.snapshot()["status"]["waiting"]
    assert waiting["visuals"] == [src] and "<strong>93%</strong>" in waiting["draft_html"]
    fence = "```"
    cli._handle_chat_reply(session, {**data, "markdown": data["markdown"] + "\n\n" + fence + "json\n" + CALL_JSON + "\n" + fence,
                                     "code_blocks": [{"code": CALL_JSON}]})
    answer = [e for e in session.chat_log.snapshot()["entries"] if e["role"] == "assistant"][-1]
    assert answer["visuals"] == [src] and answer["text"] == "**93%** drafted."
    assert not answer.get("final")
