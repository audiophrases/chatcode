"""Recent projects and local directory selection for Remote."""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

from .last_chats import folder_key
from .sessions import SessionInfo


def local_roots() -> list[Path]:
    if os.name != "nt":
        return [Path("/")]
    import ctypes

    drive_type = ctypes.windll.kernel32.GetDriveTypeW
    return [Path(root) for root in os.listdrives() if drive_type(root) in (2, 3, 5, 6)]


def local_folder(value: str) -> Path:
    if not isinstance(value, str) or not value:
        raise ValueError("Enter an absolute folder path on this PC.")
    folder = Path(value)
    roots = local_roots()
    if not folder.is_absolute() or Path(folder.anchor) not in roots:
        raise ValueError("Choose a local drive on this PC.")
    try:
        folder = folder.resolve(strict=True)
        if Path(folder.anchor) in roots and folder.is_dir():
            return folder
    except (OSError, RuntimeError, ValueError):
        pass
    raise ValueError("Folder unavailable. Check the path and permissions.")


def browse(value: str) -> dict:
    if value == "":
        return {"path": "", "parent": "", "folders": [str(root) for root in local_roots()]}
    folder = local_folder(value)
    try:
        children = sorted((str(p) for p in folder.iterdir() if p.is_dir()), key=str.casefold)
    except OSError as exc:
        raise ValueError("Cannot list this folder. Check its permissions.") from exc
    return {"path": str(folder), "parent": str(folder.parent) if folder.parent != folder else "",
            "folders": children}


def project_id(folder: Path) -> str:
    return hashlib.sha256(folder_key(folder).encode()).hexdigest()[:32]


def remember(data: Path, folder: Path) -> None:
    try:
        folder = folder.resolve(strict=True)
        directory = data / "remote-projects"
        directory.mkdir(exist_ok=True, parents=True)
        file = directory / project_id(folder)
        file.write_text(str(folder), encoding="utf-8")
    except OSError:
        pass


def projects(data: Path) -> dict[str, Path]:
    result = {}
    try:
        files = sorted((data / "remote-projects").glob("*"), key=lambda f: f.stat().st_mtime, reverse=True)
    except OSError:
        return result
    for file in files:
        try:
            path = Path(file.read_text(encoding="utf-8"))
            if path.is_absolute() and project_id(path) == file.name and path.is_dir() and path.resolve() == path:
                result[file.name] = path
        except (OSError, ValueError, RuntimeError):
            continue
    return result


def launch(folder: Path, launch_id: str):
    # A real console lets the existing Windows relay poll the keyboard and handle mobile approvals.
    # Open the web UI as a local start does: it starts Chrome when it is closed, and Chrome loads the bridge
    # extension, which connects and opens the chat tab. Without it the relay only copies messages to the clipboard.
    executable = Path(sys.executable)
    if executable.name.lower() == "pythonw.exe":
        executable = executable.with_name("python.exe")
    return subprocess.Popen(
        [str(executable), "-I", "-m", "win_gemini_cli", "--cwd", str(folder), "--mode", "tiered"],
        env={**os.environ, "CHATCODE_LAUNCH_ID": launch_id},
        cwd=Path(sys.executable).parent, creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
    )


def legacy_session(item: SessionInfo) -> SessionInfo | None:
    """Find a pre-Remote Windows relay's UI only among loopback listeners owned by its registered PID."""
    if sys.platform != "win32" or not item.bridge_port:
        return None
    try:
        netstat = Path(os.environ["SystemRoot"]) / "System32" / "netstat.exe"
        rows = subprocess.check_output([str(netstat), "-ano", "-p", "tcp"], timeout=3,
                                       creationflags=subprocess.CREATE_NO_WINDOW).decode(errors="replace")
    except (OSError, subprocess.SubprocessError):
        return None
    for row in rows.splitlines():
        fields = row.split()
        if len(fields) != 5 or fields[-1] != str(item.pid) or fields[2] != "0.0.0.0:0":
            continue
        host, _, value = fields[1].partition(":")
        if host != "127.0.0.1" or not value.isdigit() or int(value) == item.bridge_port:
            continue
        conn = http.client.HTTPConnection(host, int(value), timeout=1)
        try:
            conn.request("GET", "/api/chat?since=2147483647")
            reply = conn.getresponse()
            if reply.status != 200:
                continue
            pair = json.loads(reply.read(262144))["status"]["pair"]
            if pair["tag"] == item.tag and pair["port"] == item.bridge_port:
                key = hashlib.sha256(f"{item.pid}:{item.tag}:{value}".encode()).hexdigest()[:32]
                return replace(item, shared_port=int(value), share_id=key)
        except (OSError, http.client.HTTPException, KeyError, ValueError, TypeError):
            continue
        finally:
            conn.close()
    return None
