"""The chatcode terminals running on this computer, and the session tag that names each one.

Every terminal watches the same clipboard, and the Chrome extension reports every relay reply to every
terminal it is connected to. The chat therefore puts the terminal's session tag in its tool-call JSON, and
each terminal leaves the calls tagged for another running terminal alone.

Each terminal also has a color, shown on its web UI, on its chat's tab in Chrome and in the extension's popup, so the
user can tell at a glance which chat works for which terminal.

A running terminal registers itself with a small JSON file that it keeps open until it exits. Windows
cannot delete a file that another process holds open, so a file that can be deleted belonged to a terminal
that has exited: it is removed on sight.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from collections.abc import Iterable
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import IO, Any
from uuid import uuid4


@dataclass(frozen=True, slots=True)
class SessionInfo:
    """One running terminal: its tag, the folder it works in and the port the extension reaches it on."""

    tag: str
    folder: str
    pid: int
    bridge_port: int | None = None
    color: str = ""
    browser_id: str = ""
    first_port: int | None = None
    shared_port: int | None = None
    share_id: str = ""
    legacy: bool = False


# The colors terminals get, named as Chrome names its tab groups' colors: a terminal's chat tab joins a tab group
# of the terminal's color. Red is kept for mistakes, such as a chat set up for another terminal, and grey for chats
# that no terminal uses.
COLORS = ("green", "blue", "purple", "orange", "cyan", "pink", "yellow")
# How the web UI and the extension (chrome-extension/src/shared.js) draw them.
COLOR_HEX = {"green": "#16a34a", "blue": "#2563eb", "purple": "#9333ea", "orange": "#ea580c", "cyan": "#0891b2",
             "pink": "#db2777", "yellow": "#ca8a04"}


def session_color(tag: str, taken: Iterable[str] = ()) -> str:
    """The color of the terminal tagged ``tag``.

    Like the tag, it stays the same after a restart. It differs from the other running terminals' colors while
    there are colors left.
    """
    used = set(taken)
    start = int(hashlib.sha1(tag.encode("utf-8")).hexdigest(), 16) % len(COLORS)
    for step in range(len(COLORS)):
        color = COLORS[(start + step) % len(COLORS)]
        if color not in used:
            return color
    return COLORS[start]


def session_tag(folder: Path, taken: Iterable[str] = ()) -> str:
    """A short tag for a terminal working in ``folder``.

    It is readable (the folder's name) and stays the same after a restart, so a chat that already uses it
    keeps working. A second terminal in the same folder gets a numbered tag.
    """
    name = re.sub(r"[^a-z0-9]+", "-", folder.name.lower()).strip("-")[:20].strip("-") or "folder"
    digest = hashlib.sha1(os.path.normcase(str(folder)).encode("utf-8")).hexdigest()[:4]
    used = set(taken)
    tag, number = f"{name}-{digest}", 2
    while tag in used:
        tag, number = f"{name}-{digest}-{number}", number + 1
    return tag


def _still_running(path: Path) -> bool:
    """Whether the terminal that wrote ``path`` still runs. The file of one that has exited is removed."""
    if sys.platform == "win32":
        try:
            path.unlink()  # refused while the terminal that wrote it holds it open
        except PermissionError:
            return True
        except OSError:
            pass
        return False
    try:
        os.kill(int(json.loads(path.read_text(encoding="utf-8"))["pid"]), 0)
    except ProcessLookupError:
        path.unlink(missing_ok=True)
        return False
    except PermissionError:
        return True  # it runs as another user
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return True


def _read(path: Path) -> SessionInfo | None:
    try:
        data: Any = json.loads(path.read_text(encoding="utf-8"))
        port, color = data.get("bridge_port"), data.get("color")
        return SessionInfo(
            tag=str(data["tag"]),
            legacy="shared_port" not in data,
            shared_port=data.get("shared_port"),
            share_id=str(data.get("share_id") or ""),
            folder=str(data["folder"]),
            pid=int(data["pid"]),
            bridge_port=port if isinstance(port, int) else None,
            color=color if color in COLORS else "",
            browser_id=str(data.get("browser_id") or ""),
            first_port=data.get("first_port") if isinstance(data.get("first_port"), int) else None,
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None  # unreadable, or being rewritten right now


class SessionRegistry:
    """This terminal's entry in the shared folder of running terminals, and a view of the others."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.info: SessionInfo | None = None
        self._path: Path | None = None
        self._handle: IO[str] | None = None

    def register(self, folder: Path, bridge_port: int | None = None) -> SessionInfo:
        """Pick this terminal's tag (unique among the running terminals) and color, and announce them."""
        others = self.others()
        tag = session_tag(folder, {other.tag for other in others})
        self.info = SessionInfo(tag=tag, folder=folder.as_posix(), pid=os.getpid(), bridge_port=bridge_port,
                                color=session_color(tag, {other.color for other in others}))
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            self._path = self.directory / f"{os.getpid()}-{uuid4().hex[:8]}.json"
            self._handle = self._path.open("w", encoding="utf-8")
        except OSError:
            self._path = self._handle = None  # the tag still works; other terminals just cannot see this one
        self._write()
        return self.info

    def update(self, **changes: Any) -> None:
        """Change what the other terminals see, for example the folder after [c]."""
        if self.info is not None:
            self.info = replace(self.info, **changes)
            self._write()

    def _write(self) -> None:
        if self._handle is None or self.info is None:
            return
        try:
            self._handle.seek(0)
            self._handle.truncate()
            json.dump(asdict(self.info), self._handle)
            self._handle.flush()
        except (OSError, ValueError):
            pass

    def others(self) -> list[SessionInfo]:
        """The other terminals running now, oldest file name first."""
        try:
            paths = sorted(self.directory.glob("*.json"))
        except OSError:
            return []
        found = []
        for path in paths:
            if path == self._path or not _still_running(path):
                continue
            info = _read(path)
            if info is not None:
                found.append(info)
        return found

    def close(self) -> None:
        """Leave the registry. Safe to call more than once."""
        handle, self._handle = self._handle, None
        path, self._path = self._path, None
        if handle is not None:
            handle.close()
        if path is not None:
            try:
                path.unlink()
            except OSError:
                pass
