"""Local bridge diagnostics and per-workspace Chrome preferences."""
from __future__ import annotations

import hashlib
import json
import socket
from pathlib import Path
from typing import Any
from uuid import uuid4

from . import __version__, last_chats
from .bridge import BRIDGE_PORT_COUNT, DEFAULT_BRIDGE_PORT
from .sessions import SessionRegistry


def _path(data: Path, folder: Path) -> Path:
    key = hashlib.sha256(last_chats.folder_key(folder).encode()).hexdigest()
    return data / "profiles" / f"{key}.json"


def profile(data: Path, folder: Path) -> dict[str, Any]:
    try:
        record = json.loads(_path(data, folder).read_text(encoding="utf-8"))
        if isinstance(record, dict) and isinstance(record.get("preferred"), str):
            return record
    except (OSError, ValueError):
        pass
    return {}


def remember(data: Path, folder: Path, info: dict[str, Any]) -> None:
    browser = info.get("browser_id")
    if not browser:
        return
    path = _path(data, folder)
    preferred = profile(data, folder).get("preferred")
    if not preferred or info.get("takeover"):
        preferred = browser
    record = dict(preferred=preferred, browser_id=browser, first_port=info.get("first_port"))
    temp = path.with_suffix(f".{uuid4().hex}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp.write_text(json.dumps(record), encoding="utf-8")
        temp.replace(path)
    except OSError:
        pass


def _listening(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.25):
            return True
    except OSError:
        return False


def report(data: Path, cwd: Path) -> str:
    sessions = SessionRegistry(data / "sessions").others()
    lines = [f"ChatCode {__version__} diagnostics", f"Active sessions: {len(sessions)}"]
    folders = {last_chats.folder_key(cwd): cwd}
    ports = set(range(DEFAULT_BRIDGE_PORT, DEFAULT_BRIDGE_PORT + BRIDGE_PORT_COUNT))
    for item in sessions:
        if item.bridge_port and 0 < item.bridge_port <= 65535:
            ports.add(item.bridge_port)
        folders[last_chats.folder_key(Path(item.folder))] = Path(item.folder)
    listening = sorted(port for port in ports if _listening(port))
    lines.append("Listening on loopback (default and registered ports): " + (", ".join(map(str, listening)) or "none"))
    for item in sessions:
        lines.append(f"{item.tag} | PID {item.pid} | {item.folder} | port {item.bridge_port or 'off'}")
        if item.bridge_port and item.bridge_port not in listening:
            lines.append("  Registered bridge is not listening.")
        if item.browser_id:
            lines.append(f"  Session reports browser_id={item.browser_id} first_port={item.first_port or 'unknown'}")
        else:
            lines.append("  No connected profile reported.")
        first = profile(data, Path(item.folder)).get("first_port")
        if item.bridge_port and not item.browser_id and isinstance(first, int) and not first <= item.bridge_port < first + BRIDGE_PORT_COUNT:
            lines.append(f"  Last known range {first}-{min(first + BRIDGE_PORT_COUNT - 1, 65535)} excludes this port. "
                         "Check First port in the extension.")
    for folder in folders.values():
        saved = profile(data, folder)
        chat = last_chats.load(data / "last-chats.json", folder)
        lines.append(f"{folder} | last chat: {chat.target.name + ' ' + chat.tag if chat else 'none'}")
        if saved:
            lines.append(f"  Preferred: {saved['preferred']} | last known browser_id={saved.get('browser_id')} "
                         f"first_port={saved.get('first_port') or 'unknown'}")
    return "\n".join(lines)
