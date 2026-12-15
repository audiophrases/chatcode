"""Conversation transcript shared by the relay session and the local web UI.

The relay's main thread records what happens in the conversation and delivers messages typed in the web UI;
the UI's request threads read the transcript and queue those messages. Delivery stays on the main thread, so a
message from the browser never races a tool result for the chat tab or the clipboard.

Tool approvals work the same way: the main thread posts an approval entry and waits, the web UI may leave an
answer for it, and the main thread collects that answer (or the terminal's) and resolves the entry.

Picking another chat in the web UI queues a switch in line with the messages, so a message typed before the switch
still goes to the chat it was typed for, and one typed after it goes to the new chat.
"""

from __future__ import annotations

import base64
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from .markdown_view import markdown_html

MAX_ENTRIES = 200
MAX_TEXT = 20_000
MAX_QUEUED = 10
MAX_IMAGES = 4  # pasted into one message


def answer_visuals(data: dict[str, Any]) -> list[str]:
    """Accept only bounded, embedded raster images. Never pass a chat page URL to a viewer."""
    values = data.get("visuals")
    if not isinstance(values, list):
        return []
    result = []
    left = 4_000_000
    for value in values[:6]:
        if (isinstance(value, str) and len(value) <= left and
                re.fullmatch(r"data:image/(?:jpeg|png|webp|gif);base64,[A-Za-z0-9+/]+={0,2}", value)):
            result.append(value)
            left -= len(value)
    return result


class ChatLog:
    def __init__(self, describe: Callable[[], dict[str, Any]] | None = None) -> None:
        self.describe = describe
        # Set by the relay session: switches its approval mode, raising ValueError for an unknown one.
        self.set_mode: Callable[[str], None] | None = None
        # Set by the relay session: checks the web UI's choice of chat and returns it, raising ValueError if invalid.
        self.check_target: Callable[[Any], Any] | None = None
        # Set by the relay session: turns an image pasted in the web UI into (preview to attach to the message, small
        # JPEG for the chat to show), raising ValueError for one it cannot read.
        self.attach_image: Callable[[bytes], tuple[Path, bytes]] | None = None
        self._lock = threading.Lock()
        self._entries: list[dict[str, Any]] = []
        # Messages as (entry id, text, new chat, None, images to attach), and chat switches as (0, "", False, target, ()).
        self._queued: deque[tuple[int, str, bool, Any, tuple[Path, ...]]] = deque()
        self._answers: dict[int, str] = {}
        self._finish = False  # "Use the answer so far", until the relay acts on it
        self._actions: deque[str] = deque()  # the recovery menu's requests, until the relay acts on them
        # Set by the relay session: the actions it knows (send the last message again, resume the autopilot...).
        self.known_actions: frozenset[str] = frozenset()
        # Set by the relay session: the chat tabs open in Chrome, for linking one to this terminal. Raises ValueError
        # with the reason when it cannot list them. Called on the web UI's request threads.
        self.list_chats: Callable[[], list[dict[str, Any]]] | None = None
        self._link: int | None = None  # the chat tab the web UI asked to link, until the relay links it
        self._next_id = 1
        self._rev = 0

    def _find(self, entry_id: int) -> dict[str, Any] | None:
        for entry in reversed(self._entries):
            if entry["id"] == entry_id:
                return entry
        return None

    def _add(self, role: str, text: str, fields: dict[str, Any]) -> int:
        self._rev += 1
        entry = {"id": self._next_id, "rev": self._rev, "role": role, "time": time.time(),
                 "text": text[:MAX_TEXT], "truncated": len(text) > MAX_TEXT, **fields}
        self._next_id += 1
        self._entries.append(entry)
        del self._entries[:-MAX_ENTRIES]
        if fields.get("visuals"):
            # Bound the transcript on long sessions. Replace entries so open snapshots stay consistent.
            budget = 24_000_000
            for index in range(len(self._entries) - 1, -1, -1):
                old = self._entries[index]
                if old.get("visuals"):
                    budget -= sum(map(len, old["visuals"]))
                    if budget < 0:
                        self._entries[index] = {**old, "visuals": [], "rev": self._rev, "visuals_expired": True}
        return entry["id"]

    def add(self, role: str, text: str = "", **fields: Any) -> int:
        """Record a "user", "assistant", "tool" or "notice" entry and return its id.

        With ``markdown=True`` the text is Markdown, and the entry carries it as HTML too ("html") for the web UI.
        """
        if fields.pop("markdown", False):
            try:
                fields["html"] = markdown_html(text[:MAX_TEXT])
            except Exception:  # an answer that cannot be shown formatted is shown as it is
                pass
        with self._lock:
            return self._add(role, text, fields)

    def update(self, entry_id: int, **fields: Any) -> None:
        with self._lock:
            entry = self._find(entry_id)
            if entry is not None:
                self._rev += 1
                entry.update(fields, rev=self._rev)

    def ask(self, *, options: list[str], web: bool, **fields: Any) -> int:
        """Record a tool call waiting for approval. When ``web``, the web UI may answer with one of ``options``."""
        with self._lock:
            return self._add("approval", "", {"state": "waiting", "options": options, "web": web, **fields})

    def answer(self, entry_id: int, decision: str) -> None:
        """Leave the web UI's answer to a waiting approval for the relay to collect."""
        with self._lock:
            entry = self._find(entry_id)
            if entry is None or entry["role"] != "approval":
                raise ValueError("This approval request is no longer available.")
            if entry["state"] != "waiting" or entry_id in self._answers:
                raise ValueError("This tool call has already been answered.")
            if not entry["web"]:
                raise ValueError("Answer this tool call in the terminal.")
            if decision not in entry["options"]:
                if entry.get("high_danger"):
                    raise ValueError("High-risk tool calls can only be approved in the terminal.")
                raise ValueError("That answer is not available for this tool call.")
            self._answers[entry_id] = decision

    def answer_for(self, entry_id: int) -> str | None:
        """The web UI's answer to an approval, if it has given one."""
        with self._lock:
            return self._answers.pop(entry_id, None)

    def resolve(self, entry_id: int, decision: str, by: str) -> None:
        """Close an approval with the answer that counted; a later web answer is refused."""
        with self._lock:
            self._answers.pop(entry_id, None)
            entry = self._find(entry_id)
            if entry is not None:
                self._rev += 1
                entry.update(state=decision, by=by, rev=self._rev)

    def change_mode(self, mode: Any) -> None:
        if self.set_mode is None:
            raise ValueError("This session cannot change the approval mode.")
        if not isinstance(mode, str):
            raise ValueError("Choose an approval mode.")
        self.set_mode(mode)

    def submit(self, text: str, *, new_chat: bool = False, images: Sequence[bytes] = ()) -> int:
        """Queue a message typed in the web UI, and the images pasted with it, for the relay to deliver."""
        text = text.strip()
        if not text and not new_chat and not images:
            raise ValueError("Type a message first.")
        if len(text) > MAX_TEXT:
            raise ValueError(f"Messages are limited to {MAX_TEXT:,} characters.")
        if len(images) > MAX_IMAGES:
            raise ValueError(f"Attach at most {MAX_IMAGES} images to one message.")
        if images and self.attach_image is None:
            raise ValueError("This session cannot send images.")
        with self._lock:
            if len(self._queued) >= MAX_QUEUED:
                raise ValueError("Earlier messages are still waiting for the terminal. Try again once they are sent.")
        # Outside the lock: reading and scaling a screenshot takes a moment, and the relay polls the transcript.
        attached = [self.attach_image(data) for data in images] if self.attach_image else []
        fields: dict[str, Any] = {"state": "queued", "new_chat": new_chat}
        if attached:
            fields["images"] = ["data:image/jpeg;base64," + base64.b64encode(small).decode("ascii") for _, small in attached]
        with self._lock:
            entry_id = self._add("user", text, fields)
            self._queued.append((entry_id, text, new_chat, None, tuple(path for path, _ in attached)))
            return entry_id

    def change_target(self, data: Any) -> None:
        """Queue the web UI's switch to another chat for the relay to make."""
        if self.check_target is None:
            raise ValueError("This session cannot change the chat.")
        target = self.check_target(data)
        with self._lock:
            if len(self._queued) >= MAX_QUEUED:
                raise ValueError("Earlier messages are still waiting for the terminal. Try again once they are sent.")
            self._queued.append((0, "", False, target, ()))

    def take(self, limit: int | None = None, *, plain: bool = False) -> list[tuple[int, str, bool, tuple[Path, ...]]]:
        """Remove and return the queued messages, oldest first and at most ``limit``, as (entry id, text, new chat,
        images to attach).

        Stops at a queued chat switch: take_switch() returns that. With ``plain``, also at a message for a new chat.
        """
        taken = []
        with self._lock:
            while (self._queued and self._queued[0][3] is None and not (plain and self._queued[0][2])
                   and (limit is None or len(taken) < limit)):
                entry_id, text, new_chat, _, images = self._queued.popleft()
                taken.append((entry_id, text, new_chat, images))
        return taken

    def take_switch(self) -> Any | None:
        """The chat switch next in the queue, removed from it, if it comes before any message."""
        with self._lock:
            if self._queued and self._queued[0][3] is not None:
                return self._queued.popleft()[3]
            return None

    def finish_answer(self) -> None:
        """Ask the relay to take the chat's answer as it stands, without waiting for it to look finished."""
        with self._lock:
            self._finish = True

    def request_action(self, action: Any) -> None:
        """Queue one of the recovery menu's actions for the relay, as a key pressed in the terminal would be."""
        if not isinstance(action, str) or action not in self.known_actions:
            raise ValueError("This session cannot do that.")
        with self._lock:
            if len(self._actions) >= MAX_QUEUED:
                raise ValueError("Earlier requests are still waiting for the terminal. Try again in a moment.")
            self._actions.append(action)

    def take_actions(self) -> list[str]:
        """The recovery menu's requests since the last call, oldest first."""
        with self._lock:
            taken = list(self._actions)
            self._actions.clear()
            return taken

    def chat_tabs(self) -> list[dict[str, Any]]:
        """The chats open in Chrome that the web UI can link to this terminal."""
        if self.list_chats is None:
            raise ValueError("This session cannot link chats.")
        return self.list_chats()

    def link_chat(self, tab_id: Any) -> None:
        """Ask the relay to make the chat in Chrome tab ``tab_id`` this terminal's chat. The latest request counts."""
        if self.list_chats is None:
            raise ValueError("This session cannot link chats.")
        if type(tab_id) is not int:
            raise ValueError("Pick one of the listed chats.")
        with self._lock:
            self._link = tab_id

    def take_link(self) -> int | None:
        """The chat tab the web UI asked to link since the last call, if any."""
        with self._lock:
            tab_id, self._link = self._link, None
            return tab_id

    def take_finish(self) -> bool:
        """Whether "Use the answer so far" was pressed since the last call."""
        with self._lock:
            finish, self._finish = self._finish, False
            return finish

    def pending_target(self) -> Any | None:
        """The chat the latest queued switch goes to, until the relay makes it."""
        with self._lock:
            return next((item[3] for item in reversed(self._queued) if item[3] is not None), None)

    def snapshot(self, since: int = 0) -> dict[str, Any]:
        """Entries added or changed after revision ``since``, plus the current delivery status."""
        status = self.describe() if self.describe is not None else {}
        with self._lock:
            entries = [dict(e) for e in self._entries if e["rev"] > since]
            return {"rev": self._rev, "entries": entries, "status": status}
