import base64
import json
import threading
from types import SimpleNamespace

import http_ece
import httpx
import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from win_gemini_cli.chat_log import ChatLog
from win_gemini_cli.remote import RemoteHub
from win_gemini_cli.web_ui import WorkspaceServer


def test_owner_push(tmp_path, monkeypatch):
    client_key = ec.generate_private_key(ec.SECP256R1())
    public = client_key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    auth = b"a" * 16
    def encoded(value):
        return base64.urlsafe_b64encode(value).decode().rstrip("=")

    sub = {"endpoint": "https://fcm.googleapis.com/fcm/send/abcdefghijk",
           "keys": {"auth": encoded(auth), "p256dh": encoded(public)}}
    sent = []
    def intercept(self, url, **kwargs):
        assert url == sub["endpoint"] and not kwargs["allow_redirects"]
        assert "authorization" in {k.lower() for k in kwargs["headers"]}
        sent.append(json.loads(http_ece.decrypt(kwargs["data"], private_key=client_key, auth_secret=auth)))
        return SimpleNamespace(status_code=201, text="", headers={})

    monkeypatch.setattr(requests.Session, "post", intercept)
    owner = "owner@example.com"
    chat = ChatLog()
    chat.add("assistant", "old answer", final=True)
    with RemoteHub(tmp_path, port=0, hostname="pc.test.ts.net", owner=owner) as hub, WorkspaceServer(tmp_path, chat=chat) as ui:
        hub.alerts.stop.set()
        hub.alerts.worker.join()
        hub.alerts.stop.clear()
        hub.rename("Studio")
        ui.share_id = "a" * 32
        item = SimpleNamespace(share_id=ui.share_id, shared_port=ui.server_port)
        for server in (hub, ui):
            threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            headers = {"X-ChatCode-Remote": "1", "Origin": hub.origin}
            with httpx.Client(base_url=hub.local_url, headers=headers, trust_env=False) as client:
                assert client.get("/push").status_code == 403
                client.headers["Tailscale-User-Login"] = owner
                key = client.get("/push").json()["key"]
                assert len(key) == 87
                invalid = dict(sub, endpoint="https://127.0.0.1/fcm/send/abcdefghijk")
                assert client.post("/push", json={"subscription":invalid, "enabled":True}).status_code == 400
                response = client.post("/push", json={"subscription":sub, "enabled":True})
                assert response.json() == {"enabled":True}, response.text
                # The title names the PC, so alerts from several PCs can be told apart.
                assert sent == [{"kind":"test", "title":"ChatCode Studio"}]
                chat.ask(options=["yes", "no"], web=True)
                chat.add("assistant", "secret", final=True)
                chat.add("notice", "private filename", alert=True)
                chat.add("assistant", "work in progress")
                hub.alerts.check(item)
                hub.alerts.check(item)
                assert sorted(sent[1:], key=lambda msg: msg["kind"]) == [
                    {"kind":kind, "session":ui.share_id, "title":"ChatCode Studio"}
                    for kind in ("approval", "attention", "finished")]
                with RemoteHub(tmp_path, port=0, hostname="pc.test.ts.net", owner=owner) as restarted:
                    assert restarted.alerts.public_key() == key
                    assert restarted.alerts.register({"subscription":sub})["enabled"]
                assert not client.post("/push", json={"subscription":sub, "enabled":False}).json()["enabled"]
                assert not hub.alerts.devices
        finally:
            hub.shutdown()
            ui.shutdown()


def test_phone_notification_opens_session(tmp_path):
    import os
    from pathlib import Path
    import pytest
    from playwright.sync_api import sync_playwright, expect

    chrome = next((Path(os.getenv("LOCALAPPDATA", "")) / "ms-playwright").glob("chromium-*/chrome-win64/chrome.exe"), None)
    if not chrome:
        pytest.skip("Needs Chromium")
    sid = "a" * 32
    with RemoteHub(tmp_path, port=0) as hub, sync_playwright() as pw:
        threading.Thread(target=hub.serve_forever, daemon=True).start()
        browser = pw.chromium.launch(executable_path=str(chrome))
        try:
            page = browser.new_page(viewport={"width":360,"height":740})
            page.set_default_timeout(5000)
            page.route("**/access", lambda r: r.fulfill(json={"owner":True}))
            page.route("**/sessions", lambda r: r.fulfill(json={"sessions":[{"id":sid,"folder":"Project"}],"projects":[]}))
            page.route("**/chat?since=*", lambda r: r.fulfill(json={"rev":0,"entries":[],"status":{}}))
            page.goto(hub.origin)
            page.evaluate("navigator.serviceWorker.ready.then(() => true)")
            worker = page.context.service_workers[0]
            target = worker.evaluate("""async sid => {
              let shown, target;
              const titles = [];
              self.registration.showNotification = async (name, options) => { titles.push(name); shown = options; };
              self.clients.openWindow = async url => { target = url; };
              for (const data of [{kind:"test"}, {kind:"approval", session:sid, title:"ChatCode Laptop"}]) {
                const push = new Event("push");
                push.data = {json: () => data};
                push.waitUntil = () => {};
                self.dispatchEvent(push);
              }
              const click = new Event("notificationclick");
              click.notification = {data:shown.data, close:() => {}};
              click.waitUntil = () => {};
              self.dispatchEvent(click);
              return [titles, shown.body, target];
            }""", sid)
            # An older hub sends no title.
            assert target == [["ChatCode", "ChatCode Laptop"], "A tool needs your approval.", "/#session=" + sid]
            page.goto(hub.origin + target[2])
            expect(page.locator("#project")).to_have_text("Project")
        finally:
            browser.close()
            hub.shutdown()
