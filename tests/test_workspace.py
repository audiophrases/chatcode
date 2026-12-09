from pathlib import Path
import subprocess
from threading import Thread

import httpx
import pytest

from win_gemini_cli import chat_targets, cli, clipboard
from win_gemini_cli.chat_log import ChatLog
from win_gemini_cli.web_ui import WorkspaceServer
from win_gemini_cli.workspace import Workspace


def git(cwd, *args):
    return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-b", "main")
    git(tmp_path, "config", "user.name", "Workspace Test")
    git(tmp_path, "config", "user.email", "test@example.com")
    return tmp_path


def test_index_diff_commit_history_and_push(repo, tmp_path_factory):
    workspace = Workspace(repo)
    file = "file [1].txt"
    workspace.upload(file, b"one\n")
    workspace.upload("leave.txt", b"unstaged\n")
    assert workspace.history(workspace.status()) == []
    assert "+one" in workspace.diff("working", file)["text"]
    workspace.change("stage", {"path": file})
    workspace.change("unstage", {"path": file})
    assert (repo / file).read_bytes() == b"one\n"
    workspace.change("stage", {"path": file})
    (repo / file).write_text("two\n")
    assert "+two" in workspace.diff("working", file)["text"]
    assert "+one" in workspace.diff("staged", file)["text"]
    with pytest.raises(ValueError, match="since your review"):
        workspace.change("commit", {"message": "Outdated review", "indexVersion": "old"})
    workspace.change("commit", {"message": "First change\n\nDetails", "indexVersion": workspace.status()["indexVersion"]})
    assert git(repo, "show", "HEAD:" + file) == "one"
    assert git(repo, "ls-tree", "--name-only", "HEAD") == file
    workspace.change("stage", {"path": file})
    workspace.change("unstage", {"path": file})
    assert git(repo, "diff", "--cached") == ""
    state = workspace.status()
    first, = workspace.history(state)
    assert first["subject"] == "First change" and "+one" in workspace.diff("history", first["id"])["text"]
    remote = tmp_path_factory.mktemp("remote")
    git(remote, "init", "--bare")
    git(repo, "remote", "add", "origin", str(remote))
    state = workspace.status()
    with pytest.raises(ValueError):
        workspace.change("push", {**state, "head": "old"})
    workspace.change("push", state)
    assert git(remote, "rev-parse", "refs/heads/main") == first["id"]
    assert workspace.status()["upstream"] == "origin/main"


def commit_file(cwd, name, text, message):
    (Path(cwd) / name).write_text(text)
    git(cwd, "add", "--", name)
    git(cwd, "commit", "-q", "-m", message)


def test_fetch_and_fast_forward_pull(repo, tmp_path_factory):
    workspace = Workspace(repo)
    commit_file(repo, "a.txt", "one\n", "First")
    with pytest.raises(ValueError, match="no remote"):
        workspace.change("fetch", {})
    with pytest.raises(ValueError, match="no upstream"):
        workspace.change("pull", {"branch": "main"})
    remote = tmp_path_factory.mktemp("remote")
    git(remote, "init", "-q", "--bare")
    git(repo, "remote", "add", "origin", str(remote))
    git(repo, "push", "-q", "-u", "origin", "main")
    other = tmp_path_factory.mktemp("other")
    git(other, "clone", "-q", "-b", "main", str(remote), ".")
    git(other, "config", "user.name", "Other")
    git(other, "config", "user.email", "other@example.com")
    commit_file(other, "b.txt", "two\n", "Second")
    commit_file(other, "c.txt", "three\n", "Third")
    git(other, "push", "-q")

    assert workspace.change("fetch", {}) == "Fetched origin."
    assert workspace.status()["behind"] == 2
    with pytest.raises(ValueError, match="branch changed"):
        workspace.change("pull", {"branch": "other"})
    (repo / "a.txt").write_text("local edit\n")  # uncommitted work that the pull does not touch
    assert workspace.change("pull", {"branch": "main"}) == "Pulled 2 commits from origin/main."
    assert git(repo, "rev-parse", "HEAD") == git(other, "rev-parse", "HEAD")
    assert (repo / "a.txt").read_text() == "local edit\n"
    assert workspace.change("pull", {"branch": "main"}) == "Already up to date with origin/main."

    commit_file(other, "d.txt", "remote\n", "Remote side")
    git(other, "push", "-q")
    commit_file(repo, "e.txt", "local\n", "Local side")
    with pytest.raises(ValueError, match=r"both changed \(1 local, 1 remote"):
        workspace.change("pull", {"branch": "main"})
    assert git(repo, "log", "-1", "--format=%s") == "Local side"


def test_bulk_staging_discard_and_branches(repo):
    workspace = Workspace(repo)
    with pytest.raises(ValueError, match="Nothing is staged"):
        workspace.change("unstage_all", {})
    workspace.upload("new.txt", b"new\n")
    workspace.upload("other.txt", b"other\n")
    workspace.change("stage_all", {})
    assert {f["index"] for f in workspace.status()["files"]} == {"A"}
    workspace.change("unstage_all", {})  # before the first commit there is no HEAD to restore from
    assert {(f["index"], f["work"]) for f in workspace.status()["files"]} == {(".", "?")}
    with pytest.raises(ValueError, match="moved since"):
        workspace.change("discard", {"path": "other.txt", "status": "M"})
    assert workspace.change("discard", {"path": "other.txt", "status": "?"}) == "Deleted other.txt."
    assert not (repo / "other.txt").exists()

    workspace.change("stage", {"path": "new.txt"})
    workspace.change("commit", {"message": "Add new", "indexVersion": workspace.status()["indexVersion"]})
    (repo / "new.txt").write_text("edited\n")
    workspace.change("stage_all", {})
    (repo / "new.txt").write_text("edited again\n")
    workspace.change("discard", {"path": "new.txt", "status": "M"})
    assert (repo / "new.txt").read_text() == "edited\n"  # back to the staged version
    workspace.change("unstage_all", {})
    assert git(repo, "diff", "--cached") == ""
    workspace.change("discard", {"path": "new.txt", "status": "M"})
    assert (repo / "new.txt").read_text() == "new\n"
    with pytest.raises(ValueError, match="no unstaged"):
        workspace.change("stage_all", {})

    for invalid in ("", "bad..name", "-x", "@{-1}", " "):
        with pytest.raises(ValueError, match="valid branch name"):
            workspace.change("create_branch", {"branch": invalid})
    assert workspace.change("create_branch", {"branch": "feature/login"}) == "Created and switched to feature/login."
    assert workspace.status()["branch"] == "feature/login"
    assert set(workspace.branches()) == {"main", "feature/login"}
    with pytest.raises(ValueError, match="Already on"):
        workspace.change("switch", {"branch": "feature/login"})
    with pytest.raises(ValueError, match="no local branch"):
        workspace.change("switch", {"branch": "missing"})
    workspace.change("switch", {"branch": "main"})
    assert workspace.status()["branch"] == "main"


def test_chat_endpoints(repo: Path):
    with WorkspaceServer(repo) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with httpx.Client(base_url=server.url, trust_env=False) as client:
                headers = {"Origin": server.url, "X-Workspace-Request": "1"}
                assert client.get("/api/chat").json() == {"available": False}
                assert client.get("/api/state").json()["chat"] is False
                assert client.post("/api/chat", json={"text": "hi"}, headers=headers).status_code == 409
                server.chat = ChatLog(describe=lambda: {"delivery": "clipboard", "label": "Copied."})
                assert client.get("/api/state").json()["chat"] is True
                assert client.post("/api/chat", headers={**headers, "Origin": "https://other.test"}).status_code == 403
                assert client.post("/api/chat", json={"text": "  "}, headers=headers).status_code == 400
                entry_id = client.post("/api/chat", json={"text": " list files "}, headers=headers).json()["id"]
                client.post("/api/chat", json={"text": "", "new_chat": True}, headers=headers)
                assert server.chat.take() == [(entry_id, "list files", False, ()), (entry_id + 1, "", True, ())]
                server.chat.update(entry_id, state="clipboard")
                first = client.get("/api/chat").json()
                assert first["status"]["label"] == "Copied."
                assert [(e["role"], e["text"], e["state"]) for e in first["entries"]] == [
                    ("user", "list files", "clipboard"), ("user", "", "queued")]
                server.chat.add("assistant", "Done.")
                later = client.get("/api/chat", params={"since": first["rev"]}).json()
                assert [e["text"] for e in later["entries"]] == ["Done."]
        finally:
            server.shutdown()
            thread.join()


def _png(width: int, height: int) -> bytes:
    """A screenshot as the clipboard has it: a PNG, here with a transparent half."""
    import io

    from PIL import Image

    picture = Image.new("RGBA", (width, height), (40, 90, 200, 255))
    picture.paste((0, 0, 0, 0), (0, 0, width // 2, height))
    data = io.BytesIO()
    picture.save(data, "PNG")
    return data.getvalue()


def test_a_pasted_screenshot_becomes_a_preview_like_image_views(tmp_path: Path):
    import io

    from PIL import Image

    from win_gemini_cli.tools.documents import PREVIEW_EDGE, pasted_image

    path, small = pasted_image(_png(3000, 1000), tmp_path / "caps")
    with Image.open(path) as preview:
        assert preview.format == "JPEG" and preview.size == (PREVIEW_EDGE, 683)
        assert preview.getpixel((10, 10)) == (255, 255, 255)  # transparency on white
    with Image.open(io.BytesIO(small)) as thumbnail:
        assert thumbnail.format == "JPEG" and max(thumbnail.size) == 480
    with pytest.raises(ValueError, match="not an image"):
        pasted_image(b"not an image", tmp_path / "caps")


def test_screenshots_pasted_in_the_chat_box_go_with_the_message(repo: Path, tmp_path: Path):
    import base64

    from win_gemini_cli.tools.documents import pasted_image

    url = "data:image/png;base64," + base64.b64encode(_png(300, 200)).decode()
    with WorkspaceServer(repo) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with httpx.Client(base_url=server.url, trust_env=False) as client:
                headers = {"Origin": server.url, "X-Workspace-Request": "1"}

                def send(**message):
                    return client.post("/api/chat", json=message, headers=headers)

                server.chat = log = ChatLog()
                assert "cannot send images" in send(text="look", images=[url]).json()["error"]
                log.attach_image = lambda data: pasted_image(data, tmp_path / "caps")
                first = send(text="what is wrong here?", images=[url]).json()["id"]
                second = send(text="", images=[url, url]).json()["id"]  # an image needs no words
                [(id1, text, new_chat, images), (id2, _, _, two)] = log.take()
                assert (id1, text, new_chat, id2, len(two)) == (first, "what is wrong here?", False, second, 2)
                assert images[0].suffix == ".jpg" and images[0].parent == tmp_path / "caps" and images[0].exists()
                # The chat shows a small copy of each.
                entries = client.get("/api/chat").json()["entries"]
                assert [len(e["images"]) for e in entries] == [1, 2]
                assert entries[0]["images"][0].startswith("data:image/jpeg;base64,")
                # Anything else is refused, and nothing is queued.
                assert "data: URLs" in send(text="x", images=["data:text/plain;base64,aGk="]).json()["error"]
                assert "not an image" in send(text="x", images=["data:image/png;base64,bm90IGFuIGltYWdl"]).json()["error"]
                assert "at most 4" in send(text="x", images=[url] * 5).json()["error"]
                assert send(text="x", images="nope").status_code == 400
                assert log.take() == []
        finally:
            server.shutdown()
            thread.join()


def test_chat_approval_and_mode_endpoints(repo: Path):
    with WorkspaceServer(repo) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with httpx.Client(base_url=server.url, trust_env=False) as client:
                headers = {"Origin": server.url, "X-Workspace-Request": "1"}

                def answer(entry_id, decision, **extra):
                    return client.post("/api/chat/approval", json={"id": entry_id, "decision": decision},
                                       headers={**headers, **extra})

                assert answer(1, "yes").status_code == 409  # no relay session
                assert client.get("/api/chat/tabs").status_code == 409
                server.chat = log = ChatLog()
                assert client.post("/api/chat/mode", json={"mode": "auto"}, headers=headers).status_code == 400
                modes = []
                log.set_mode = modes.append
                assert client.post("/api/chat/mode", json={"mode": "auto"}, headers=headers).json() == {"ok": True}
                assert client.post("/api/chat/mode", json={"mode": 3}, headers=headers).status_code == 400
                assert modes == ["auto"]
                assert client.get("/api/chat/mode").status_code == 404

                # Picking a chat: checked here, made by the relay.
                assert client.post("/api/chat/target", json={"target": "chatgpt"}, headers=headers).status_code == 400
                log.check_target = chat_targets.parse_target
                pick = lambda data: client.post("/api/chat/target", json=data, headers=headers)
                assert pick({"target": "custom", "url": "javascript:alert(1)"}).status_code == 400
                assert pick({"target": "chatgpt"}).json() == {"ok": True}
                assert pick({"target": "chatgpt"}, ).status_code == 200
                assert client.post("/api/chat/target", json={"target": "claude"},
                                   headers={**headers, "Origin": "https://other.test"}).status_code == 403
                assert log.take_switch().id == "chatgpt" and log.pending_target().id == "chatgpt"

                # "Use the answer so far": the relay acts on it once.
                assert not log.take_finish()
                assert client.post("/api/chat/finish", json={}, headers=headers).json() == {"ok": True}
                assert client.post("/api/chat/finish", json={},
                                   headers={**headers, "Origin": "https://other.test"}).status_code == 403
                assert log.take_finish() and not log.take_finish()

                # The recovery menu: only what the session offers, queued for the relay in order.
                act = lambda action, **extra: client.post("/api/chat/action", json={"action": action},
                                                          headers={**headers, **extra})
                assert act("resend").status_code == 400  # this log was not given any actions
                log.known_actions = frozenset({"resend", "copy"})
                assert act("resend").json() == {"ok": True} and act("copy").json() == {"ok": True}
                assert act("del").status_code == 400 and act(3).status_code == 400
                assert act("copy", Origin="https://other.test").status_code == 403
                assert log.take_actions() == ["resend", "copy"] and log.take_actions() == []

                # Linking a chat open in Chrome: listed by the relay, picked here, linked by the relay.
                link = lambda tab_id, **extra: client.post("/api/chat/link", json={"tab_id": tab_id},
                                                           headers={**headers, **extra})
                assert client.get("/api/chat/tabs").status_code == 400  # this log cannot list chats
                assert link(90).status_code == 400
                listed = [{"id": 90, "title": "Old project chat"}]
                log.list_chats = lambda: listed
                assert client.get("/api/chat/tabs").json() == {"tabs": listed}
                assert link("90").status_code == 400 and link(True).status_code == 400
                assert link(90, Origin="https://other.test").status_code == 403
                assert link(90).json() == {"ok": True} and log.take_link() == 90 and log.take_link() is None

                def unreachable():
                    raise ValueError("The chatcode bridge extension is not connected.")

                log.list_chats = unreachable
                assert client.get("/api/chat/tabs").json()["error"] == "The chatcode bridge extension is not connected."

                card = log.ask(options=["yes", "no", "always"], web=True, tool="fs_write")
                terminal_only = log.ask(options=["yes", "no"], web=False, tool="fs_write")
                danger = log.ask(options=["no"], web=True, tool="win_powershell", high_danger=True)
                assert answer(card, "yes", Origin="https://other.test").status_code == 403
                assert answer(card, "batch").json()["error"] == "That answer is not available for this tool call."
                assert answer(terminal_only, "yes").json()["error"] == "Answer this tool call in the terminal."
                assert "only be approved in the terminal" in answer(danger, "yes").json()["error"]
                assert answer(True, "yes").status_code == 400 and answer(999, "yes").status_code == 400
                assert answer(danger, "no").status_code == 200
                assert answer(card, "always").json() == {"ok": True}
                assert "already been answered" in answer(card, "no").json()["error"]
                assert log.answer_for(card) == "always" and log.answer_for(card) is None
                log.resolve(card, "always", by="web")
                log.resolve(danger, "yes", by="terminal")  # the terminal answered first: the web answer is dropped
                assert log.answer_for(danger) is None
                states = {e["id"]: (e["state"], e.get("by")) for e in client.get("/api/chat").json()["entries"]}
                assert states == {card: ("always", "web"), terminal_only: ("waiting", None), danger: ("yes", "terminal")}
        finally:
            server.shutdown()
            thread.join()


def test_chat_log_limits():
    log = ChatLog()
    for n in range(10):
        log.submit(f"task {n}")
    with pytest.raises(ValueError, match="still waiting"):
        log.submit("one too many")
    assert len(log.take()) == 10
    log.add("assistant", "x" * 30_000)
    reply = log.snapshot()["entries"][-1]
    assert len(reply["text"]) == 20_000 and reply["truncated"]
    for n in range(250):
        log.add("notice", str(n))
    entries = log.snapshot()["entries"]
    assert len(entries) == 200 and entries[-1]["text"] == "249"


def test_web_ui_chat_message_is_sent_by_the_relay(repo, monkeypatch):
    published = []
    monkeypatch.setattr(clipboard, "set_text", published.append)
    monkeypatch.setattr(clipboard, "get_sequence_number", lambda: 1)

    def open_browser(url):
        headers = {"Origin": url, "X-Workspace-Request": "1"}
        assert httpx.post(url + "/api/chat", json={"text": "list the files"}, headers=headers, trust_env=False).status_code == 200
        return True

    # The relay opens the page at startup; the message posted from it goes out before the first command.
    monkeypatch.setattr(cli.webbrowser, "open", open_browser)
    monkeypatch.setattr("builtins.input", lambda _: "q")
    monkeypatch.setenv("WIN_GEMINI_DATA_DIR", str(repo.parent / "appdata"))
    assert cli.main(["--manual", "--no-bridge", "--no-clipboard-init", "--cwd", str(repo)]) == 0
    assert published[-1].startswith("[USER TASK") and published[-1].endswith("list the files")


def test_relay_ui_in_a_plain_folder_offers_chat_and_follows_the_cwd(repo, tmp_path_factory, monkeypatch):
    plain = tmp_path_factory.mktemp("plain").resolve()
    with pytest.raises(ValueError):
        WorkspaceServer(plain)  # on its own, the UI is source control only
    urls = []

    def answers():
        state = httpx.get(urls[0] + "/api/state", trust_env=False).json()
        assert state == {"git": False, "name": plain.name, "root": str(plain), "chat": True,
                         "error": "This folder is not a Git repository."}
        assert httpx.get(urls[0] + "/api/diff", trust_env=False).status_code == 409
        yield "c"
        yield str(repo)
        state = httpx.get(urls[0] + "/api/state", trust_env=False).json()  # same address, new folder
        assert state["git"] is True and state["root"] == str(repo)
        yield "q"

    steps = answers()
    monkeypatch.setattr(cli.webbrowser, "open", lambda url: urls.append(url) or True)
    monkeypatch.setattr("builtins.input", lambda _="": next(steps))
    monkeypatch.setenv("WIN_GEMINI_DATA_DIR", str(repo.parent / "appdata"))
    assert cli.main(["--manual", "--no-bridge", "--no-clipboard-init", "--cwd", str(plain)]) == 0
    assert len(urls) == 1  # changing folder does not open another tab


@pytest.mark.parametrize("flag", ["--no-ui", "--no-open"])
def test_relay_ui_flags(repo, monkeypatch, capsys, flag):
    urls = []
    monkeypatch.setattr(cli.webbrowser, "open", urls.append)
    monkeypatch.setattr("builtins.input", lambda _="": "q")
    monkeypatch.setenv("WIN_GEMINI_DATA_DIR", str(repo.parent / "appdata"))
    assert cli.main(["--manual", "--no-bridge", "--no-clipboard-init", "--cwd", str(repo), flag]) == 0
    assert urls == []
    printed = "Web UI (source control and chat): http://127.0.0.1:" in capsys.readouterr().out
    assert printed == (flag == "--no-open")


def test_workspace_upload_and_http_boundaries(repo: Path):
    with WorkspaceServer(repo) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with httpx.Client(base_url=server.url, trust_env=False) as client:
                assert client.get("/").status_code == 200
                assert client.get("/api/state").json()["name"] == repo.name
                assert client.get("/api/state", headers={"Host": "other.test"}).status_code == 403
                headers = {"Origin": server.url, "X-Workspace-Request": "1"}
                endpoint = "/api/upload"
                assert client.post(endpoint, headers={**headers, "Origin": "https://other.test"}).status_code == 403
                assert client.post(endpoint, headers={"Origin": server.url}).status_code == 403
                for invalid in ("", "../outside", ".git/config", "C:outside", "aux.txt"):
                    assert client.post(endpoint, params={"name": invalid}, headers=headers).status_code == 400
                for expected in [200, 400]:
                    response = client.post(endpoint, params={"name": "photo.bin"}, headers=headers, content=b"\0\1")
                    assert response.status_code == expected
                result = client.get("/api/diff", params={"scope":"working", "path":"photo.bin"}).json()
                assert "Binary file" in result["text"]
        finally:
            server.shutdown()
            thread.join()


def test_relay_opens_the_ui_and_the_shortcut_reuses_it_until_exit(repo, monkeypatch):
    urls = []
    def open_browser(url):
        assert httpx.get(url + "/api/state", trust_env=False).json()["root"] == str(repo)
        urls.append(url)
        return True

    commands = iter(["w", "w", "q"])
    monkeypatch.setattr(cli.webbrowser, "open", open_browser)
    monkeypatch.setattr("builtins.input", lambda _: next(commands))
    monkeypatch.setenv("WIN_GEMINI_DATA_DIR", str(repo.parent / "appdata"))
    assert cli.main(["--manual", "--no-bridge", "--no-clipboard-init", "--cwd", str(repo)]) == 0
    assert len(urls) == 3 and len(set(urls)) == 1  # opened at startup, then twice by [w]
    with pytest.raises((httpx.ConnectError, httpx.ConnectTimeout)):
        httpx.get(urls[0], trust_env=False, timeout=1)
