"""Loopback HTTP interface to one user-selected Git worktree."""

from __future__ import annotations

import base64
import json
import mimetypes
import subprocess
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .chat_log import ChatLog
from .workspace import UPLOAD_BYTES, Workspace

ASSETS = Path(__file__).with_name("ui_assets")
STATIC_FILES = {"/answer.js": "remote/answer.js", "/answer.css": "remote/answer.css",
                "/": "index.html", "/app.js": "app.js", "/style.css": "style.css", "/icons.svg": "icons.svg"}
ACTION_BYTES = 64 * 1024
IMAGE_BYTES = 10 * 1024 * 1024  # one image pasted into the chat box
MESSAGE_BYTES = 64 * 1024 * 1024  # a chat message with its images, as base64 in JSON
CHAT_ROUTES = ("/api/chat", "/api/chat/approval", "/api/chat/mode", "/api/chat/target", "/api/chat/finish",
               "/api/chat/action", "/api/chat/tabs", "/api/chat/link")
GIT_ERRORS = (ValueError, OSError, subprocess.SubprocessError)


def folder_root(cwd: Path) -> Path:
    """The root of the repository containing ``cwd``, or ``cwd`` itself outside a repository."""
    try:
        return Workspace(cwd).root
    except GIT_ERRORS:
        return cwd.resolve()


class WorkspaceServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, cwd: Path, port: int = 0, chat: ChatLog | None = None):
        self.share_id = ""
        self.chat = chat  # set when a relay session opened the UI
        self.git_error = ""
        try:
            self.workspace: Workspace | None = Workspace(cwd)
            self.root = self.workspace.root
        except GIT_ERRORS as exc:
            if chat is None:
                raise
            # The relay works in any folder, so its chat does too; only source control needs a repository.
            self.workspace, self.root = None, cwd.resolve()
            self.git_error = ("This folder is not a Git repository." if "not a git repository" in str(exc).lower()
                              else str(exc))
        self.lock = threading.Lock()
        super().__init__(("127.0.0.1", port), WorkspaceRequest)
        self.authority = f"127.0.0.1:{self.server_port}"
        self.url = "http://" + self.authority


def _image_bytes(url: object) -> bytes:
    """An image pasted into the chat box, sent as a data: URL."""
    head, _, encoded = url.partition(",") if isinstance(url, str) else ("", "", "")
    if not head.startswith("data:image/") or not head.endswith(";base64"):
        raise ValueError("Expected images as data: URLs.")
    if len(encoded) > IMAGE_BYTES * 4 // 3 + 4:
        raise ValueError(f"Images are limited to {IMAGE_BYTES // (1024 * 1024)} MiB each.")
    return base64.b64decode(encoded, validate=True)


class WorkspaceRequest(BaseHTTPRequestHandler):
    server: WorkspaceServer

    def log_message(self, fmt, *args):
        pass

    def respond(self, code, body, content_type="application/json"):
        if content_type == "application/json":
            body = json.dumps(body, ensure_ascii=True).encode()
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; object-src 'none'; base-uri 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(body)

    def read_body(self, limit: int) -> bytes | None:
        size = int(self.headers.get("Content-Length", "-1"))
        if size < 0 or size > limit:
            self.respond(413, {"error": "Request exceeds the size limit."})
            return None
        self.connection.settimeout(30)
        body = self.rfile.read(size)
        if len(body) != size:
            raise ValueError("Incomplete request.")
        return body

    def read_object(self, limit: int = ACTION_BYTES) -> dict | None:
        body = self.read_body(limit)
        if body is None:
            return None
        data = json.loads(body)
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object.")
        return data

    def serve_chat(self, write: bool, path: str, query: dict):
        chat = self.server.chat
        if write:
            # Read the body even to refuse it: Windows resets a connection closed with unread data.
            data = self.read_object(MESSAGE_BYTES if path == "/api/chat" else ACTION_BYTES)
            if data is None:
                return None
            if chat is None:
                return self.respond(409, {"error": "Chat needs a relay session. Run chatcode and press W."})
            if path == "/api/chat/approval":
                entry_id, decision = data.get("id"), data.get("decision")
                if type(entry_id) is not int or not isinstance(decision, str):
                    raise ValueError("Expected an answer to a tool call.")
                chat.answer(entry_id, decision)
                return self.respond(200, {"ok": True})
            if path == "/api/chat/mode":
                chat.change_mode(data.get("mode"))
                return self.respond(200, {"ok": True})
            if path == "/api/chat/target":
                chat.change_target(data)
                return self.respond(200, {"ok": True})
            if path == "/api/chat/finish":
                chat.finish_answer()
                return self.respond(200, {"ok": True})
            if path == "/api/chat/action":
                chat.request_action(data.get("action"))
                return self.respond(200, {"ok": True})
            if path == "/api/chat/link":
                chat.link_chat(data.get("tab_id"))
                return self.respond(200, {"ok": True})
            text, new_chat, images = data.get("text", ""), data.get("new_chat", False), data.get("images", [])
            if not isinstance(text, str) or not isinstance(new_chat, bool) or not isinstance(images, list):
                raise ValueError("Expected a chat message.")
            return self.respond(200, {"id": chat.submit(text, new_chat=new_chat, images=[_image_bytes(i) for i in images])})
        if path == "/api/chat/tabs":
            # The chats open in Chrome, from the extension: this can take a few seconds.
            if chat is None:
                return self.respond(409, {"error": "Chat needs a relay session. Run chatcode and press W."})
            return self.respond(200, {"tabs": chat.chat_tabs()})
        if path != "/api/chat":
            return self.respond(404, {"error": "Unknown route."})
        if chat is None:
            return self.respond(200, {"available": False})
        try:
            since = max(0, int(query.get("since", ["0"])[0]))
        except ValueError:
            since = 0
        return self.respond(200, {"available": True, **chat.snapshot(since)})

    def refuse(self, error: str):
        """Turn a request away. Its body, if small, is read first: Windows resets a connection closed with unread
        data, and the client then sees the connection drop rather than this answer."""
        try:
            size = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            size = 0
        if 0 < size <= ACTION_BYTES:
            self.connection.settimeout(30)
            self.rfile.read(size)
        return self.respond(403, {"error": error})

    def serve(self, write: bool):
        if self.headers.get("Host") != self.server.authority:
            return self.refuse("Use the local workspace URL.")
        remote_id = self.headers.get("X-ChatCode-Session")
        if remote_id is not None and (not self.server.share_id or remote_id != self.server.share_id):
            return self.refuse("This shared session has ended.")
        if write and (self.headers.get("Origin") != self.server.url or self.headers.get("X-Workspace-Request") != "1"):
            return self.refuse("Open the local workspace to make changes.")
        url = urlsplit(self.path)
        query = parse_qs(url.query)
        workspace = self.server.workspace
        try:
            if not write and url.path in STATIC_FILES:
                asset = ASSETS / STATIC_FILES[url.path]
                content_type = "text/javascript" if asset.suffix == ".js" else mimetypes.guess_type(asset.name)[0]
                return self.respond(200, asset.read_bytes(), content_type or "application/octet-stream")
            if url.path in CHAT_ROUTES:
                # The transcript has its own lock: polling it never waits behind a slow fetch or push.
                return self.serve_chat(write, url.path, query)
            if workspace is None:
                if not write and url.path == "/api/state":
                    root = self.server.root
                    return self.respond(200, {"git": False, "name": root.name or str(root), "root": str(root),
                                              "error": self.server.git_error, "chat": True})
                return self.respond(409, {"error": self.server.git_error})
            with self.server.lock:
                if not write and url.path == "/api/state":
                    state = workspace.status()
                    result = {**state, "git": True, "history": workspace.history(state),
                              "branches": workspace.branches(), "chat": self.server.chat is not None}
                elif not write and url.path == "/api/diff":
                    result = workspace.diff(query.get("scope", [""])[0], query.get("path", [""])[0])
                elif write and url.path == "/api/upload":
                    body = self.read_body(UPLOAD_BYTES)
                    if body is None:
                        return None
                    result = {"message": workspace.upload(query.get("name", [""])[0], body)}
                elif write and url.path == "/api/action":
                    data = self.read_object()
                    if data is None:
                        return None
                    result = {"message": workspace.change(data.get("action"), data)}
                else:
                    return self.respond(404, {"error": "Unknown route."})
            self.respond(200, result)
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            self.respond(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

    def do_GET(self):
        self.serve(False)

    def do_POST(self):
        self.serve(True)


def run_workspace(cwd: Path, port: int = 0, open_browser: bool = True) -> int:
    try:
        with WorkspaceServer(cwd, port) as server:
            print(f"Source control for {server.workspace.root}\n{server.url}\nPress Ctrl+C to close.", flush=True)
            if open_browser:
                webbrowser.open(server.url)
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, OverflowError, subprocess.SubprocessError) as exc:
        print(f"Could not open source control: {exc}")
        return 2
    return 0
