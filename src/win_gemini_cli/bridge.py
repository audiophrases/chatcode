"""Localhost WebSocket bridge between chatcode and the companion Chrome extension.

The CLI listens on ``ws://127.0.0.1:<port>``; the extension's service worker connects to it.
Only the pinned extension origin may connect (browsers always send ``Origin`` on WebSocket
handshakes and pages cannot forge it), and only one browser session is served at a time. Another Chrome profile is
told which terminal is busy ({"type": "busy", "folder", "session", "color"}) and refused with CLOSE_BUSY, unless it
connects to ``/?takeover=1`` (its popup's "Connect here"): then the profile connected so far is closed with
CLOSE_TAKEN, and the requests it was answering fail.

Before opening the WebSocket the extension sends a plain ``GET /probe``, answered with the protocol name
or JSON with busy status when requested.
Chrome logs every refused WebSocket as an extension error, while a refused fetch is silent. Chrome sends
no Origin on extension fetches, so the probe accepts the origin from the ``X-Win-Gemini-Extension`` header.

Several terminals can run at once: each takes the first free port of DEFAULT_BRIDGE_PORT and the
BRIDGE_PORT_COUNT - 1 ports after it, and the extension connects to every one of them. The welcome names
the terminal's folder and session tag, so the extension can show which terminal is which.

Wire format: one JSON object per text frame.

Server -> extension
  {"type": "welcome", "protocol": BRIDGE_PROTOCOL, "server": "...", "version": "...", "chat_provider": "...",
   "folder": "D:/repo", "session": "repo-3f9a", "color": "green"}
  {"type": "info", "folder": "...", "session": "...", "color": "...", "chat_provider": "..."}  (the terminal changed
   folder, or the chat picked in its web UI; extensions without the "chat_targets" feature read only the folder)
  {"type": "request", "id": "r1", "method": "dom.query", "params": {...}}
  {"type": "pong", "t": ...}
Extension -> server
  {"type": "hello", "protocol": BRIDGE_PROTOCOL, "extension_version": "...", "user_agent": "...",
   "features": ["neon"], "browser_id": "..."}  (browser_id, extension 0.9.3+: the Chrome profile, the same each run)
  {"type": "response", "id": "r1", "ok": true, "result": {...}}  |  {"ok": false, "error": "...", "tab"?, "chat_path"?}
   (a message that could not be typed names the tab it was meant for, which stays the terminal's chat)
  {"type": "event", "event": "element_picked", "data": {"tab": {...}, "element": {...}}}
  {"type": "event", "event": "neon_reply", "data": {"tab": {...}, "chat_path": "...", "text": "...", ...}}
  {"type": "ping", "t": ...}

Request methods: tabs.list, dom.query, dom.inspect, dom.pick, and with the "neon" feature (extension 0.2+)
neon.send (type a message into the Gemini chat) and neon.status. With "neon_images", neon.send accepts
an images array of {name, data} JPEG previews (base64) and returns image_count. With "chatgpt_images",
chat.send supports the same payload and receipt for the built-in ChatGPT target. With "text_attachments",
both adapters accept a UTF-8 file in the same array with mime set to "text/plain". Extensions without a feature answer its
methods with an error, and older CLIs ignore events they do not know, so features need no protocol bump.
With "web_chat", chat.send types into another chat site (src/web-chat.js) and its replies come as chat_reply
events: {"tab", "chat_path", "delivery_id", "text", "code_blocks"}, or {"tab", "chat_path", "delivery_id",
"error"} when the site dropped the message or its tab closed. Newer extensions add "paused": true to an error when
the message went from the page and could not be found again with an answer: it may well be in the conversation, so
it is not to be sent again without the user. Before that, or before the watch carries on, a chat_recheck event says
what the page showed: {"tab", "chat_path", "delivery_id", "outcome": "resumed" | "paused", "hidden", "scrolled",
"waited_ms", "turns_at_send", "before" and "after": {"prompt", "reply", "here", "busy", "in_box", "turns"}}.
With "chat_targets" (extension 0.7+), the extension
follows the chat_provider of info messages, so the terminal can switch chats while connected. With "chat_progress"
(extension 0.8+), the chat page reports what it sees while the answer is awaited, at least every 2 seconds, as
chat_progress events: {"tab", "chat_path", "delivery_id", "chars", "busy", "guessed"}, plus "text" and
"code_blocks" (the answer so far) whenever the answer changed since the last one. And chat.finish
{"delivery_id"} has the page send the answer it shows now, finished or not, as the usual chat_reply event.
Newer extensions add "markdown" wherever it sends an answer's "text" (neon_reply, chat_reply, chat_progress and
chat.retrieve's result): the same answer as Markdown, with its headings, lists, tables and code blocks, or "" if the
page could not be converted. "text" stays the page's plain text, which the relay parser reads.

With "chat_link" (extension 0.9+), a terminal's chat tab is shown in the terminal's color (a tab group, and a stripe
on the page), neon_reply events name the terminal whose chat the tab shows ("owner_session"), and:
  chat.tabs {"origins": [...], "tab_id"?: n}  lists the tabs open on a chat site (the built-in ones plus "origins"):
      {"tabs": [{"id", "title", "url", "owner": {"session", "folder", "color", "port"} | null,
                 "session_tag": the last session tag the page shows, or null}]}
  chat.link {"tab_id", "origins"}  makes that tab this terminal's chat: {"tab", "chat_path"}. A terminal that had
      it hears chat_unlinked.
  event chat_linked {"tab", "chat_path"}: the user linked a tab to this terminal from the extension's popup.
  event chat_unlinked {"tab", "reason": "taken" | "closed", "by": {"session", "folder", "color"}?}: this terminal's
      chat tab was linked to another terminal, or closed.

With "chat_window" (extension 0.9.1+):
  chat.show {"tab_id"?, "url"?, "origins"}  brings the terminal's chat window to the front (restoring it if
      minimized), or opens the conversation at "url" again in a browser tab when its tab was closed:
      {"tab", "opened", "chat_path"?}.
  chat.reload {"tab_id"?}  loads the chat's page again: {"tab"}. An answer it was writing is no longer watched.
neon.send and chat.send also return "cleared_draft" when the message box held chatcode's own message, left unsent by
an earlier run, and it was replaced.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import logging
import queue
import socket
import threading
from dataclasses import dataclass, field
from http import HTTPStatus
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from websockets.exceptions import ConnectionClosed
from websockets.http11 import Request, Response
from websockets.sync.server import Server, ServerConnection, serve

from . import __version__

BRIDGE_PROTOCOL = "win-gemini-bridge/v1"
DEFAULT_BRIDGE_PORT = 17337
BRIDGE_PORT_COUNT = 10  # terminals take the first free port of 17337-17346; the extension tries them all
# Pinned by the public "key" in chrome-extension/manifest.json (see tests/test_browser_tools.py).
DEFAULT_EXTENSION_ID = "jfhjphlnkfcilhmaibgmbecopnpndnij"
PROBE_PATH = "/probe"
EXTENSION_HEADER = "X-Win-Gemini-Extension"  # how the extension identifies itself on /probe

CLOSE_BUSY = 4002
CLOSE_PROTOCOL_MISMATCH = 4003
CLOSE_TAKEN = 4004  # another Chrome profile took the terminal over ("Connect here" in its popup)
TAKEOVER_QUERY = "takeover=1"
MAX_MESSAGE_BYTES = 8 * 1024 * 1024
TARGETS_FEATURE = "chat_targets"  # the extension follows chat switches sent in info messages
LINK_FEATURE = "chat_link"  # chat tabs in the terminal's color, and chat.tabs / chat.link
WINDOW_FEATURE = "chat_window"  # chat.show and chat.reload
SELF_UPDATE_FEATURE = "self_update"  # the extension runs src/updates.js: it reloads itself when its folder changes

_logger = logging.getLogger("win_gemini_cli.bridge")
# websockets logs handshake noise; keep it off the Rich console unless someone configures logging.
_logger.addHandler(logging.NullHandler())


def extension_origin(extension_id: str) -> str:
    """Return the WebSocket ``Origin`` header value Chrome sends for an extension ID."""
    return f"chrome-extension://{extension_id}"


class BridgeError(RuntimeError):
    """Raised when a request to the Chrome extension cannot be completed.

    ``data`` holds what the extension said besides the error: for a message it could not type, the "tab" (and its
    "chat_path") the message was meant for.
    """

    def __init__(self, message: str, data: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.data: dict[str, Any] = data or {}


class BridgeNotConnected(BridgeError):
    """Raised when no Chrome extension is connected to the bridge."""


@dataclass(slots=True)
class BridgeEvent:
    """Something the CLI should surface: connections, picks, rejected handshakes."""

    kind: str
    data: dict[str, Any] = field(default_factory=dict)


class _PendingRequest:
    __slots__ = ("done", "result", "error", "data")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.result: Any = None
        self.error: str | None = None
        self.data: dict[str, Any] = {}


def _bind_listener(host: str, port: int) -> socket.socket:
    """Bind a listening socket that no other process can share (Windows allows port sharing otherwise)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        sock.listen()
    except OSError:
        sock.close()
        raise
    return sock


class BrowserBridge:
    """Background WebSocket server that lets chatcode query the Chrome extension and receive its events."""

    def __init__(
        self,
        port: int = DEFAULT_BRIDGE_PORT,
        host: str = "127.0.0.1",
        allowed_origins: set[str] | frozenset[str] | None = None,
        server_name: str = "chatcode",
        chat_provider: str = "gemini",
        *,
        port_count: int = 1,
        folder: str = "",
        session: str = "",
        color: str = "",
        preferred_browser: str = "",
    ) -> None:
        self.host = host
        self.port = port
        self.port_count = max(1, port_count)  # try port, port + 1, ... until one is free
        self.preferred_browser = preferred_browser
        self.folder = folder
        self.session = session
        self.color = color
        self.allowed_origins = frozenset(allowed_origins or {extension_origin(DEFAULT_EXTENSION_ID)})
        self.server_name = server_name
        self.chat_provider = chat_provider
        self.ui_url = ""
        self._client_ui_url = ""
        self.last_picked: dict[str, Any] | None = None
        self._client_provider: str | None = None  # the chat provider the connected extension was told

        self._lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._conn: ServerConnection | None = None
        self._client_info: dict[str, Any] | None = None
        self._pending: dict[str, _PendingRequest] = {}
        self._ids = itertools.count(1)
        self._events: queue.Queue[BridgeEvent] = queue.Queue()
        self._reported_origins: set[str] = set()
        self._busy_reported = False
        self._server: Server | None = None
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------------ lifecycle

    @property
    def url(self) -> str:
        return f"ws://{self.host}:{self.port}"

    @property
    def is_running(self) -> bool:
        return self._server is not None

    @property
    def is_connected(self) -> bool:
        with self._lock:
            return self._conn is not None and self._client_info is not None

    @property
    def client_info(self) -> dict[str, Any] | None:
        with self._lock:
            return dict(self._client_info) if self._client_info is not None else None

    def supports(self, feature: str) -> bool:
        """Whether the connected extension announced ``feature`` (for example "neon") in its hello."""
        with self._lock:
            info = self._client_info
            return info is not None and feature in info.get("features", ())

    def start(self) -> None:
        """Bind and start serving in a daemon thread.

        Takes the first free port of ``port`` and the ``port_count - 1`` ports after it. Raises OSError if
        none is free.
        """
        if self._server is not None:
            return
        ports = range(self.port, min(self.port + self.port_count, 65536)) if self.port else [0]
        for port in ports:
            try:
                sock = _bind_listener(self.host, port)
                break
            except OSError:
                if port == ports[-1]:
                    raise
        self.port = sock.getsockname()[1]
        self._server = serve(
            self._handle_connection,
            sock=sock,
            process_request=self._process_request,
            max_size=MAX_MESSAGE_BYTES,
            server_header=f"{self.server_name}/{__version__}",
            logger=_logger,
        )
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="chatcode-browser-bridge",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        """Close the extension connection and the listener. Safe to call more than once."""
        server, self._server = self._server, None
        if server is None:
            return
        server.shutdown()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        self._fail_all_pending("chatcode's browser bridge stopped.")

    # ------------------------------------------------------------------ public API

    def set_folder(self, folder: str) -> None:
        """Tell the extension that this terminal now works in ``folder`` (it lists terminals by folder)."""
        with self._lock:
            self.folder = folder
            conn = self._conn if self._client_info is not None else None
        if conn is not None:
            self._send_info(conn)

    def set_ui_url(self, url: str) -> None:
        """Tell Chrome which local workspace tab belongs to this terminal."""
        with self._lock:
            self.ui_url = url
            conn = self._conn if self._client_info is not None else None
        if conn is not None:
            self._send_info(conn)

    def set_chat_provider(self, provider: str) -> None:
        """Switch the chat whose replies this terminal takes ("gemini", "web" or "clipboard"), telling the extension."""
        with self._lock:
            self.chat_provider = provider
            conn = self._conn if self._client_info is not None else None
        if conn is not None:
            self._send_info(conn)

    @property
    def provider_synced(self) -> bool:
        """The connected extension knows the current chat provider. An extension without the "chat_targets"
        feature learns it only from the welcome, so it is out of step after a switch until it reconnects."""
        with self._lock:
            return self._client_provider == self.chat_provider

    def _send_info(self, conn: ServerConnection) -> None:
        with self._lock:
            provider = self.chat_provider
            ui_url = self.ui_url
            follows = self._client_info is not None and TARGETS_FEATURE in self._client_info.get("features", ())
            payload = {"type": "info", "folder": self.folder, "session": self.session, "color": self.color,
                       "chat_provider": provider, "ui_url": ui_url}
        try:
            self._send(conn, payload)
        except ConnectionClosed:
            return
        if follows:
            with self._lock:
                if self._conn is conn:
                    self._client_provider = provider
                    self._client_ui_url = ui_url

    def poll_events(self) -> list[BridgeEvent]:
        """Drain events queued by the server thread (non-blocking)."""
        events: list[BridgeEvent] = []
        while True:
            try:
                events.append(self._events.get_nowait())
            except queue.Empty:
                return events

    def request(self, method: str, params: dict[str, Any] | None = None, timeout: float = 15.0) -> Any:
        """Send a request to the extension and block until it answers, fails, or times out."""
        with self._lock:
            conn = self._conn if self._client_info is not None else None
            if conn is None:
                raise BridgeNotConnected(
                    f"The Chrome extension is not connected to chatcode's browser bridge ({self.url}). "
                    "Ask the user to make sure the chatcode bridge extension is installed and enabled "
                    "(load it unpacked from the repo's chrome-extension/ folder) and to click its toolbar icon "
                    "to reconnect."
                )
            req_id = f"r{next(self._ids)}"
            pending = _PendingRequest()
            self._pending[req_id] = pending

        try:
            try:
                self._send(conn, {"type": "request", "id": req_id, "method": method, "params": params or {}})
            except ConnectionClosed as exc:
                raise BridgeError("The Chrome extension disconnected before the request could be sent.") from exc
            if not pending.done.wait(timeout):
                raise BridgeError(f"Timed out after {timeout:g}s waiting for the Chrome extension to answer '{method}'.")
            if pending.error is not None:
                raise BridgeError(pending.error, pending.data)
            return pending.result
        finally:
            with self._lock:
                self._pending.pop(req_id, None)

    # ------------------------------------------------------------------ server internals

    def _process_request(self, connection: ServerConnection, request: Request) -> Response | None:
        origin = request.headers.get("Origin")
        is_probe = request.path.split("?", 1)[0] == PROBE_PATH
        if is_probe and origin is None:
            # Chrome omits Origin on an extension's fetch(), so the extension names itself. Pages cannot
            # send custom headers cross-origin without a CORS preflight (never approved here), and the
            # probe omits absolute paths and raw profile IDs. WebSocket handshakes still require a real Origin.
            origin = request.headers.get(EXTENSION_HEADER)
        if origin in self.allowed_origins:
            if is_probe:
                if request.headers.get("Accept") == "application/json":
                    with self._lock:
                        status: dict[str, Any] = {"protocol": BRIDGE_PROTOCOL, "busy": self._conn is not None}
                        if status["busy"]:
                            status.update(folder=Path(self.folder).name, session=self.session, color=self.color)
                        elif self.preferred_browser:
                            status["preferred"] = hashlib.sha256(self.preferred_browser.encode()).hexdigest()
                    response = connection.respond(HTTPStatus.OK, json.dumps(status))
                    del response.headers["Content-Type"]
                    response.headers["Content-Type"] = "application/json"
                    return response
                return connection.respond(HTTPStatus.OK, f"{BRIDGE_PROTOCOL}\n")
            return None
        shown = origin or "(none)"
        with self._lock:
            first_time = shown not in self._reported_origins
            self._reported_origins.add(shown)
        if first_time:
            self._events.put(BridgeEvent("origin_rejected", {"origin": shown}))
        return connection.respond(HTTPStatus.FORBIDDEN, "Origin not allowed.\n")

    def _handle_connection(self, conn: ServerConnection) -> None:
        request = conn.request
        takeover = request is not None and TAKEOVER_QUERY in urlsplit(request.path).query.split("&")
        with self._lock:
            previous = self._conn
            busy = previous is not None and not takeover
            if previous is not None and takeover:
                # The user picked this profile: the other one's retries need no warning in the terminal.
                self._busy_reported = True
            if not busy:
                self._conn = conn
                self._client_info = None
                self._client_provider = self.chat_provider
                self._client_ui_url = self.ui_url
                welcome = {
                    "type": "welcome",
                    "protocol": BRIDGE_PROTOCOL,
                    "server": self.server_name,
                    "chat_provider": self.chat_provider,
                    "ui_url": self.ui_url,
                    "version": __version__,
                    "folder": self.folder,
                    "session": self.session,
                    "color": self.color,
                }
            report_busy = busy and not self._busy_reported
            if report_busy:
                self._busy_reported = True
        if busy:
            if report_busy:
                self._events.put(BridgeEvent("busy_rejected", {}))
            # Which terminal this is, so the other profile's popup can name it and offer to connect it there.
            try:
                self._send(conn, {"type": "busy", "folder": self.folder, "session": self.session, "color": self.color})
            except ConnectionClosed:
                return
            conn.close(CLOSE_BUSY, "chatcode is already connected to another browser profile")
            return
        if previous is not None:
            # "Connect here" in another profile's popup: that profile has the terminal from now on.
            self._fail_all_pending("Chrome in another profile took this terminal over before the answer came.")
            try:
                previous.close(CLOSE_TAKEN, "Another Chrome profile took this terminal over.")
            except Exception:  # noqa: BLE001 - it may be closing already
                pass
            self._events.put(BridgeEvent("taken_over", {}))

        try:
            self._send(conn, welcome)
            for raw in conn:
                self._on_message(conn, raw)
        except ConnectionClosed:
            pass
        finally:
            with self._lock:
                was_current = self._conn is conn
                info = self._client_info
                if was_current:
                    self._conn = None
                    self._client_info = None
                    self._client_provider = None
                    self._busy_reported = False
            if was_current:
                self._fail_all_pending("The Chrome extension disconnected before answering.")
                if info is not None:
                    self._events.put(BridgeEvent("disconnected", info))

    def _on_message(self, conn: ServerConnection, raw: str | bytes) -> None:
        if not isinstance(raw, str):
            return
        try:
            msg = json.loads(raw)
        except ValueError:
            return
        if not isinstance(msg, dict):
            return

        kind = msg.get("type")
        if kind == "ping":
            self._send(conn, {"type": "pong", "t": msg.get("t")})
        elif kind == "hello":
            features = msg.get("features")
            first = msg.get("first_port")
            request = conn.request
            info = {
                "protocol": msg.get("protocol"),
                "extension_version": msg.get("extension_version"),
                "user_agent": msg.get("user_agent"),
                "features": [f for f in features if isinstance(f, str)] if isinstance(features, list) else [],
                # The Chrome profile it runs in (extension 0.9.3+): another one may take the terminal over.
                "first_port": first if type(first) is int and 1 <= first <= 65535 else None,
                "takeover": request is not None and TAKEOVER_QUERY in urlsplit(request.path).query.split("&"),
                "browser_id": str(msg.get("browser_id") or "")[:64],
            }
            if info["protocol"] != BRIDGE_PROTOCOL:
                self._events.put(BridgeEvent("protocol_mismatch", info))
                conn.close(CLOSE_PROTOCOL_MISMATCH, f"chatcode expects {BRIDGE_PROTOCOL}")
                return
            with self._lock:
                if self._conn is not conn:
                    return
                if info["browser_id"] and (not self.preferred_browser or info["takeover"]):
                    self.preferred_browser = info["browser_id"]
                self._client_info = info
                stale = (self._client_provider != self.chat_provider or self._client_ui_url != self.ui_url)
                # The workspace or provider may have changed after the welcome went out.
            if stale:
                self._send_info(conn)
            self._events.put(BridgeEvent("connected", info))
        elif kind == "response":
            self._resolve(msg)
        elif kind == "event":
            data = msg.get("data")
            if not isinstance(data, dict):
                data = {}
            if msg.get("event") == "element_picked":
                self.last_picked = data
                self._events.put(BridgeEvent("element_picked", data))
            elif (self.chat_provider, msg.get("event")) in (("gemini", "neon_reply"), ("web", "chat_reply"),
                                                             ("web", "chat_progress"), ("web", "chat_recheck")):
                self._events.put(BridgeEvent(msg["event"], data))
            elif msg.get("event") in ("chat_linked", "chat_unlinked"):
                self._events.put(BridgeEvent(msg["event"], data))

    def _resolve(self, msg: dict[str, Any]) -> None:
        with self._lock:
            pending = self._pending.get(str(msg.get("id")))
        if pending is None:
            return  # late answer to a request that already timed out
        if msg.get("ok"):
            pending.result = msg.get("result")
        else:
            pending.error = str(msg.get("error") or "The Chrome extension reported an unknown error.")
            pending.data = {key: msg[key] for key in ("tab", "chat_path", "stage") if key in msg}
        pending.done.set()

    def _fail_all_pending(self, reason: str) -> None:
        with self._lock:
            pending = list(self._pending.values())
        for item in pending:
            if not item.done.is_set():
                item.error = reason
                item.done.set()

    def _send(self, conn: ServerConnection, payload: dict[str, Any]) -> None:
        data = json.dumps(payload, ensure_ascii=False)
        with self._send_lock:
            conn.send(data)
