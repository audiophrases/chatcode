"""Opt-in mobile chat hub. Only the local session registry supplies upstream addresses."""
from __future__ import annotations

import http.client
from http.server import ThreadingHTTPServer
import json
import re
import secrets
import shutil
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .sessions import SessionRegistry
from .web_ui import ASSETS, WorkspaceRequest

FILES = {"/": ("remote.html", "text/html; charset=utf-8"), "/remote.js": ("remote.js", "text/javascript"),
         "/remote.css": ("remote.css", "text/css"), "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
         "/sw.js": ("sw.js", "text/javascript"), "/192.png": ("192.png", "image/png"), "/512.png": ("512.png", "image/png")}


class RemoteHub(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, data: Path, port=17357, hostname=""):
        self.registry = SessionRegistry(data / "sessions")
        self.lock = threading.Lock()
        self.code = secrets.token_hex(8)
        self.deadline = time.monotonic() + 600
        self.token = ""
        super().__init__(("127.0.0.1", port), RemoteRequest)
        self.authority = f"127.0.0.1:{self.server_port}"
        self.local_url = "http://" + self.authority
        self.origin = f"https://{hostname}:8443" if hostname else self.local_url

    def shared(self):
        return {s.share_id: s for s in self.registry.others()
                if re.fullmatch("[a-f0-9]{32}", s.share_id) and type(s.shared_port) is int
                and 0 < s.shared_port <= 65535 and s.shared_port != self.server_port}


class RemoteRequest(WorkspaceRequest):
    server: RemoteHub

    def serve(self, write):
        hub = self.server
        if self.headers.get("Host") not in {hub.authority, urlsplit(hub.origin).netloc}:
            return self.refuse("Invalid host.")
        if self.headers.get("Origin", hub.origin) != hub.origin or (write and not self.headers.get("Origin")):
            return self.refuse("Invalid origin.")
        try:
            url = urlsplit(self.path)
            if not write and url.path in FILES:
                name, mime = FILES[url.path]
                return self.respond(200, (ASSETS / "remote" / name).read_bytes(), mime)
            if write and url.path == "/pair":
                body = self.read_object(1024)
                if body is None:
                    return
                code = body.get("code")
                with hub.lock:
                    if not (hub.code and time.monotonic() < hub.deadline and isinstance(code, str)
                            and code.isascii() and secrets.compare_digest(code, hub.code)):
                        return self.respond(403, {"error": "Invalid or expired code. Restart the hub for a new code."})
                    hub.code = ""
                    hub.token = secrets.token_urlsafe(32)
                    hub.deadline = time.monotonic() + 43200
                    return self.respond(200, {"token": hub.token})
            auth = self.headers.get("Authorization", "")
            if not hub.token or time.monotonic() >= hub.deadline or not secrets.compare_digest(
                    auth.encode(), ("Bearer " + hub.token).encode()):
                return self.refuse("Pair this device with the PC.")
            if write and url.path == "/disconnect":
                if self.read_object(1024) is None:
                    return
                hub.token = ""
                return self.respond(200, {"ok": True})
            shared = hub.shared()
            if not write and url.path == "/sessions":
                return self.respond(200, {"sessions": [
                    {"id": key, "folder": Path(s.folder).name, "tag": s.tag, "connected": bool(s.browser_id)}
                    for key, s in shared.items()]})
            match = re.fullmatch(r"/session/([a-f0-9]{32})/(chat|approval)", url.path)
            if not match or match[1] not in shared or (not write and match[2] != "chat"):
                return self.respond(404, {"error": "Session unavailable. Return to Sessions."})
            session = shared[match[1]]
            path = "/api/chat"
            payload = None
            if write:
                body = self.read_object()
                if body is None:
                    return
                if match[2] == "approval":
                    if body.get("decision") not in ("yes", "no") or type(body.get("id")) is not int:
                        raise ValueError("Choose Allow once or Deny.")
                    path += "/approval"
                    payload = {"id": body["id"], "decision": body["decision"]}
                else:
                    payload = {"text": body.get("text")}
            else:
                since = max(0, int(parse_qs(url.query).get("since", ["0"])[0]))
                path += f"?since={since}"
            upstream = http.client.HTTPConnection("127.0.0.1", session.shared_port, timeout=5)
            try:
                headers = {"Origin": f"http://127.0.0.1:{session.shared_port}", "X-Workspace-Request": "1",
                           "X-ChatCode-Session": session.share_id, "Content-Type": "application/json"}
                upstream.request("POST" if write else "GET", path, json.dumps(payload) if write else None, headers)
                reply = upstream.getresponse()
                result = json.loads(reply.read())
                if not write and reply.status == 200:
                    for entry in result["entries"]:
                        entry.pop("html", None)
                        entry.pop("images", None)
                    status = result.get("status", {})
                    result["status"] = {key: status.get(key) for key in ("mode", "target_name", "waiting", "label")}
                self.respond(409 if reply.status == 403 else reply.status, result)
            finally:
                upstream.close()
        except ValueError as exc:
            self.respond(400, {"error": str(exc)})
        except (OSError, http.client.HTTPException):
            self.respond(503, {"error": "Cannot reach this workspace. Check the PC."})


def run_hub(data: Path, tailscale: bool) -> int:
    process = None
    try:
        hostname = ""
        if tailscale:
            exe = shutil.which("tailscale") or r"C:\Program Files\Tailscale\tailscale.exe"
            status = json.loads(subprocess.check_output([exe, "status", "--json"], timeout=10))
            hostname = status["Self"]["DNSName"].rstrip(".")
            if status["BackendState"] != "Running" or not hostname.endswith(".ts.net"):
                raise ValueError("Sign in to Tailscale and enable MagicDNS first.")
        with RemoteHub(data, hostname=hostname) as hub:
            if tailscale:
                process = subprocess.Popen([exe, "serve", "--https=8443", hub.local_url])
            print(f"ChatCode Remote   {hub.origin}\nOne-time pairing code (10 minutes): {hub.code}\n"
                  "Share a workspace in another terminal with chatcode --share. Ctrl+C stops the hub.", flush=True)
            hub.timeout = 0.5
            while process is None or process.poll() is None:
                hub.handle_request()
            print("Tailscale Serve stopped. Check the output above.")
            return 1
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        print(f"Cannot start ChatCode Remote: {exc}")
        return 1
    finally:
        if process and process.poll() is None:
            process.terminate()
            process.wait()
