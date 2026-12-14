"""Opt-in Chrome Web Push for the owner-only Remote hub."""
import base64
import hashlib
import http.client
import json
import logging
import re
import threading
import time

import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from py_vapid import Vapid
from pywebpush import WebPushException, webpush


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
                self.cursors.clear()
            self.devices[endpoint] = device
        return {"enabled": True}

    def send(self, device, payload):
        # The title names the PC, so alerts from several PCs' hubs can be told apart.
        payload = {**payload, "title": "ChatCode " + self.hub.pc_name()}
        with PushSession() as session:
            webpush(subscription_info=device, data=json.dumps(payload), requests_session=session,
                    vapid_private_key=self.signing_key(), vapid_claims={"sub": "https://localhost"},
                    timeout=8, ttl=300, headers={"Urgency": "high"})

    def check(self, item):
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
        events = set()
        for entry in data["entries"]:
            kind = event_kind(entry)
            if kind and (entry["time"] >= self.started or (not since and kind in ("approval", "terminal"))):
                events.add(kind)
        with self.lock:
            devices = list(self.devices.values())
        for kind in events:
            for device in devices:
                if self.stop.is_set():
                    return
                try:
                    self.send(device, {"kind": kind, "session": sid})
                except WebPushException as exc:
                    if getattr(exc.response, "status_code", None) in (404, 410):
                        self.remove(device["endpoint"])
                    else:
                        logging.warning("ChatCode push was rejected by the push service.")
                except Exception:
                    logging.warning("ChatCode push could not be delivered.")

    def run(self):
        while not self.stop.wait(4):
            if not self.devices:
                continue
            try:
                sessions = self.hub.shared()
                for sid in list(self.cursors):
                    if sid not in sessions:
                        self.cursors.pop(sid, None)
                for item in sessions.values():
                    try:
                        self.check(item)
                    except (OSError, ValueError, http.client.HTTPException):
                        continue
            except Exception:
                logging.warning("ChatCode could not check for session alerts.")
