import io
import os
import subprocess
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
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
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
        assert "root" not in c.get(route + "git").json()
        assert c.post(route + "git", json={"action": "discard"}).status_code == 400
        assert c.post(route + "git", json={"action": "commit", "message": "stale", "indexVersion": "bad"}).status_code == 400
        assert c.post(route + "diff", json={}).status_code == 404
        assert c.post(route + "action", json={}).status_code == 404
        chat.known_actions = frozenset({"clipboard", "pause", "resume"})
        chat.describe = lambda: {"actions": [["pause"], ["clipboard"]], "waiting": {"can_finish": True}}
        controls = c.get(route + "chat").json()["status"]["controls"]
        assert set(controls) == {"pause", "finish"}
        assert c.post(route + "control", json={"action": "clipboard"}).status_code == 400
        assert c.post(route + "control", json={"action": "resume"}).status_code == 409
        assert c.post(route + "control", json={"action": "pause"}).is_success
        assert chat.take_actions() == ["pause"]
        assert c.post(route + "control", json={"action": "finish"}).is_success
        chat.describe = lambda: {}
        assert c.post(route + "control", json={"action": "finish"}).status_code == 409
        # With Chrome closed on the PC, the phone can open the browser there again.
        chat.known_actions |= {"open_browser"}
        chat.describe = lambda: {"actions": [["open_browser"]]}
        assert c.get(route + "chat").json()["status"]["controls"] == {"open_browser": "Reopen browser on PC"}
        assert c.post(route + "control", json={"action": "open_browser"}).is_success
        assert chat.take_actions() == ["open_browser"]
        # Held tool calls and the tool reminder can be decided from the phone too; the PC's clipboard cannot.
        chat.known_actions |= {"remind_tools", "run_held", "retag", "copy"}
        chat.describe = lambda: {"actions": [["remind_tools"], ["run_held"], ["retag"], ["copy"]]}
        assert c.get(route + "chat").json()["status"]["controls"] == {
            "remind_tools": "Remind AI about its tools", "run_held": "Run held tool calls",
            "retag": "Ask chat to use this session's tag"}
        assert c.post(route + "control", json={"action": "run_held"}).is_success
        assert c.post(route + "control", json={"action": "copy"}).status_code == 400
        assert chat.take_actions() == ["run_held"]
        chat.describe = lambda: {}
        assert c.post(route + "chat", json={"text": "test"}).is_success
        assert chat.take()[0][1] == "test"
        assert c.get(route + "chat?since=1").json()["entries"] == []
        entry = chat.ask(options=["no"], web=True, high_danger=True)
        for option in ("always", "yes", "batch"):
            assert c.post(route + "approval", json={"id": entry, "decision": option}).status_code == 400
        assert c.post(route + "approval", json={"id": entry, "decision": "no"}).is_success
        assert chat.answer_for(entry) == "no"
        assert c.post(route + "upload", params={"name": "../bad.txt"}, content=b"x").status_code == 400
        assert c.post(route + "upload", params={"name": "a.txt"}, content=b"x").is_success
        assert c.post(route + "upload", params={"name": "a.txt"}, content=b"y").status_code == 400
        assert (ui.root / "a.txt").read_bytes() == b"x"
        assert c.post(route + "chat", json={"images": ["bad"] * 5}).status_code == 400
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
    from PIL import Image
    from win_gemini_cli.tools.documents import pasted_image
    chat.attach_image = lambda data: pasted_image(data, ui.root)
    picture = io.BytesIO()
    Image.new("RGB", (40, 30), "blue").save(picture, "PNG")
    chat.known_actions = frozenset({"pause", "resume"})
    chat.describe = lambda: {"actions": [["pause"]]}
    entry = chat.ask(options=["yes", "no"], web=True, tool="fs_edit", args="example.py")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=str(chrome))
        page = browser.new_page(viewport={"width": 360, "height": 740}, has_touch=True, is_mobile=True)
        page.set_default_timeout(5000)
        page.goto(hub.origin)
        page.fill("#code", hub.code)
        page.click("#pair button")
        page.click(".card")
        page.click("#controls")
        page.get_by_text("Pause autopilot").click()
        page.wait_for_selector("#feedback")
        assert chat.take_actions() == ["pause"]
        chat.describe = lambda: {"actions": [["resume"]]}
        page.click("#controls")
        page.once("dialog", lambda dialog: dialog.accept())
        page.get_by_text("Resume autopilot").click()
        page.get_by_text("Resume autopilot requested").wait_for()
        assert chat.take_actions() == ["resume"]
        page.get_by_text("Allow once").click()
        page.get_by_text("Answered").wait_for()
        assert chat.answer_for(entry) == "yes"
        # The newest urgent notice offers, as buttons, what it suggests and the session offers now.
        chat.known_actions = frozenset({"pause", "resume", "show_chat", "resend"})
        chat.describe = lambda: {"actions": [["pause"], ["resend"]]}
        chat.add("notice", "Earlier trouble.", actions=["resend"], alert=True)
        chat.add("notice", "The last message is still unsent.", actions=["show_chat", "resend"], alert=True)
        buttons = page.locator(".notice-actions button")
        buttons.first.wait_for()
        assert buttons.all_inner_texts() == ["Resend last message"]
        page.once("dialog", lambda dialog: dialog.accept())
        buttons.first.click()
        page.get_by_text("Resend last message requested").wait_for()
        assert chat.take_actions() == ["resend"]
        page.fill("#draft", "Check my changes")
        page.click("#send")
        page.locator("article.user").wait_for()
        assert chat.take()[0][1] == "Check my changes"
        # The chat moved on: the notice's buttons would now act on a newer message.
        buttons.first.wait_for(state="detached")
        page.click("#attach")
        page.click("#choose-images")
        page.set_input_files("#images", {"name": "photo.png", "mimeType": "image/png", "buffer": picture.getvalue()})
        page.wait_for_selector("#photos img")
        page.click("#send")
        page.wait_for_selector("article.user img")
        assert chat.take()[0][3][0].is_file()
        page.click("#attach")
        page.click("#choose-file")
        page.once("dialog", lambda dialog: dialog.accept())
        page.set_input_files("#file", {"name": "phone notes.txt", "mimeType": "text/plain", "buffer": b"notes"})
        page.get_by_text("Added phone notes.txt", exact=False).wait_for()
        assert (ui.root / "phone notes.txt").read_bytes() == b"notes"
        import base64
        src = "data:image/png;base64," + base64.b64encode(picture.getvalue()).decode()
        chat.describe = lambda: {"waiting": {"draft": "Progress", "draft_markdown": "**Progress**", "visuals": [src]}}
        page.wait_for_selector("#entry-draft strong")
        page.click("#entry-draft .answer-visual")
        assert page.get_by_text("Download", exact=True).get_attribute("href") == src
        page.keyboard.press("Escape")
        chat.describe = lambda: {}
        chat.add("assistant", "## Finished", markdown=True, visuals=[src])
        page.wait_for_selector("article.assistant h2")
        assert page.locator("article.assistant img").count() == 1
        assert page.evaluate("document.body.scrollWidth") == 360
        page.reload()
        page.wait_for_selector(".card")
        assert page.evaluate("navigator.serviceWorker.ready.then(r => !!r.active)")
        browser.close()


@pytest.mark.parametrize("flags", [[], ["--share"], ["--private"]])
def test_real_relay_share_flag_and_shutdown(tmp_path, monkeypatch, flags):
    from win_gemini_cli import cli

    data = tmp_path / "data"
    monkeypatch.setenv("WIN_GEMINI_DATA_DIR", str(data))
    with RemoteHub(data, port=0) as hub:
        def check(_):
            shared = hub.shared()
            if "--private" in flags:
                assert not shared and not (data / "remote-projects").exists()
                return "q"
            assert len(shared) == 1
            item = next(iter(shared.values()))
            assert item.shared_port and item.share_id
            return "q"

        monkeypatch.setattr("builtins.input", check)
        assert cli.main(["--manual", "--no-bridge", "--no-clipboard-init", *flags,
                         "--no-open", "--cwd", str(tmp_path)]) == 0
        assert not hub.shared()


def test_remote_launch_opens_the_pc_browser(tmp_path, monkeypatch):
    # Without the web UI tab, a closed Chrome never starts: the extension cannot connect or open the chat tab.
    from win_gemini_cli import cli, remote_projects

    seen = {}
    monkeypatch.setattr(remote_projects.subprocess, "Popen", lambda command, **kw: seen.update(command=command, **kw))
    remote_projects.launch(tmp_path, "c" * 32)
    command = seen["command"]
    assert command[command.index("-m") + 1] == "win_gemini_cli" and seen["env"]["CHATCODE_LAUNCH_ID"] == "c" * 32
    args = cli.build_arg_parser().parse_args(command[command.index("-m") + 2:])
    assert not args.no_open and not args.no_ui and not args.no_bridge and Path(args.cwd) == tmp_path
    assert args.mode == cli.build_arg_parser().parse_args([]).mode == "auto"
    assert "--mode" not in command


def test_pc_names_tell_phone_apps_apart():
    from win_gemini_cli.remote import clean_pc_name, default_pc_name

    # Windows names new PCs DESKTOP-XXXXXXX and LAPTOP-XXXXXXXX; a name someone chose is kept.
    assert default_pc_name("DESKTOP-IFDOQ0C") == "Desktop"
    assert default_pc_name("laptop-ab12cd34") == "Laptop"
    assert default_pc_name("Studio-PC") == "Studio-PC"
    assert default_pc_name("DESKTOP-WITH-A-LONG-CUSTOM-NAME") == "DESKTOP-WITH-A-LONG-CUST"
    assert default_pc_name("") == "PC"
    assert clean_pc_name("  Living \t room  ") == "Living room"
    for bad in ("", "   ", "x" * 25, "a\x00b", None, 5):
        with pytest.raises(ValueError):
            clean_pc_name(bad)


def test_pc_name_in_manifest_access_and_rename(shared, monkeypatch):
    from win_gemini_cli import remote

    hub = shared[0]
    monkeypatch.setattr(remote.socket, "gethostname", lambda: "LAPTOP-AB12CD34")
    with httpx.Client(base_url=hub.origin, headers={"Origin": hub.origin}, trust_env=False) as c:
        manifest = c.get("/manifest.webmanifest")
        assert manifest.headers["content-type"] == "application/manifest+json"
        assert manifest.json()["name"] == "ChatCode Laptop" and manifest.json()["short_name"] == "Laptop"
        assert manifest.json()["display"] == "standalone" and len(manifest.json()["icons"]) == 4
        assert c.get("/access").json() == {"owner": False, "pc": "Laptop"}
        assert c.post("/name", json={"name": "Studio"}).status_code == 403
        c.headers["Authorization"] = "Bearer " + c.post("/pair", json={"code": hub.code}).json()["token"]
        assert c.post("/name", json={"name": "  Studio   PC "}).json() == {"pc": "Studio PC"}
        for bad in ("x" * 25, "", 5):
            assert c.post("/name", json={"name": bad}).status_code == 400
        assert c.get("/manifest.webmanifest").json()["name"] == "ChatCode Studio PC"
    with RemoteHub(hub.data, port=0) as restarted:
        assert restarted.pc_name() == "Studio PC"
    (hub.data / remote.NAME_FILE).write_text("not json", encoding="utf8")
    assert hub.pc_name() == "Laptop"


def test_phone_page_shows_and_renames_the_pc(shared, monkeypatch):
    from playwright.sync_api import sync_playwright, expect
    from win_gemini_cli import remote

    chrome = next((Path(os.getenv("LOCALAPPDATA", "")) / "ms-playwright").glob("chromium-*/chrome-win64/chrome.exe"), None)
    if not chrome:
        pytest.skip("Needs Chromium")
    hub = shared[0]
    monkeypatch.setattr(remote.socket, "gethostname", lambda: "DESKTOP-ABCDEFG")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=str(chrome))
        try:
            page = browser.new_page(viewport={"width": 360, "height": 740}, has_touch=True, is_mobile=True)
            page.set_default_timeout(5000)
            page.goto(hub.origin)
            expect(page.locator("header strong")).to_have_text("ChatCode Desktop")
            expect(page).to_have_title("ChatCode Desktop")
            page.fill("#code", hub.code)
            page.click("#pair button")
            page.once("dialog", lambda dialog: dialog.accept("Laptop"))
            page.click("#rename")
            # Outside the installed app the page reloads, so that Install reads the new name.
            expect(page.locator("#pc-info")).to_contain_text("This PC is now Laptop.")
            expect(page.locator("header strong")).to_have_text("ChatCode Laptop")
            expect(page).to_have_title("ChatCode Laptop")
            assert hub.pc_name() == "Laptop"
            page.once("dialog", lambda dialog: dialog.accept("x" * 25))
            page.click("#rename")
            expect(page.locator("#error")).to_have_text("Name this PC with 1 to 24 characters.")
            assert hub.pc_name() == "Laptop"
        finally:
            browser.close()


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


@pytest.mark.parametrize("browse_pc", [False, True])
def test_owner_access_and_mobile_launch(tmp_path, monkeypatch, browse_pc):
    from types import SimpleNamespace
    from playwright.sync_api import sync_playwright
    from win_gemini_cli import remote_projects

    chrome = next((Path(os.getenv("LOCALAPPDATA", "")) / "ms-playwright").glob("chromium-*/chrome-win64/chrome.exe"), None)
    if not chrome:
        pytest.skip("Needs Chromium")
    folder = tmp_path / "GuitarDrop"
    folder.mkdir()
    remote_projects.remember(tmp_path, folder)
    registry = SessionRegistry(tmp_path / "sessions")
    first = SessionRegistry(tmp_path / "sessions")
    chat = ChatLog()
    chat.add("assistant", "New relay is ready")
    owner = "owner@example.com"
    with RemoteHub(tmp_path, port=0, hostname="pc.test.ts.net", owner=owner) as hub, WorkspaceServer(folder, chat=chat) as ui:
        first.register(folder)
        first.update(shared_port=ui.server_port, share_id="a" * 32)

        def launch(path, launch_id):
            assert path == (tmp_path / "New project" if browse_pc else folder)
            registry.register(path)
            ui.share_id = launch_id
            registry.update(shared_port=ui.server_port, share_id=launch_id)
            return SimpleNamespace(poll=lambda: None)

        monkeypatch.setattr(remote_projects, "launch", launch)
        for server in (ui, hub):
            threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            headers = {"X-ChatCode-Remote": "1", "Origin": hub.origin}
            with httpx.Client(base_url=hub.local_url, headers=headers, trust_env=False) as client:
                assert client.get("/sessions").status_code == 403
                client.headers["Tailscale-User-Login"] = "stranger@example.com"
                assert client.get("/sessions").status_code == 403
                assert client.post("/folders", json={}).status_code == 403
                client.headers["Tailscale-User-Login"] = owner
                assert client.post("/start", json={"folder": "../"}).status_code == 400
                assert client.post("/folders", json={"path": str(tmp_path / "missing")}).status_code == 400
                assert client.get("/sessions").is_success
                assert client.post("/start", json={"project": str(tmp_path)}).status_code == 400
                assert client.post("/pair", json={"code": hub.code}).status_code == 403
            with sync_playwright() as pw:
                browser = pw.chromium.launch(executable_path=str(chrome))
                page = browser.new_page(viewport={"width":360,"height":740},is_mobile=True,has_touch=True)
                page.set_default_timeout(5000)
                def proxy(route):
                    headers = {**route.request.headers, "Tailscale-User-Login": owner, "origin": hub.origin}
                    route.fulfill(response=route.fetch(url=route.request.url.replace(hub.origin, hub.local_url), headers=headers))
                page.route("**/*", proxy)
                page.goto(hub.origin)
                page.click("#new")
                if browse_pc:
                    (tmp_path / "New project").mkdir()
                    page.click("#go")
                    page.wait_for_selector("#folders button")
                    page.fill("#path", str(folder))
                    page.click("#go")
                    page.click("#up")
                    page.locator("#folders button", has_text="New project").click()
                    page.click("#start-folder")
                else:
                    page.click("#choices .card")
                page.get_by_text("New relay is ready").wait_for()
                page.click("#back")
                page.wait_for_selector("#list .card:nth-child(2)")
                browser.close()
        finally:
            first.close()
            registry.close()
            ui.shutdown()
            hub.shutdown()


def test_mobile_git(shared, tmp_path_factory):
    from playwright.sync_api import sync_playwright, expect
    chrome = next((Path(os.getenv("LOCALAPPDATA", "")) / "ms-playwright").glob("chromium-*/chrome-win64/chrome.exe"), None)
    if not chrome:
        pytest.skip("Needs Chromium")
    hub, registry, ui, chat = shared
    registry.update(shared_port=ui.server_port, share_id=ui.share_id)
    remote = tmp_path_factory.mktemp("offline-remote")

    def git(*args, cwd=ui.root):
        return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()

    git("init", "--bare", cwd=remote)
    git("config", "user.name", "Mobile Test")
    git("config", "user.email", "test@example.invalid")
    git("config", "commit.gpgsign", "false")
    git("remote", "add", "origin", str(remote))
    (ui.root / "example.txt").write_text("mobile preview")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=str(chrome))
        page = browser.new_page(viewport={"width":360, "height":740}, is_mobile=True, has_touch=True)
        page.set_default_timeout(10000)
        page.goto(hub.origin)
        page.fill("#code", hub.code)
        page.click("#pair button")
        page.click(".card")
        page.click("#git-open")
        page.get_by_text("example.txt", exact=False).click()
        expect(page.locator("#diff-text")).to_contain_text("mobile preview")
        page.click("#diff-close")
        row = page.locator(".git-row").filter(has_text="example.txt")
        row.get_by_text("Stage", exact=True).click()
        row.get_by_text("Unstage", exact=True).click()
        row.get_by_text("Stage", exact=True).click()
        page.fill("#commit-message", "Phone commit")
        page.on("dialog", lambda dialog: dialog.accept("mobile-review") if dialog.type == "prompt" else dialog.accept())
        page.click("#commit-form button")
        page.click("#git-history summary")
        page.locator("#commits button").first.click()
        expect(page.locator("#diff-text")).to_contain_text("mobile preview")
        page.click("#diff-close")
        page.get_by_text("Push ↑", exact=False).click()
        expect(page.locator("#git-status")).to_contain_text("Pushed to", timeout=15000)
        assert git("rev-parse", "HEAD") == git("rev-parse", git("branch", "--show-current"), cwd=remote)
        page.get_by_text("Fetch", exact=True).click()
        expect(page.locator("#git-status")).to_contain_text("Fetched", timeout=15000)
        page.get_by_text("Pull ↓", exact=False).click()
        expect(page.locator("#git-status")).to_contain_text("Already up to date", timeout=15000)
        original = git("branch", "--show-current")
        page.click("#git-branches summary")
        page.get_by_text("＋ New branch").click()
        expect(page.locator("#git-title")).to_contain_text("mobile-review", timeout=10000)
        page.locator("#branch-list").get_by_text(original, exact=True).click()
        expect(page.locator("#git-title")).to_contain_text(original, timeout=10000)
        assert git("branch", "--show-current") == original
        assert page.evaluate("document.getElementById('git-panel').scrollWidth") <= 360
        page.click("#git-close")
        expect(page.locator("#composer")).to_be_visible()
        browser.close()
