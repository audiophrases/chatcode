import os
import threading
from pathlib import Path

import httpx
import pytest

from win_gemini_cli.chat_log import ChatLog
from win_gemini_cli.remote import RemoteHub
from win_gemini_cli.sessions import SessionRegistry
from win_gemini_cli.web_ui import WorkspaceServer


@pytest.fixture
def shared(tmp_path):
    registry = SessionRegistry(tmp_path / "sessions")
    registry.register(tmp_path / "GuitarDrop")
    chat = ChatLog()
    with WorkspaceServer(tmp_path, chat=chat) as ui, RemoteHub(tmp_path, port=0) as hub:
        ui.share_id = "a" * 32
        for server in (ui, hub):
            threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield hub, registry, ui, chat
        finally:
            registry.close()
            hub.shutdown()
            ui.shutdown()


def test_remote_boundaries(shared):
    hub, registry, ui, chat = shared
    with httpx.Client(base_url=hub.origin, headers={"Origin": hub.origin}, trust_env=False) as c:
        assert c.get("/sessions").status_code == 403
        code = hub.code
        assert c.post("/pair", json={"code": code}, headers={"Origin": "https://example.com"}).status_code == 403
        assert c.post("/pair", json={"code": "wrong"}).status_code == 403
        token = c.post("/pair", json={"code": code}).json()["token"]
        assert c.post("/pair", json={"code": code}).status_code == 403
        c.headers["Authorization"] = "Bearer " + token
        assert c.get("/sessions").json()["sessions"] == []
        registry.update(shared_port=ui.server_port, share_id=ui.share_id)
        assert c.get("/sessions").json()["sessions"][0]["folder"] == "GuitarDrop"
        route = f"/session/{ui.share_id}/"
        assert c.post(route + "action", json={}).status_code == 404
        assert c.post(route + "chat", json={"text": "test"}).is_success
        assert chat.take()[0][1] == "test"
        assert c.get(route + "chat?since=1").json()["entries"] == []
        entry = chat.ask(options=["no"], web=True, high_danger=True)
        for option in ("always", "yes", "batch"):
            assert c.post(route + "approval", json={"id": entry, "decision": option}).status_code == 400
        assert c.post(route + "approval", json={"id": entry, "decision": "no"}).is_success
        assert chat.answer_for(entry) == "no"
        ui.share_id = ""
        assert c.post(route + "chat", json={"text": "stale"}).status_code == 409
        assert not chat.take()
        assert c.post("/disconnect", json={}).is_success
        assert c.get("/sessions").status_code == 403


def test_mobile_pair_chat_and_approval(shared):
    from playwright.sync_api import sync_playwright
    chrome = next((Path(os.getenv("LOCALAPPDATA", "")) / "ms-playwright").glob("chromium-*/chrome-win64/chrome.exe"), None)
    if not chrome:
        pytest.skip("Needs Chromium")
    hub, registry, ui, chat = shared
    registry.update(shared_port=ui.server_port, share_id=ui.share_id)
    entry = chat.ask(options=["yes", "no"], web=True, tool="fs_edit", args="example.py")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=str(chrome))
        page = browser.new_page(viewport={"width": 360, "height": 740}, has_touch=True, is_mobile=True)
        page.set_default_timeout(5000)
        page.goto(hub.origin)
        page.fill("#code", hub.code)
        page.click("#pair button")
        page.click(".card")
        page.get_by_text("Allow once").click()
        page.get_by_text("Answered").wait_for()
        assert chat.answer_for(entry) == "yes"
        page.fill("#draft", "Check my changes")
        page.click("#send")
        page.locator("article.user").wait_for()
        assert chat.take()[0][1] == "Check my changes"
        assert page.evaluate("document.body.scrollWidth") == 360
        page.reload()
        page.wait_for_selector(".card")
        assert page.evaluate("navigator.serviceWorker.ready.then(r => !!r.active)")
        browser.close()


def test_real_relay_share_flag_and_shutdown(tmp_path, monkeypatch):
    from win_gemini_cli import cli

    data = tmp_path / "data"
    monkeypatch.setenv("WIN_GEMINI_DATA_DIR", str(data))
    with RemoteHub(data, port=0) as hub:
        def check(_):
            shared = hub.shared()
            assert len(shared) == 1
            item = next(iter(shared.values()))
            assert item.shared_port and item.share_id
            return "q"

        monkeypatch.setattr("builtins.input", check)
        assert cli.main(["--manual", "--no-bridge", "--no-clipboard-init", "--share",
                         "--no-open", "--cwd", str(tmp_path)]) == 0
        assert not hub.shared()


def test_private_https_origin_and_expiry(tmp_path):
    with RemoteHub(tmp_path, port=0, hostname="desktop.example.ts.net") as hub:
        threading.Thread(target=hub.serve_forever, daemon=True).start()
        try:
            headers = {"Host": "desktop.example.ts.net:8443", "Origin": hub.origin}
            with httpx.Client(base_url=hub.local_url, headers=headers, trust_env=False) as c:
                assert c.get("/").status_code == 200
                assert c.get("/manifest.webmanifest").json()["display"] == "standalone"
                assert c.get("/sessions", headers={"Host": "example.com"}).status_code == 403
                token = c.post("/pair", json={"code": hub.code}).json()["token"]
                c.headers["Authorization"] = "Bearer " + token
                assert c.get("/sessions").is_success
                hub.deadline = 0
                assert c.get("/sessions").status_code == 403
        finally:
            hub.shutdown()


def test_session_switch_isolates_messages(shared, tmp_path):
    hub, first, ui, chat = shared
    first.update(shared_port=ui.server_port, share_id=ui.share_id)
    second = SessionRegistry(tmp_path / "sessions")
    other = ChatLog()
    with WorkspaceServer(tmp_path, chat=other) as another:
        another.share_id = "b" * 32
        second.register(tmp_path / "second")
        second.update(shared_port=another.server_port, share_id=another.share_id)
        threading.Thread(target=another.serve_forever, daemon=True).start()
        try:
            with httpx.Client(base_url=hub.origin, headers={"Origin": hub.origin}, trust_env=False) as c:
                token = c.post("/pair", json={"code": hub.code}).json()["token"]
                c.headers["Authorization"] = "Bearer " + token
                assert len(c.get("/sessions").json()["sessions"]) == 2
                assert c.post(f"/session/{another.share_id}/chat", json={"text": "second only"}).is_success
                assert other.take()[0][1] == "second only" and not chat.take()
                second.close()
                assert c.get(f"/session/{another.share_id}/chat").status_code == 404
        finally:
            another.shutdown()
            second.close()
