"""Mobile chat hub. Only the local session registry supplies upstream addresses."""
from __future__ import annotations

import http.client
from http.server import ThreadingHTTPServer
import json
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from . import remote_projects
from .sessions import SessionRegistry
from .chat_log import MAX_IMAGES
from .markdown_view import markdown_html
from .chat_log import MAX_TEXT, answer_visuals
from .web_ui import ASSETS, MESSAGE_BYTES, WorkspaceRequest
from .workspace import UPLOAD_BYTES

GIT_ACTIONS = {
    "stage": ("path",), "unstage": ("path",), "stage_all": (), "unstage_all": (),
    "fetch": (), "pull": ("branch",), "push": ("branch", "head", "target"),
    "commit": ("message", "indexVersion"), "switch": ("branch",), "create_branch": ("branch",),
}

REMOTE_CONTROLS = {
    "pause": "Pause autopilot", "resume": "Resume autopilot",
    "open_browser": "Reopen browser on PC", "show_chat": "Open chat on PC", "reload_chat": "Reload chat on PC",
    "resume_last": "Continue last chat", "retrieve": "Retrieve answer",
    "resend": "Resend last message", "new_chat": "Start a new chat",
    "finish": "Finish answer now", "remind_tools": "Remind AI about its tools",
    "run_held": "Run held tool calls", "run_again": "Run repeated tool calls again",
    "retag": "Ask chat to use this session's tag", "link_held": "Link that chat and run held calls",
}

# Controls an alert on the phone can offer as buttons, without opening the app: each asks the relay to look again or
# send again, as the alert's notice suggests. Running held tool calls, which the app asks to confirm, is not among them.
ALERT_CONTROLS = ("retrieve", "resend", "reload_chat", "finish", "resume", "open_browser")


def available_controls(status):
    offered = {row[0] for row in status.get("actions", []) if row}
    if (status.get("waiting") or {}).get("can_finish"):
        offered.add("finish")
    return {key: label for key, label in REMOTE_CONTROLS.items() if key in offered}


FILES = {"/answer.js": ("answer.js", "text/javascript"), "/answer.css": ("answer.css", "text/css"),
         "/git.js": ("git.js", "text/javascript"), "/": ("remote.html", "text/html; charset=utf-8"), "/remote.js": ("remote.js", "text/javascript"),
         "/remote.css": ("remote.css", "text/css"),
         "/sw.js": ("sw.js", "text/javascript"), "/192.png": ("192.png", "image/png"), "/512.png": ("512.png", "image/png")}

NAME_FILE = "remote-name.json"
NAME_LIMIT = 24


def default_pc_name(host=None):
    """Windows names a new PC DESKTOP-XXXXXXX or LAPTOP-XXXXXXXX; those become Desktop or Laptop."""
    host = host if host is not None else socket.gethostname()
    match = re.fullmatch(r"(desktop|laptop)-[a-z0-9]{5,10}", host, re.IGNORECASE)
    return match[1].capitalize() if match else host[:NAME_LIMIT] or "PC"


def clean_pc_name(value):
    name = " ".join(value.split()) if isinstance(value, str) else ""
    if not name or len(name) > NAME_LIMIT or not name.isprintable():
        raise ValueError(f"Name this PC with 1 to {NAME_LIMIT} characters.")
    return name


class RemoteHub(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, data: Path, port=17357, hostname="", owner=""):
        if owner and not hostname:
            raise ValueError("Account access requires Tailscale Serve.")
        self.owner = owner
        self.data = data
        self.launching = set()
        self.legacy = {}
        self.registry = SessionRegistry(data / "sessions")
        self.lock = threading.Lock()
        self.code = secrets.token_hex(8)
        self.deadline = time.monotonic() + 600
        self.token = ""
        super().__init__(("127.0.0.1", port), RemoteRequest)
        self.authority = f"127.0.0.1:{self.server_port}"
        self.local_url = "http://" + self.authority
        self.origin = f"https://{hostname}:8443" if hostname else self.local_url

        self.alerts = None
        if owner:
            from .remote_push import PushAlerts
            self.alerts = PushAlerts(self)

    def server_close(self):
        if self.alerts:
            self.alerts.stop.set()
        super().server_close()

    def pc_name(self):
        # Each PC's phone app, page and alerts carry its name, so apps for several PCs can be told apart.
        try:
            return clean_pc_name(json.loads((self.data / NAME_FILE).read_text("utf8"))["name"])
        except (OSError, ValueError, KeyError, TypeError):
            return default_pc_name()

    def rename(self, value):
        name = clean_pc_name(value)
        path = self.data / NAME_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock:
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"name": name}), encoding="utf8")
            tmp.replace(path)
        return name

    def manifest(self):
        manifest = json.loads((ASSETS / "remote" / "manifest.webmanifest").read_text("utf8"))
        name = self.pc_name()
        # Launchers cut home-screen labels at about 12 characters, which would leave "ChatCode…" on every
        # PC's app. The label shows the PC's name alone beside the ChatCode icon.
        manifest.update(name="ChatCode " + name, short_name=name)
        return manifest

    def shared(self):
        found = {}
        for item in self.registry.others():
            if item.legacy:
                key = (item.pid, item.tag, item.folder, item.bridge_port)
                if key not in self.legacy:
                    legacy = remote_projects.legacy_session(item)
                    if not legacy:
                        continue
                    self.legacy[key] = legacy
                    remote_projects.remember(self.data, Path(item.folder))
                item = self.legacy[key]
            if (re.fullmatch("[a-f0-9]{32}", item.share_id) and type(item.shared_port) is int
                    and 0 < item.shared_port <= 65535 and item.shared_port != self.server_port):
                found[item.share_id] = item
        return found

    def start_project(self, key, path=None):
        if path is not None:
            folder = remote_projects.local_folder(path)
            key = remote_projects.project_id(folder)
        else:
            folder = remote_projects.projects(self.data).get(key) if isinstance(key, str) else None
        if folder is None:
            raise ValueError("Choose an available project on this PC.")
        with self.lock:
            if key in self.launching:
                raise ValueError("This project is already starting.")
            self.launching.add(key)
        try:
            launch_id = secrets.token_hex(16)
            child = remote_projects.launch(folder, launch_id)
            until = time.monotonic() + 15
            while time.monotonic() < until:
                for item in self.shared().values():
                    if item.share_id == launch_id and Path(item.folder) == folder:
                        return item
                if child.poll() is not None:
                    raise ValueError("The relay closed during startup. Check the PC.")
                time.sleep(0.2)
            raise ValueError("Startup is taking longer than expected. Check Sessions before trying again.")
        finally:
            with self.lock:
                self.launching.discard(key)


def session_card(item):
    return {"id": item.share_id, "folder": Path(item.folder).name or item.folder, "tag": item.tag,
            "connected": bool(item.browser_id)}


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
            if not write and url.path == "/manifest.webmanifest":
                # Chrome fetches the manifest without the page's headers; it holds only the PC's name.
                return self.respond(200, json.dumps(hub.manifest()).encode(), "application/manifest+json")
            if hub.owner:
                # Serve removes client-supplied identity headers and supplies the signed-in user.
                if (self.headers.get_all("Tailscale-User-Login") != [hub.owner]
                        or self.headers.get("X-ChatCode-Remote") != "1"):
                    return self.refuse("Connect through Tailscale using the PC owner's account.")
                if not write and url.path == "/access":
                    return self.respond(200, {"owner": True, "pc": hub.pc_name()})
                if url.path in ("/pair", "/disconnect"):
                    return self.refuse("This hub uses Tailscale account access.")
            elif not write and url.path == "/access":
                return self.respond(200, {"owner": False, "pc": hub.pc_name()})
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
            if not hub.owner and (not hub.token or time.monotonic() >= hub.deadline or not secrets.compare_digest(
                    auth.encode(), ("Bearer " + hub.token).encode())):
                return self.refuse("Pair this device with the PC.")
            if hub.alerts and url.path == "/push":
                if not write:
                    return self.respond(200, {"key": hub.alerts.public_key()})
                body = self.read_object(8192)
                if body is None:
                    return
                return self.respond(200, hub.alerts.register(body))
            if write and url.path == "/disconnect":
                if self.read_object(1024) is None:
                    return
                hub.token = ""
                return self.respond(200, {"ok": True})
            if write and url.path == "/name":
                body = self.read_object(1024)
                if body is None:
                    return
                return self.respond(200, {"pc": hub.rename(body.get("name"))})
            if write and url.path == "/folders":
                body = self.read_object(131072)
                if body is None:
                    return
                return self.respond(200, remote_projects.browse(body.get("path", "")))
            shared = hub.shared()
            if not write and url.path == "/sessions":
                return self.respond(200, {
                    "sessions": [session_card(item) for item in shared.values()],
                    "projects": [{"id": key, "folder": folder.name or str(folder), "parent": folder.parent.name}
                                 for key, folder in remote_projects.projects(hub.data).items()],
                })
            if write and url.path == "/start":
                body = self.read_object(131072)
                if body is None:
                    return
                return self.respond(200, session_card(hub.start_project(body.get("project"), body.get("folder"))))
            match = re.fullmatch(r"/session/([a-f0-9]{32})/(chat|approval|control|upload|git|diff)", url.path)
            if (not match or match[1] not in shared or (not write and match[2] not in ("chat", "git", "diff"))
                    or (write and match[2] == "diff")):
                return self.respond(404, {"error": "Session unavailable. Return to Sessions."})
            session = shared[match[1]]
            path = "/api/chat"
            payload = None
            upload = match[2] == "upload"
            git_request = match[2] in ("git", "diff")
            if match[2] == "diff":
                query = parse_qs(url.query)
                path = "/api/diff?" + urlencode({k: query.get(k, [""])[0] for k in ("scope", "path")})
            elif match[2] == "git" and not write:
                path = "/api/state"
            elif upload:
                name = parse_qs(url.query).get("name", [""])[0]
                path = "/api/upload?" + urlencode({"name": name})
                payload = self.read_body(UPLOAD_BYTES)
                if payload is None:
                    return
            elif write:
                body = self.read_object(MESSAGE_BYTES) if match[2] == "chat" else self.read_object()
                if body is None:
                    return
                if match[2] == "git":
                    action = body.get("action")
                    if not isinstance(action, str) or action not in GIT_ACTIONS:
                        raise ValueError("Unknown Remote Git action.")
                    path = "/api/action"
                    payload = {key: body.get(key) for key in ("action", *GIT_ACTIONS[action])}
                elif match[2] == "control":
                    action = body.get("action")
                    if not isinstance(action, str) or action not in REMOTE_CONTROLS:
                        raise ValueError("Unknown session control.")
                    path += "/finish" if action == "finish" else "/action"
                    payload = {"action": action}
                elif match[2] == "approval":
                    if body.get("decision") not in ("yes", "no") or type(body.get("id")) is not int:
                        raise ValueError("Choose Allow once or Deny.")
                    path += "/approval"
                    payload = {"id": body["id"], "decision": body["decision"]}
                else:
                    images = body.get("images", [])
                    if not isinstance(images, list) or len(images) > MAX_IMAGES:
                        raise ValueError(f"Attach at most {MAX_IMAGES} images.")
                    payload = {"text": body.get("text", ""), "images": images}
            else:
                since = max(0, int(parse_qs(url.query).get("since", ["0"])[0]))
                path += f"?since={since}"
            timeout = 45 if upload or (write and match[2] == "chat") else 5
            upstream = http.client.HTTPConnection("127.0.0.1", session.shared_port, timeout=200 if git_request else timeout)
            try:
                headers = {"Origin": f"http://127.0.0.1:{session.shared_port}", "X-Workspace-Request": "1",
                           "X-ChatCode-Session": session.share_id, "Content-Type": "application/json"}
                if match[2] == "control":
                    # Older workspaces accept every known action, even when it is unavailable.
                    upstream.request("GET", "/api/chat?since=2147483647", headers=headers)
                    check = upstream.getresponse()
                    snapshot = json.loads(check.read())
                    if check.status != 200 or action not in available_controls(snapshot.get("status", {})):
                        return self.respond(409, {"error": "Control no longer available. Check the session."})
                if upload:
                    headers["Content-Type"] = "application/octet-stream"
                elif write:
                    payload = json.dumps(payload, ensure_ascii=False).encode()
                upstream.request("POST" if write else "GET", path, payload, headers)
                reply = upstream.getresponse()
                result = json.loads(reply.read())
                if not write and match[2] == "git":
                    result.pop("root", None)
                if not write and match[2] == "chat" and reply.status == 200:
                    for entry in result["entries"]:
                        # Never trust HTML supplied by a workspace on the remote hub's origin.
                        formatted = entry.pop("html", None) is not None
                        if entry.get("role") == "assistant":
                            if formatted:
                                entry["html"] = markdown_html(entry["text"][:MAX_TEXT])
                            if "visuals" in entry:
                                entry["visuals"] = answer_visuals(entry)
                        if entry.get("role") != "user":
                            entry.pop("images", None)
                    status = result.get("status", {})
                    result["status"] = {key: status.get(key) for key in ("mode", "target_name", "waiting", "label")}
                    waiting = status.get("waiting") or {}
                    waiting.pop("draft_html", None)
                    if isinstance(md := waiting.pop("draft_markdown", None), str):
                        waiting["draft_html"] = markdown_html(md[:MAX_TEXT])
                    if "visuals" in waiting:
                        waiting["visuals"] = answer_visuals(waiting)
                    result["status"]["controls"] = available_controls(status)
                self.respond(409 if reply.status == 403 else reply.status, result)
            finally:
                upstream.close()
        except ValueError as exc:
            self.respond(400, {"error": str(exc)})
        except (OSError, http.client.HTTPException):
            self.respond(503, {"error": "Cannot reach this workspace. Check the PC."})


def tailscale_account():
    """Resolve the current desktop identity before serving any requests."""
    exe = shutil.which("tailscale") or r"C:\Program Files\Tailscale\tailscale.exe"
    status = json.loads(subprocess.check_output(
        [exe, "status", "--json"], timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)))
    hostname = status["Self"]["DNSName"].rstrip(".")
    if status["BackendState"] != "Running" or not re.fullmatch(r"[a-z0-9.-]+\.ts\.net", hostname):
        raise ValueError("Sign in to Tailscale and enable MagicDNS first.")
    return exe, hostname, status


def run_hub(data: Path, tailscale: bool, owner_access=False, *, stop=None, notify=print) -> int:
    process = None
    try:
        hostname = owner = ""
        if tailscale:
            exe, hostname, status = tailscale_account()
            if owner_access:
                owner = status["User"][str(status["Self"]["UserID"])]["LoginName"]
                if not isinstance(owner, str) or not owner:
                    raise ValueError("The signed-in Tailscale account could not be verified.")
        elif owner_access:
            raise ValueError("Owner access requires Tailscale.")
        with RemoteHub(data, hostname=hostname, owner=owner) as hub:
            if tailscale:
                process = subprocess.Popen(
                    [exe, "serve", "--https=8443", hub.local_url],
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if stop is not None else 0,
                )
            access = "Access limited to your Tailscale account." if owner else f"One-time pairing code (10 minutes): {hub.code}"
            notify(f"ChatCode Remote   {hub.origin}\n{access}\nStart or join a session from your phone. Ctrl+C stops the hub.", flush=True)
            hub.timeout = 0.5
            while process is None or process.poll() is None:
                if stop is not None and stop.is_set():
                    return 0
                hub.handle_request()
            notify("Tailscale Serve stopped. Check the output above.")
            return 1
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        notify(f"Cannot start ChatCode Remote: {exc}")
        return 1
    finally:
        if process and process.poll() is None:
            process.terminate()
            process.wait()
