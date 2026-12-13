"""Tests for the localhost WebSocket bridge, driven by a real WebSocket client posing as the extension."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager

import pytest
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import connect

from win_gemini_cli.bridge import (
    BRIDGE_PROTOCOL,
    CLOSE_BUSY,
    CLOSE_PROTOCOL_MISMATCH,
    CLOSE_TAKEN,
    EXTENSION_HEADER,
    PROBE_PATH,
    BridgeError,
    BridgeNotConnected,
    BrowserBridge,
)

ORIGIN = "chrome-extension://testextensionid"


@pytest.fixture
def bridge():
    b = BrowserBridge(port=0, allowed_origins={ORIGIN})
    b.start()
    try:
        yield b
    finally:
        b.stop()


def _wait_for_event(bridge: BrowserBridge, kind: str, timeout: float = 3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for event in bridge.poll_events():
            if event.kind == kind:
                return event
        time.sleep(0.01)
    raise AssertionError(f"no {kind!r} event within {timeout}s")


@contextmanager
def _connect_extension(bridge: BrowserBridge):
    with connect(bridge.url, origin=ORIGIN, open_timeout=3) as ws:
        welcome = json.loads(ws.recv(timeout=3))
        assert welcome["type"] == "welcome"
        assert welcome["protocol"] == BRIDGE_PROTOCOL
        ws.send(json.dumps({"type": "hello", "protocol": BRIDGE_PROTOCOL, "extension_version": "9.9.9", "user_agent": "test"}))
        _wait_for_event(bridge, "connected")
        yield ws


def _request_in_thread(bridge: BrowserBridge, method: str, params: dict, timeout: float = 3.0):
    box: dict = {}

    def run():
        try:
            box["result"] = bridge.request(method, params, timeout=timeout)
        except BridgeError as exc:
            box["error"] = exc

    thread = threading.Thread(target=run)
    thread.start()
    return thread, box


def test_request_response_round_trip(bridge: BrowserBridge):
    with _connect_extension(bridge) as ws:
        assert bridge.is_connected
        assert bridge.client_info["extension_version"] == "9.9.9"

        thread, box = _request_in_thread(bridge, "dom.query", {"selector": "a"})
        req = json.loads(ws.recv(timeout=3))
        assert req["type"] == "request" and req["method"] == "dom.query" and req["params"] == {"selector": "a"}
        ws.send(json.dumps({"type": "response", "id": req["id"], "ok": True, "result": {"total": 2}}))
        thread.join(3)
        assert box == {"result": {"total": 2}}

        thread, box = _request_in_thread(bridge, "dom.inspect", {"selector": "#nope"})
        req = json.loads(ws.recv(timeout=3))
        ws.send(json.dumps({"type": "response", "id": req["id"], "ok": False, "error": "No element matches #nope",
                            "stage": "acceptance"}))
        thread.join(3)
        assert "No element matches #nope" in str(box["error"])
        assert box["error"].data == {"stage": "acceptance"}


def test_ping_and_element_picked_event(bridge: BrowserBridge):
    with _connect_extension(bridge) as ws:
        ws.send(json.dumps({"type": "ping", "t": 42}))
        assert json.loads(ws.recv(timeout=3)) == {"type": "pong", "t": 42}

        picked = {"tab": {"id": 7, "title": "Example", "url": "https://example.com/"}, "element": {"tag": "a"}}
        ws.send(json.dumps({"type": "event", "event": "element_picked", "data": picked}))
        event = _wait_for_event(bridge, "element_picked")
        assert event.data == picked
        assert bridge.last_picked == picked


def test_garbage_frames_are_ignored(bridge: BrowserBridge):
    with _connect_extension(bridge) as ws:
        ws.send("not json")
        ws.send(b"\x00binary")
        ws.send(json.dumps([1, 2, 3]))
        ws.send(json.dumps({"type": "response", "id": "unknown", "ok": True}))
        ws.send(json.dumps({"type": "ping", "t": 1}))
        assert json.loads(ws.recv(timeout=3))["type"] == "pong"


def _http_get(bridge: BrowserBridge, path: str, headers: dict[str, str]) -> tuple[int, str]:
    req = urllib.request.Request(f"http://127.0.0.1:{bridge.port}{path}", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=3) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


def test_http_probe_answers_extension_only_and_is_not_a_connection(bridge: BrowserBridge):
    # Chrome sends no Origin on an extension's fetch(); the extension names itself in a header instead.
    named = {EXTENSION_HEADER: ORIGIN}
    rich = {**named, "Accept": "application/json"}
    assert json.loads(_http_get(bridge, PROBE_PATH, rich)[1]) == {"protocol": BRIDGE_PROTOCOL, "busy": False}
    assert _http_get(bridge, PROBE_PATH, named) == (200, f"{BRIDGE_PROTOCOL}\n")
    assert _http_get(bridge, f"{PROBE_PATH}?t=1", named)[0] == 200
    assert _http_get(bridge, PROBE_PATH, {"Origin": ORIGIN})[0] == 200
    assert _http_get(bridge, PROBE_PATH, {EXTENSION_HEADER: "chrome-extension://other"})[0] == 403
    assert _http_get(bridge, PROBE_PATH, {"Origin": "https://evil.example", EXTENSION_HEADER: ORIGIN})[0] == 403
    assert _http_get(bridge, PROBE_PATH, {})[0] == 403
    assert not bridge.is_connected
    rejected = {e.data["origin"] for e in bridge.poll_events() if e.kind == "origin_rejected"}
    assert rejected == {"chrome-extension://other", "https://evil.example", "(none)"}

    with _connect_extension(bridge) as ws:
        bridge.set_folder("D:/private/demo")
        assert json.loads(ws.recv(timeout=3))["type"] == "info"
        status = json.loads(_http_get(bridge, PROBE_PATH, rich)[1])
        assert status["busy"] and status["folder"] == "demo" and "browser_id" not in status
        assert _http_get(bridge, PROBE_PATH, named)[0] == 200  # probing never bumps the live connection
        ws.send(json.dumps({"type": "ping", "t": 1}))
        assert json.loads(ws.recv(timeout=3))["type"] == "pong"
        assert bridge.is_connected


def test_extension_header_never_grants_a_websocket(bridge: BrowserBridge):
    with pytest.raises(InvalidStatus) as info:
        connect(bridge.url, additional_headers={EXTENSION_HEADER: ORIGIN}, open_timeout=3)
    assert info.value.response.status_code == 403
    assert not bridge.is_connected


def test_rejects_foreign_origins_once_per_origin(bridge: BrowserBridge):
    for _ in range(2):
        with pytest.raises(InvalidStatus) as info:
            connect(bridge.url, origin="https://evil.example", open_timeout=3)
        assert info.value.response.status_code == 403
    with pytest.raises(InvalidStatus):
        connect(bridge.url, open_timeout=3)  # non-browser client without Origin

    kinds = [(e.kind, e.data.get("origin")) for e in bridge.poll_events()]
    assert kinds == [("origin_rejected", "https://evil.example"), ("origin_rejected", "(none)")]
    assert not bridge.is_connected


def test_second_profile_is_refused_while_first_is_connected(bridge: BrowserBridge):
    with _connect_extension(bridge), connect(bridge.url, origin=ORIGIN, open_timeout=3) as second:
        # It hears which terminal is busy, so its popup can name it and offer "Connect here".
        assert json.loads(second.recv(timeout=3)) == {"type": "busy", "folder": "", "session": "", "color": ""}
        with pytest.raises(ConnectionClosed) as info:
            second.recv(timeout=3)
        assert info.value.rcvd.code == CLOSE_BUSY
        assert _wait_for_event(bridge, "busy_rejected")
        assert bridge.is_connected  # the first connection is untouched


def test_protocol_mismatch_is_refused(bridge: BrowserBridge):
    with connect(bridge.url, origin=ORIGIN, open_timeout=3) as ws:
        ws.recv(timeout=3)  # welcome
        ws.send(json.dumps({"type": "hello", "protocol": "win-gemini-bridge/v0"}))
        with pytest.raises(ConnectionClosed) as info:
            ws.recv(timeout=3)
        assert info.value.rcvd.code == CLOSE_PROTOCOL_MISMATCH
    assert _wait_for_event(bridge, "protocol_mismatch").data["protocol"] == "win-gemini-bridge/v0"
    assert not bridge.is_connected


def test_requests_fail_fast_without_or_after_losing_the_extension(bridge: BrowserBridge):
    with pytest.raises(BridgeNotConnected, match="not connected"):
        bridge.request("tabs.list")

    with _connect_extension(bridge) as ws:
        thread, box = _request_in_thread(bridge, "dom.pick", {}, timeout=30)
        ws.recv(timeout=3)  # the request arrives, but the extension goes away instead of answering
        started = time.monotonic()
        ws.close()
        thread.join(5)
    assert time.monotonic() - started < 5
    assert "disconnected" in str(box["error"])
    assert _wait_for_event(bridge, "disconnected")

    # Reconnecting works and serves requests again.
    with _connect_extension(bridge) as ws2:
        thread, box = _request_in_thread(bridge, "tabs.list", {})
        req = json.loads(ws2.recv(timeout=3))
        ws2.send(json.dumps({"type": "response", "id": req["id"], "ok": True, "result": {"tabs": []}}))
        thread.join(3)
        assert box == {"result": {"tabs": []}}


def test_request_times_out(bridge: BrowserBridge):
    with _connect_extension(bridge) as ws:
        with pytest.raises(BridgeError, match="Timed out"):
            bridge.request("dom.query", {}, timeout=0.2)
        ws.recv(timeout=3)  # the unanswered request was delivered


def test_stop_closes_connection_promptly_and_frees_port():
    bridge = BrowserBridge(port=0, allowed_origins={ORIGIN})
    bridge.start()
    port = bridge.port
    with _connect_extension(bridge) as ws:
        started = time.monotonic()
        bridge.stop()
        assert time.monotonic() - started < 5
        with pytest.raises(ConnectionClosed):
            ws.recv(timeout=3)
    bridge.stop()  # idempotent

    again = BrowserBridge(port=port, allowed_origins={ORIGIN})
    again.start()
    again.stop()


def test_port_in_use_raises_oserror(bridge: BrowserBridge):
    other = BrowserBridge(port=bridge.port, allowed_origins={ORIGIN})
    with pytest.raises(OSError):
        other.start()
    assert not other.is_running


def test_a_second_terminal_takes_the_next_free_port_of_the_range(bridge: BrowserBridge):
    second = BrowserBridge(port=bridge.port, allowed_origins={ORIGIN}, port_count=4)
    second.start()
    try:
        assert bridge.port < second.port < bridge.port + 4
        # Every port of a range that is already taken: the error is raised as before.
        third = BrowserBridge(port=bridge.port, allowed_origins={ORIGIN}, port_count=second.port - bridge.port + 1)
        with pytest.raises(OSError):
            third.start()
        assert not third.is_running
    finally:
        second.stop()


def test_welcome_names_the_terminal_and_folder_changes_are_sent():
    bridge = BrowserBridge(port=0, allowed_origins={ORIGIN}, folder="D:/repo", session="repo-3f9a")
    bridge.start()
    try:
        bridge.set_folder("D:/before-connecting")  # no extension yet: only remembered
        with connect(bridge.url, origin=ORIGIN, open_timeout=3) as ws:
            welcome = json.loads(ws.recv(timeout=3))
            assert welcome["folder"] == "D:/before-connecting" and welcome["session"] == "repo-3f9a"
            ws.send(json.dumps({"type": "hello", "protocol": BRIDGE_PROTOCOL}))
            _wait_for_event(bridge, "connected")
            bridge.set_folder("D:/other")
            assert json.loads(ws.recv(timeout=3)) == {"type": "info", "folder": "D:/other", "session": "repo-3f9a", "color": "",
                                                      "chat_provider": "gemini", "ui_url": ""}
            ui_url = "http:" + "//127.0.0.1:19000"
            bridge.set_ui_url(ui_url)
            assert json.loads(ws.recv(timeout=3))["ui_url"] == ui_url
    finally:
        bridge.stop()


def test_a_chat_picked_in_the_web_ui_reaches_the_extension():
    bridge = BrowserBridge(port=0, allowed_origins={ORIGIN})
    bridge.start()
    try:
        bridge.set_chat_provider("web")  # no extension yet: the welcome carries it
        with connect(bridge.url, origin=ORIGIN, open_timeout=3) as ws:
            assert json.loads(ws.recv(timeout=3))["chat_provider"] == "web"
            ws.send(json.dumps({"type": "hello", "protocol": BRIDGE_PROTOCOL, "features": ["neon", "web_chat", "chat_targets"]}))
            _wait_for_event(bridge, "connected")
            assert bridge.provider_synced
            bridge.set_chat_provider("gemini")
            assert json.loads(ws.recv(timeout=3))["chat_provider"] == "gemini"
            assert bridge.provider_synced
            # Only replies from the chat now picked come through.
            for event in ("chat_reply", "neon_reply"):
                ws.send(json.dumps({"type": "event", "event": event, "data": {"text": event}}))
            seen: list = []
            deadline = time.monotonic() + 3
            while "neon_reply" not in [event.kind for event in seen] and time.monotonic() < deadline:
                seen += bridge.poll_events()
                time.sleep(0.01)
            assert [(event.kind, event.data["text"]) for event in seen] == [("neon_reply", "neon_reply")]
        _wait_for_event(bridge, "disconnected")

        # An extension older than 0.7 reads the chat only from the welcome: after a switch it is out of step.
        with connect(bridge.url, origin=ORIGIN, open_timeout=3) as ws:
            assert json.loads(ws.recv(timeout=3))["chat_provider"] == "gemini"
            ws.send(json.dumps({"type": "hello", "protocol": BRIDGE_PROTOCOL, "features": ["neon", "web_chat"]}))
            _wait_for_event(bridge, "connected")
            assert bridge.provider_synced
            bridge.set_chat_provider("web")
            assert json.loads(ws.recv(timeout=3))["type"] == "info"
            assert not bridge.provider_synced
    finally:
        bridge.stop()


def test_another_profile_can_take_the_terminal_over(bridge: BrowserBridge):
    with _connect_extension(bridge) as first:
        thread, box = _request_in_thread(bridge, "dom.query", {"selector": "a"})
        assert json.loads(first.recv(timeout=3))["method"] == "dom.query"
        # "Connect here" in the other profile's popup.
        with connect(bridge.url + "/?takeover=1", origin=ORIGIN, open_timeout=3) as second:
            assert json.loads(second.recv(timeout=3))["type"] == "welcome"
            with pytest.raises(ConnectionClosed) as info:
                first.recv(timeout=3)
            assert info.value.rcvd.code == CLOSE_TAKEN
            thread.join(3)
            assert "took this terminal over" in str(box["error"])  # the request the first profile was answering
            assert _wait_for_event(bridge, "taken_over")
            second.send(json.dumps({"type": "hello", "protocol": BRIDGE_PROTOCOL, "extension_version": "9.9.9",
                                    "browser_id": "school"}))
            assert _wait_for_event(bridge, "connected").data["extension_version"] == "9.9.9"
            assert bridge.is_connected and bridge.client_info["browser_id"] == "school"
            assert bridge.client_info["takeover"] and bridge.preferred_browser == "school"
            # The first profile's retries are refused now, quietly: the user picked the other one.
            with connect(bridge.url, origin=ORIGIN, open_timeout=3) as again:
                assert json.loads(again.recv(timeout=3))["type"] == "busy"
                with pytest.raises(ConnectionClosed):
                    again.recv(timeout=3)
            assert [e.kind for e in bridge.poll_events()] == []
