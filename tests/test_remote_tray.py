import sys
import threading
from pathlib import Path

import pytest

from win_gemini_cli import remote


def test_hub_stops_on_tray_exit(tmp_path, monkeypatch):
    stop = threading.Event()
    stop.set()
    opened = []

    class Server:
        origin = "https://test"
        code = "unused"

        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            opened.append(True)
            return self

        def __exit__(self, *args):
            opened.clear()

        def handle_request(self):
            pytest.fail("A stopped tray must not accept requests")

    monkeypatch.setattr(remote, "RemoteHub", Server)
    assert remote.run_hub(tmp_path, False, stop=stop) == 0
    assert not opened


@pytest.mark.skipif(sys.platform != "win32", reason="Windows shortcut")
def test_startup_shortcut_roundtrip(tmp_path):
    from win_gemini_cli import remote_tray as tray

    link = tmp_path / "ChatCode Remote.lnk"
    tray.set_startup(link, tmp_path, True)
    shortcut = tray.Dispatch("WScript.Shell").CreateShortcut(str(link))
    assert Path(shortcut.TargetPath) == Path(sys.executable).with_name("pythonw.exe")
    assert shortcut.Arguments == "-I -m win_gemini_cli.remote_tray"
    assert Path(shortcut.WorkingDirectory) == Path(sys.executable).parent
    tray.set_startup(link, tmp_path, False)
    assert not link.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows notification area")
def test_startup_refresh_respects_disabled(tmp_path, monkeypatch):
    from win_gemini_cli import remote_tray as tray

    link = tmp_path / "disabled.lnk"
    monkeypatch.setattr(tray, "startup_path", lambda: link)
    assert tray.manage("refresh", tmp_path) == 0
    assert not link.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows notification area")
def test_tray_menu_uses_native_items(monkeypatch):
    from win_gemini_cli import remote_tray as tray

    app = tray.Tray.__new__(tray.Tray)
    app.hwnd = 0
    app.worker = None
    app.url = "https://pc.example.ts.net:8443"
    app.status = "Online"
    app.detail = ""
    app.sessions = []
    def track(menu, *args):
        assert tray.gui.GetMenuItemCount(menu) == 8
        return 0
    monkeypatch.setattr(tray.gui, "TrackPopupMenu", track)
    monkeypatch.setattr(tray.gui, "SetForegroundWindow", lambda *_: None)
    monkeypatch.setattr(tray.gui, "PostMessage", lambda *_: None)
    app.menu()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows notification area")
def test_first_run_waits_then_starts_owner_hub(tmp_path, monkeypatch):
    from win_gemini_cli import remote_tray as tray

    app = tray.Tray.__new__(tray.Tray)
    app.quit = threading.Event()
    app.wake = threading.Event()
    app.stop = threading.Event()
    app.worker = None
    app.data = tmp_path
    app.hwnd = 0
    attempts = iter([True, False])
    started = []
    monkeypatch.setattr(tray, "local_hub", lambda: next(attempts))
    monkeypatch.setattr(tray, "tailscale_account", lambda: ("tailscale", "pc.ts.net", {}))
    monkeypatch.setattr(tray.gui, "PostMessage", lambda *_: app.wake.set())

    def launch(data, tailscale, owner, **kwargs):
        started.append((data, tailscale, owner))
        app.wake.set()

    def dashboard(host):
        if started:
            app.quit.set()
        return []

    monkeypatch.setattr(tray, "run_hub", launch)
    monkeypatch.setattr(tray, "dashboard", dashboard)
    app.monitor()
    assert started == [(tmp_path, True, True)]
