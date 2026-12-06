"""Conversation transcript shared by the relay session and the local web UI.

The relay's main thread records what happens in the conversation and delivers messages typed in the web UI;
the UI's request threads read the transcript and queue those messages. Delivery stays on the main thread, so a
message from the browser never races a tool result for the chat tab or the clipboard.

Tool approvals work the same way: the main thread posts an approval entry and waits, the web UI may leave an
answer for it, and the main thread collects that answer (or the terminal's) and resolves the entry.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any

MAX_ENTRIES = 200
MAX_TEXT = 20_000
MAX_QUEUED = 10


class ChatLog:
    def __init__(self, describe: Callable[[], dict[str, Any]] | None = None) -> None:
        self.describe = describe
        # Set by the relay session: switches its approval mode, raising ValueError for an unknown one.
        self.set_mode: Callable[[str], None] | None = None
        self._lock = threading.Lock()
        self._entries: list[dict[str, Any]] = []
        self._queued: deque[tuple[int, str, bool]] = deque()
        self._answers: dict[int, str] = {}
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
        return entry["id"]

    def add(self, role: str, text: str = "", **fields: Any) -> int:
        """Record a "user", "assistant", "tool" or "notice" entry and return its id."""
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

    def submit(self, text: str, *, new_chat: bool = False) -> int:
        """Queue a message typed in the web UI for the relay to deliver."""
        text = text.strip()
        if not text and not new_chat:
            raise ValueError("Type a message first.")
        if len(text) > MAX_TEXT:
            raise ValueError(f"Messages are limited to {MAX_TEXT:,} characters.")
        with self._lock:
            if len(self._queued) >= MAX_QUEUED:
                raise ValueError("Earlier messages are still waiting for the terminal. Try again once they are sent.")
            entry_id = self._add("user", text, {"state": "queued", "new_chat": new_chat})
            self._queued.append((entry_id, text, new_chat))
            return entry_id

    def take(self, limit: int | None = None) -> list[tuple[int, str, bool]]:
        """Remove and return the queued messages, oldest first and at most ``limit``, as (entry id, text, new chat)."""
        with self._lock:
            count = len(self._queued) if limit is None else min(limit, len(self._queued))
            return [self._queued.popleft() for _ in range(count)]

    def snapshot(self, since: int = 0) -> dict[str, Any]:
        """Entries added or changed after revision ``since``, plus the current delivery status."""
        status = self.describe() if self.describe is not None else {}
        with self._lock:
            entries = [dict(e) for e in self._entries if e["rev"] > since]
            return {"rev": self._rev, "entries": entries, "status": status}
