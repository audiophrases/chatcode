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


def test_notification_preview_formatting():
    from win_gemini_cli.remote_push import alert_body, BODY_LIMIT
    from win_gemini_cli.markdown_view import markdown_html

    def preview(text):
        return alert_body("finished", {"text": text, "html": markdown_html(text)})

    assert preview("## Done ✅\n\n**Changes:**\n\n- Updated `remote_push.py`\n- All tests passed") == (
        "Done ✅\n\nChanges:\n• Updated remote_push.py\n• All tests passed")
    assert preview("3. First\n4. Second") == "3. First\n4. Second"
    assert preview("[Open project](https://example.com)") == "Open project (https://example.com)"
    assert preview("**" + "x" * 300 + "**") == "x" * (BODY_LIMIT - 1) + "…"
    assert alert_body("finished", {"text": "Literal **text**\nNext line"}) == "Literal **text**\nNext line"
    assert alert_body("approval", {"tool": "shell", "args": "Get-ChildItem   C:\\Users"}) == (
        "shell needs your approval: Get-ChildItem C:\\Users")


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
        item = SimpleNamespace(share_id=ui.share_id, shared_port=ui.server_port, folder=str(tmp_path / "GuitarDrop"))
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
                # Each alert names the session's folder and says what happened.
                title = "ChatCode Studio · GuitarDrop"
                assert sorted(sent[1:], key=lambda msg: msg["kind"]) == [
                    {"kind":"approval", "session":ui.share_id, "title":title},
                    {"kind":"attention", "session":ui.share_id, "title":title, "body":"private filename"},
                    {"kind":"finished", "session":ui.share_id, "title":title, "body":"secret"}]
                with RemoteHub(tmp_path, port=0, hostname="pc.test.ts.net", owner=owner) as restarted:
                    assert restarted.alerts.public_key() == key
                    assert restarted.alerts.register({"subscription":sub})["enabled"]
                assert not client.post("/push", json={"subscription":sub, "enabled":False}).json()["enabled"]
                assert not hub.alerts.devices
        finally:
            hub.shutdown()
            ui.shutdown()


def test_alerts_say_what_happened_offer_controls_and_follow_a_session_to_its_end(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr("win_gemini_cli.remote_push.PushAlerts.send", lambda self, device, payload: sent.append(payload))
    chat = ChatLog()
    chat.known_actions = frozenset({"show_chat", "resend", "retrieve", "reload_chat", "run_held"})
    chat.describe = lambda: {"actions": [["show_chat"], ["resend"], ["retrieve"], ["run_held"]]}
    with RemoteHub(tmp_path, port=0, hostname="pc.test.ts.net", owner="owner@example.com") as hub, \
            WorkspaceServer(tmp_path, chat=chat) as ui:
        hub.alerts.stop.set()
        hub.alerts.worker.join()
        hub.alerts.stop.clear()
        hub.alerts.devices = {"phone": {"endpoint": "phone"}}
        ui.share_id = "b" * 32
        item = SimpleNamespace(share_id=ui.share_id, shared_port=ui.server_port, folder=str(tmp_path / "Communicator"))
        threading.Thread(target=ui.serve_forever, daemon=True).start()
        try:
            sid = ui.share_id
            hub.alerts.check(item)
            assert sent == []
            # An urgent notice offers the controls it suggests that the session offers, up to two, but never one that
            # runs tool calls or only works at the PC.
            chat.add("notice", "The last message is still unsent in ChatGPT's message box.",
                     actions=["show_chat", "run_held", "resend", "retrieve", "reload_chat"], alert=True)
            chat.ask(options=["yes", "no"], web=True, tool="win_powershell", args="Get-ChildItem   C:\\Users")
            chat.add("assistant", "All batches are now complete! " + "word " * 100, final=True)
            hub.alerts.check(item)
            alerts = {alert["kind"]: alert for alert in sent}
            assert alerts["attention"] == {
                "kind": "attention", "session": sid, "folder": "Communicator",
                "body": "The last message is still unsent in ChatGPT's message box.",
                "actions": [["resend", "Resend last message"], ["retrieve", "Retrieve answer"]]}
            assert alerts["approval"]["body"] == "win_powershell needs your approval: Get-ChildItem C:\\Users"
            body = alerts["finished"]["body"]
            assert len(body) == 240 and body.startswith("All batches are now complete! word") and body.endswith("…")

            # The chat page stopped reporting while the answer is awaited: said once for each stall.
            sent.clear()
            waiting = {"text": "ChatGPT's page stopped reporting 200 s ago: it may have reloaded.", "can_finish": True,
                       "stalled": True}
            chat.describe = lambda: {"actions": [["reload_chat"]], "waiting": waiting}
            hub.alerts.check(item)
            hub.alerts.check(item)
            assert sent == [{"kind": "stalled", "session": sid, "folder": "Communicator", "body": waiting["text"],
                             "actions": [["reload_chat", "Reload chat on PC"], ["finish", "Finish answer now"]]}]
            waiting["stalled"] = False
            hub.alerts.check(item)
            waiting["stalled"] = True
            hub.alerts.check(item)
            assert [alert["kind"] for alert in sent] == ["stalled", "stalled"]

            # The session leaves the registry: after two checks that miss it, the phone hears that it ended, once.
            sent.clear()
            hub.alerts.ended({sid: item})
            hub.alerts.ended({})
            assert sent == []
            hub.alerts.ended({})
            hub.alerts.ended({})
            assert sent == [{"kind": "ended", "session": sid, "folder": "Communicator",
                             "body": "The session in Communicator has ended."}]
        finally:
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

            # An alert's buttons ask the PC for a control at once; the answer replaces the alert.
            alert, requests, answers = worker.evaluate("""async sid => {
              const shown = [], requests = [];
              let reply = {status: 200, body: {ok: true}};
              self.registration.showNotification = async (name, options) => { shown.push([name, options]); };
              self.fetch = async (url, init) => {
                requests.push([url, init.method, init.headers["X-ChatCode-Remote"], init.body]);
                return new Response(JSON.stringify(reply.body), {status: reply.status});
              };
              const push = new Event("push");
              push.data = {json: () => ({kind: "attention", session: sid, title: "ChatCode Laptop · Communicator",
                body: "The last message is still unsent.", actions: [["run_held", "Run held tool calls"],
                ["resend", "Resend last message"], ["retrieve", "Retrieve answer"], ["finish", "Finish answer now"]]})};
              push.waitUntil = () => {};
              self.dispatchEvent(push);
              const alert = shown[0][1];
              const tap = async action => {
                let done;
                const click = new Event("notificationclick");
                click.action = action;
                click.notification = {data: alert.data, tag: alert.tag, close: () => {}};
                click.waitUntil = promise => { done = promise; };
                self.dispatchEvent(click);
                await done;
              };
              await tap("resend");
              reply = {status: 409, body: {error: "Control no longer available. Check the session."}};
              await tap("retrieve");
              await tap("run_held");  // not one of the alert's buttons: it opens the session instead
              return [{body: alert.body, actions: alert.actions, tag: alert.tag}, requests,
                      shown.slice(1).map(([name, options]) => [name, options.body, options.tag])];
            }""", sid)
            assert alert == {"body": "The last message is still unsent.", "tag": "attention-" + sid,
                             "actions": [{"action": "resend", "title": "Resend last message"},
                                         {"action": "retrieve", "title": "Retrieve answer"}]}
            assert requests == [[f"/session/{sid}/control", "POST", "1", json.dumps({"action": action}, separators=(",", ":"))]
                                for action in ("resend", "retrieve")]
            title = "ChatCode Laptop · Communicator"
            assert answers == [[title, "Resend last message requested. Tap to follow the session.", "attention-" + sid],
                               [title, "Control no longer available. Check the session.", "attention-" + sid]]
            page.goto(hub.origin + target[2])
            expect(page.locator("#project")).to_have_text("Project")
        finally:
            browser.close()
            hub.shutdown()
