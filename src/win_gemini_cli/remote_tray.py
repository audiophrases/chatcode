"""Windows sign-in shortcut and notification area controls for the owner-only Remote hub."""
from __future__ import annotations

import http.client
import json
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path

import win32api
import win32con as wc
import win32gui as gui
from win32com.client import Dispatch
from win32com.shell import shell, shellcon

from .context_menu import ensure_icon_file
from .remote import ASSETS, run_hub, tailscale_account

NAME = "ChatCode Remote"
WINDOW = "ChatCodeRemoteTray"
CALLBACK = wc.WM_APP + 1
UPDATE = wc.WM_APP + 2
ARGUMENTS = "-I -m win_gemini_cli.remote_tray"


def startup_path():
    return Path(shell.SHGetFolderPath(0, shellcon.CSIDL_STARTUP, None, 0)) / (NAME + ".lnk")


def set_startup(path: Path, data: Path, enabled: bool):
    if not enabled:
        path.unlink(missing_ok=True)
        return
    python = Path(sys.executable).with_name("pythonw.exe")
    if not python.is_file():
        raise FileNotFoundError(python)
    link = Dispatch("WScript.Shell").CreateShortcut(str(path))
    link.TargetPath = str(python)
    link.Arguments = ARGUMENTS
    link.WorkingDirectory = str(python.parent)
    link.IconLocation = str(ensure_icon_file(data, ASSETS / "remote" / "192.png"))
    link.Description = "Start ChatCode Remote for your Tailscale account at Windows sign-in"
    link.Save()


def manage(action: str, data: Path) -> int:
    try:
        path = startup_path()
        window = gui.FindWindow(WINDOW, NAME)
        if action in ("pause", "remove") and window:
            gui.PostMessage(window, wc.WM_CLOSE, 0, 0)
            for _ in range(150):
                if not gui.IsWindow(window):
                    break
                time.sleep(.1)
            else:
                raise TimeoutError("Close ChatCode Remote from its tray menu before updating.")
        if action in ("disable", "remove"):
            set_startup(path, data, False)
        if action == "enable" or (action == "refresh" and path.exists()):
            set_startup(path, data, True)
            if not window:
                shell.ShellExecuteEx(fMask=shellcon.SEE_MASK_NOCLOSEPROCESS, lpFile=str(path), nShow=wc.SW_SHOWNORMAL)
                for _ in range(80):
                    if gui.FindWindow(WINDOW, NAME):
                        break
                    time.sleep(.1)
                else:
                    raise RuntimeError("The tray app did not start. Check the ChatCode installation.")
        print(f"{NAME} sign-in startup: {'enabled' if path.is_file() else 'disabled'}")
        print(f"Tray app: {'running' if gui.FindWindow(WINDOW, NAME) else 'stopped'}")
        return 0
    except Exception as exc:
        print(f"Cannot manage {NAME}: {exc}")
        return 1


def dashboard(host):
    """Check Serve itself so that a listening local socket is never mistaken for a working dashboard."""
    conn = http.client.HTTPSConnection(host, 8443, timeout=4)
    try:
        conn.request("GET", "/sessions", headers={"X-ChatCode-Remote": "1"})
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError(f"Dashboard returned HTTP {response.status}")
        return json.loads(response.read())["sessions"]
    finally:
        conn.close()


def local_hub():
    conn = http.client.HTTPConnection("127.0.0.1", 17357, timeout=1)
    try:
        conn.connect()
        return True
    except OSError:
        return False
    finally:
        conn.close()


class Tray:
    def __init__(self, data):
        self.data = data
        self.quit = threading.Event()
        self.wake = threading.Event()
        self.stop = threading.Event()
        self.worker = None
        self.url = ""
        self.status = "Checking Tailscale"
        self.detail = ""
        self.sessions = []
        self.taskbar = gui.RegisterWindowMessage("TaskbarCreated")
        self.icon = gui.LoadImage(0, str(ensure_icon_file(data, ASSETS / "remote" / "192.png")),
                                  wc.IMAGE_ICON, 0, 0, wc.LR_LOADFROMFILE | wc.LR_DEFAULTSIZE)
        cls = gui.WNDCLASS()
        cls.lpszClassName = WINDOW
        cls.hInstance = win32api.GetModuleHandle(None)
        cls.lpfnWndProc = self.message
        gui.RegisterClass(cls)
        self.hwnd = gui.CreateWindow(WINDOW, NAME, 0, 0, 0, 0, 0, 0, 0, cls.hInstance, None)
        self.paint(gui.NIM_ADD)

    def paint(self, op=gui.NIM_MODIFY):
        gui.Shell_NotifyIcon(op, (self.hwnd, 1, gui.NIF_ICON | gui.NIF_MESSAGE | gui.NIF_TIP,
                                 CALLBACK, self.icon, f"{NAME} · {self.status}"[:120]))

    def note(self, message, **kwargs):
        self.detail = message.splitlines()[0]

    def monitor(self):
        while not self.quit.is_set():
            self.wake.clear()
            try:
                _, host, _ = tailscale_account()
                self.url = f"https://{host}:8443"
                if not (self.worker and self.worker.is_alive()) and not local_hub():
                    self.stop.clear()
                    if self.quit.is_set():
                        break
                    self.worker = threading.Thread(target=run_hub, args=(self.data, True, True),
                                                   kwargs={"stop": self.stop, "notify": self.note}, daemon=True)
                    self.worker.start()
                    self.wake.wait(1)
                self.sessions = dashboard(host)
                self.status = f"Online · {len(self.sessions)} sessions"
                self.detail = "" if self.worker and self.worker.is_alive() else "Using a separately started hub"
            except Exception as exc:
                self.status = "Waiting for Tailscale or Serve"
                self.detail = str(exc)
                self.sessions = []
            if not self.quit.is_set():
                gui.PostMessage(self.hwnd, UPDATE, 0, 0)
                self.wake.wait(10)

    def menu(self):
        menu = gui.CreatePopupMenu()
        try:
            def add(number, title, enabled=True):
                gui.AppendMenu(menu, wc.MF_STRING if enabled else wc.MF_GRAYED, number, title.replace("&", "&&"))
            add(0, self.status, False)
            if self.detail:
                add(0, self.detail[:90], False)
            add(1, "Open dashboard", bool(self.url))
            add(2, "Show connection URL", bool(self.url))
            add(3, f"Active sessions ({len(self.sessions)})")
            gui.AppendMenu(menu, wc.MF_SEPARATOR, 0, "")
            add(4, "Restart hub" if self.worker and self.worker.is_alive() else "Retry connection")
            add(5, ("Disable" if startup_path().exists() else "Enable") + " startup at sign-in")
            add(6, "Exit ChatCode Remote")
            x, y = gui.GetCursorPos()
            try:
                gui.SetForegroundWindow(self.hwnd)
            except gui.error:
                pass  # Windows can refuse foreground activation while another app has focus.
            command = gui.TrackPopupMenu(menu, wc.TPM_RIGHTBUTTON | wc.TPM_RETURNCMD, x, y, 0, self.hwnd, None)
            gui.PostMessage(self.hwnd, wc.WM_NULL, 0, 0)
        finally:
            gui.DestroyMenu(menu)
        if command == 1:
            webbrowser.open(self.url)
        elif command == 2:
            gui.MessageBox(self.hwnd, self.url, NAME, wc.MB_OK)
        elif command == 3:
            lines = [f"{s['folder']}  ·  {s['tag']}" for s in self.sessions]
            gui.MessageBox(self.hwnd, "\n".join(lines) or "No active sessions.", NAME, wc.MB_OK)
        elif command == 4:
            self.stop.set()
            if self.worker:
                self.worker.join(2)
            self.wake.set()
        elif command == 5:
            path = startup_path()
            set_startup(path, self.data, not path.exists())
        elif command == 6:
            gui.PostMessage(self.hwnd, wc.WM_CLOSE, 0, 0)

    def message(self, hwnd, msg, wparam, lparam):
        if msg == CALLBACK and lparam in (wc.WM_RBUTTONUP, wc.WM_LBUTTONUP):
            try:
                self.menu()
            except Exception as exc:
                gui.MessageBox(hwnd, str(exc), NAME, wc.MB_ICONERROR)
        elif msg == self.taskbar:
            self.paint(gui.NIM_ADD)
        elif msg == UPDATE:
            self.paint()
        elif msg == wc.WM_CLOSE:
            self.quit.set()
            self.stop.set()
            self.wake.set()
            if self.worker:
                self.worker.join(5)
            gui.Shell_NotifyIcon(gui.NIM_DELETE, (hwnd, 1))
            gui.DestroyWindow(hwnd)
        elif msg == wc.WM_DESTROY:
            gui.PostQuitMessage(0)
        else:
            return gui.DefWindowProc(hwnd, msg, wparam, lparam)
        return 0


if __name__ == "__main__" and not gui.FindWindow(WINDOW, NAME):
    from .cli import get_app_data_dir
    tray = Tray(get_app_data_dir())
    threading.Thread(target=tray.monitor, daemon=True).start()
    gui.PumpMessages()
