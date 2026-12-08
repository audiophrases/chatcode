"""The conversation each folder's terminal used last, so that a later run in that folder can carry on there."""

from __future__ import annotations

import contextlib
import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from . import chat_targets
from .chat_targets import ChatTarget

MAX_FOLDERS = 100
MAX_TITLE = 300
_NEW_GEMINI_CHAT = re.compile(r"^(/u/\d+)?/app/?$")  # a blank new chat: it has no address of its own yet


@dataclass(frozen=True)
class LastChat:
    """A conversation, by its address: it can be opened again after its tab was closed."""

    target: ChatTarget
    url: str  # the conversation's address
    title: str = ""
    tag: str = ""  # the session tag the chat was given
    at: float = 0.0  # when the terminal last used it (time.time())

    @property
    def chat_path(self) -> str:
        """The conversation as the autopilot and the extension name it: its path on Gemini, else its address."""
        return urlsplit(self.url).path if self.target.provider == "gemini" else self.url


def conversation_url(target: ChatTarget, chat_path: str | None) -> str | None:
    """The address of the conversation at ``chat_path``, or None for a new chat that has no address yet."""
    path = chat_path or ""
    if target.provider == "gemini":
        if not path.startswith("/") or _NEW_GEMINI_CHAT.match(urlsplit(path).path):
            return None
        return chat_targets.GEMINI_ORIGIN + urlsplit(path).path
    if target.provider != "web" or not target.url:
        return None
    try:
        page, start = urlsplit(path), urlsplit(target.url)
    except ValueError:
        return None
    if chat_targets._origin(path) != chat_targets._origin(target.url):
        return None
    if page.path.rstrip("/") == start.path.rstrip("/"):
        return None  # the site's new-chat page
    return urlunsplit((page.scheme, page.netloc, page.path, page.query, ""))


def same_page(a: str, b: str) -> bool:
    """Whether two addresses show the same conversation: the same site and path, whatever the query or fragment."""
    try:
        first, second = urlsplit(a), urlsplit(b)
    except ValueError:
        return False
    return (chat_targets._origin(a) == chat_targets._origin(b) != ""
            and first.path.rstrip("/") == second.path.rstrip("/"))


def folder_key(folder: Path) -> str:
    """A folder as the file keys it: Windows paths compare without regard to case."""
    return os.path.normcase(os.path.normpath(str(folder)))


def _read(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    folders = data.get("folders") if isinstance(data, dict) else None
    return folders if isinstance(folders, dict) else {}


def _parse(entry: Any) -> LastChat | None:
    if not isinstance(entry, dict):
        return None
    try:
        target = chat_targets.parse_target(entry.get("target"))
        url = chat_targets.chat_url(entry.get("url"))
    except ValueError:
        return None
    if target.provider == "clipboard" or conversation_url(target, LastChat(target, url).chat_path) is None:
        return None
    title, tag, at = entry.get("title"), entry.get("tag"), entry.get("at")
    return LastChat(
        target=target, url=url,
        title=title[:MAX_TITLE] if isinstance(title, str) else "",
        tag=tag if isinstance(tag, str) else "",
        at=float(at) if isinstance(at, (int, float)) and not isinstance(at, bool) else 0.0,
    )


def load(path: Path, folder: Path) -> LastChat | None:
    """The conversation the terminal in ``folder`` used last, or None."""
    return _parse(_read(path).get(folder_key(folder)))


def save(path: Path, folder: Path, chat: LastChat) -> None:
    """Keep ``chat`` as the conversation of ``folder``, and the most recent folders' ones."""
    folders = _read(path)
    key = folder_key(folder)
    folders.pop(key, None)
    folders[key] = {"folder": Path(folder).as_posix(), "target": chat.target.to_json(), "url": chat.url,
                    "title": chat.title[:MAX_TITLE], "tag": chat.tag, "at": chat.at or time.time()}
    if len(folders) > MAX_FOLDERS:
        by_age = sorted(folders, key=lambda name: folders[name].get("at", 0) if isinstance(folders[name], dict) else 0)
        for name in by_age[: len(folders) - MAX_FOLDERS]:
            del folders[name]
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(json.dumps({"folders": folders}, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, path)
    except OSError:
        with contextlib.suppress(OSError):
            temporary.unlink(missing_ok=True)  # the chat still counts for this run
