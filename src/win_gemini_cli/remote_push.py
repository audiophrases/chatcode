"""Opt-in Chrome Web Push for the owner-only Remote hub."""
import base64
import hashlib
import http.client
import json
import logging
import re
import threading
import time
from pathlib import Path

import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from py_vapid import Vapid
from pywebpush import WebPushException, webpush

from .markdown_view import markdown_plain_text


def validate(subscription):
    if not isinstance(subscription, dict):
        raise ValueError("Missing Chrome subscription.")
    endpoint = subscription.get("endpoint")
    if not isinstance(endpoint, str) or not re.fullmatch(
            r"https://fcm\.googleapis\.com/(?:fcm/send|wp)/[A-Za-z0-9_:-]{10,2048}", endpoint):
        raise ValueError("Use Google Chrome on Android to enable alerts.")
    keys = subscription.get("keys")
    if not isinstance(keys, dict):
        raise ValueError("Missing subscription keys.")
    for name, length in (("p256dh", 65), ("auth", 16)):
        key = keys.get(name)
        if not isinstance(key, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", key):
            raise ValueError("Invalid subscription key.")
        raw = base64.urlsafe_b64decode(key + "===")
        if len(raw) != length:
            raise ValueError("Invalid subscription key length.")
        if name == "p256dh":
            ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), raw)
    return {"endpoint": endpoint, "keys": {k: keys[k] for k in ("auth", "p256dh")}}


def event_kind(entry):
    role = entry["role"]
    if role == "approval" and entry.get("state") == "waiting":
        return "approval" if entry.get("web") and not entry.get("high_danger") else "terminal"
    if role == "assistant" and entry.get("final"):
        return "finished"
    if role == "notice" and entry.get("alert"):
        return "attention"
    return None


# An alert's text: Android shows about two lines of it, and the rest once the alert is expanded.
BODY_LIMIT = 240
# The checks in a row that must miss a session before the phone hears that it ended, so that one unreadable
# registry file does not end it.
ENDED_AFTER_MISSES = 2


def brief(text, limit=BODY_LIMIT):
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def alert_body(kind, entry):
    """What an alert says, from the entry it is about: the tool that waits, the answer's start or the notice."""
    if kind in ("approval", "terminal"):
        tool = brief(entry.get("tool"), 60)
        if not tool:
            return ""
        args = brief(entry.get("args"), 100)
        where = "needs your approval" if kind == "approval" else "needs approval at the PC"
        return f"{tool} {where}" + (f": {args}" if args else ".")
    text = str(entry.get("text") or "")
    if entry.get("html"):
        text = markdown_plain_text(text)
    # Keep meaningful line breaks in answer previews; tool arguments still use brief().
    text = "\n".join(line.rstrip() for line in text.splitlines()).strip()
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text if len(text) <= BODY_LIMIT else text[:BODY_LIMIT - 1].rstrip() + "…"


def alert_controls(wanted, controls):
    """Up to two buttons for an alert, [action, label], from the controls it suggests that the session offers now."""
    from .remote import ALERT_CONTROLS
    return [[action, controls[action]] for action in dict.fromkeys(wanted)
            if action in ALERT_CONTROLS and action in controls][:2]


class PushSession(requests.Session):
    def post(self, url, **kwargs):
        return super().post(url, allow_redirects=False, **kwargs)


class PushAlerts:
    def __init__(self, hub):
        self.hub = hub
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.started = time.time()
        self.cursors = {}
        self.folders = {}  # each checked session's folder name, for its alerts, and for one that ends
        self.stalled = {}  # the sessions whose chat page the phone has heard stalled
        self.missing = {}  # the checks in a row that missed each session
        account = hashlib.sha256(hub.owner.encode()).hexdigest()[:24]
        self.folder = hub.data / "push" / account
        self.devices = {}
        self.key = None
        for file in self.folder.glob("*.json"):
            try:
                device = validate(json.loads(file.read_text("utf8")))
                self.devices[device["endpoint"]] = device
            except (OSError, ValueError):
                continue
        self.worker = threading.Thread(target=self.run, name="chatcode-push", daemon=True)
        self.worker.start()

    def signing_key(self):
        with self.lock:
            if self.key is None:
                self.folder.mkdir(parents=True, exist_ok=True)
                self.key = Vapid.from_file(str(self.folder / "private.pem"))
            return self.key

    def public_key(self):
        public = self.signing_key().public_key.public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        return base64.urlsafe_b64encode(public).decode().rstrip("=")

    def file(self, endpoint):
        return self.folder / (hashlib.sha256(endpoint.encode()).hexdigest() + ".json")

    def remove(self, endpoint):
        with self.lock:
            self.file(endpoint).unlink(missing_ok=True)
            self.devices.pop(endpoint, None)

    def register(self, body):
        device = validate(body.get("subscription"))
        endpoint = device["endpoint"]
        if body.get("enabled") is False:
            self.remove(endpoint)
            return {"enabled": False}
        if body.get("enabled") is not True:
            with self.lock:
                return {"enabled": self.devices.get(endpoint) == device}
        try:
            self.send(device, {"kind": "test"})
        except Exception as exc:
            raise ValueError("Test push failed. Check the PC connection and try again.") from exc
        with self.lock:
            path = self.file(endpoint)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(device), encoding="utf8")
            tmp.replace(path)
            if not self.devices:
                self.started = time.time()
                for seen in (self.cursors, self.folders, self.stalled, self.missing):
                    seen.clear()
            self.devices[endpoint] = device
        return {"enabled": True}

    def send(self, device, payload):
        # The title names the PC, so alerts from several PCs' hubs can be told apart, and the session's folder, so
        # alerts from several sessions can.
        payload = dict(payload)
        folder = payload.pop("folder", "")
        payload["title"] = "ChatCode " + self.hub.pc_name() + (f" · {folder}" if folder else "")
        with PushSession() as session:
            webpush(subscription_info=device, data=json.dumps(payload), requests_session=session,
                    vapid_private_key=self.signing_key(), vapid_claims={"sub": "https://localhost"},
                    timeout=8, ttl=300, headers={"Urgency": "high"})

    def broadcast(self, alerts):
        """Send each alert, {"kind", "session", "folder", "body", "actions"}, to every device with alerts on."""
        with self.lock:
            devices = list(self.devices.values())
        for alert in alerts:
            payload = {key: value for key, value in alert.items() if value}
            for device in devices:
                if self.stop.is_set():
                    return
                try:
                    self.send(device, payload)
                except WebPushException as exc:
                    if getattr(exc.response, "status_code", None) in (404, 410):
                        self.remove(device["endpoint"])
                    else:
                        logging.warning("ChatCode push was rejected by the push service.")
                except Exception:
                    logging.warning("ChatCode push could not be delivered.")

    def check(self, item):
        from .remote import available_controls
        sid = item.share_id
        since = self.cursors.get(sid, 0)
        conn = http.client.HTTPConnection("127.0.0.1", item.shared_port, timeout=3)
        try:
            conn.request("GET", f"/api/chat?since={since}", headers={"X-ChatCode-Session": sid})
            reply = conn.getresponse()
            if reply.status != 200:
                return
            data = json.loads(reply.read())
        finally:
            conn.close()
        self.cursors[sid] = data["rev"]
        folder = Path(getattr(item, "folder", "") or "").name
        self.folders[sid] = folder
        status = data.get("status") if isinstance(data.get("status"), dict) else {}
        controls = available_controls(status)
        latest = {}  # the newest entry of each kind: one alert says it, as Android shows one alert per kind anyway
        for entry in data["entries"]:
            kind = event_kind(entry)
            if kind and (entry["time"] >= self.started or (not since and kind in ("approval", "terminal"))):
                latest[kind] = entry
        alerts = []
        for kind, entry in latest.items():
            wanted = entry.get("actions") if kind == "attention" and isinstance(entry.get("actions"), list) else []
            alerts.append({"kind": kind, "session": sid, "folder": folder, "body": alert_body(kind, entry),
                           "actions": alert_controls(wanted, controls)})
        # The chat page stopped saying what it shows, while this session waits for its answer: the watch may have
        # died with a reload, and nothing else would tell anyone. Said once for each stall.
        waiting = status.get("waiting") if isinstance(status.get("waiting"), dict) else {}
        stalled = bool(waiting.get("stalled"))
        if stalled and not self.stalled.get(sid):
            alerts.append({"kind": "stalled", "session": sid, "folder": folder, "body": brief(waiting.get("text")),
                           "actions": alert_controls(("reload_chat", "finish"), controls)})
        self.stalled[sid] = stalled
        self.broadcast(alerts)

    def ended(self, sessions):
        """Tell the phone about sessions gone from this PC's registry, closed or crashed, after missing them twice."""
        alerts = []
        for sid in list(self.cursors):
            if sid in sessions:
                self.missing.pop(sid, None)
                continue
            self.missing[sid] = self.missing.get(sid, 0) + 1
            if self.missing[sid] < ENDED_AFTER_MISSES:
                continue
            self.cursors.pop(sid, None)
            self.missing.pop(sid, None)
            self.stalled.pop(sid, None)
            folder = self.folders.pop(sid, "")
            # Its id opens the app, which says that the session has ended.
            alerts.append({"kind": "ended", "session": sid, "folder": folder,
                           "body": f"The session in {folder} has ended." if folder else "A session has ended."})
        self.broadcast(alerts)

    def run(self):
        while not self.stop.wait(4):
            if not self.devices:
                continue
            try:
                sessions = self.hub.shared()
                self.ended(sessions)
                for item in sessions.values():
                    try:
                        self.check(item)
                    except (OSError, ValueError, http.client.HTTPException):
                        continue
            except Exception:
                logging.warning("ChatCode could not check for session alerts.")
