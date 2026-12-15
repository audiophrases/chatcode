"""Browser delivery for opt-in web chat and Gemini sessions."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import time
from uuid import uuid4
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .bridge import BridgeError, BrowserBridge
from .chat_targets import BUILT_IN, ChatTarget

NEON_FEATURE = "neon"
WEB_CHAT_FEATURE = "web_chat"
# Extension 0.8+: chat pages report what they see while the answer is awaited (chat_progress events), and
# chat.finish takes the answer shown so far.
PROGRESS_FEATURE = "chat_progress"
RETRIEVE_FEATURE = "chat_retrieve"
# A watch that has said nothing for this long has stopped: chat pages report every 2 seconds.
PROGRESS_SILENCE_SEC = 10.0
# A watch silent this long has stalled for good, as far as the phone's alerts go: Chrome slows the timers of a
# minimised window to once a minute, so a shorter silence can be only that.
STALL_ALERT_SEC = 180.0
# Looking for the answer to a message whose delivery went wrong, without sending it again: every 30 seconds for 20
# minutes. That covers a long answer, and a message the user sent by hand from the box or the clipboard.
RECOVERY_INTERVAL_SEC = 30.0
MAX_RECOVERY_ATTEMPTS = 40
IMAGE_FEATURE = "neon_images"
CHATGPT_IMAGE_FEATURE = "chatgpt_images"
TEXT_ATTACHMENT_FEATURE = "text_attachments"
MAX_IMAGE_BATCH_BYTES = 5 * 1024 * 1024
DEFAULT_MAX_AUTO_TURNS = 0
SEND_TIMEOUT_SEC = 120.0
DUPLICATE_WINDOW_SEC = 120.0
_PARSER_FENCE_LANGS = {"json", "jsonc", "neon-tool", "tool"}
_NEW_CHAT_PATH = re.compile(r"^(/u/\d+)?/app/?$")  # a blank Gemini chat, as in the extension's isNewChatPath
# The tab of a conversation no tab shows, such as one from an earlier run: the extension finds no tab with this id
# (Chrome's TAB_ID_NONE), so it opens the conversation again at its address with the next message.
CLOSED_TAB = -1


_PREVIEW_MIME_BY_SUFFIX: dict[str, str] = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".txt": "text/plain",
    ".log": "text/plain",
    ".md": "text/plain",
    ".markdown": "text/plain",
    ".json": "text/plain",
    ".jsonl": "text/plain",
    ".csv": "text/plain",
    ".tsv": "text/plain",
    ".py": "text/plain",
    ".js": "text/plain",
    ".mjs": "text/plain",
    ".ts": "text/plain",
    ".tsx": "text/plain",
    ".jsx": "text/plain",
    ".html": "text/plain",
    ".css": "text/plain",
    ".xml": "text/plain",
    ".yaml": "text/plain",
    ".yml": "text/plain",
    ".toml": "text/plain",
    ".ini": "text/plain",
    ".cfg": "text/plain",
    ".sh": "text/plain",
    ".ps1": "text/plain",
    ".bat": "text/plain",
    ".sql": "text/plain",
    ".c": "text/plain",
    ".h": "text/plain",
    ".cpp": "text/plain",
    ".hpp": "text/plain",
    ".rs": "text/plain",
    ".go": "text/plain",
    ".java": "text/plain",
}


def preview_mime(path: Path) -> str:
    return _PREVIEW_MIME_BY_SUFFIX.get(path.suffix.lower(), "text/plain")


def _encode_previews(images: tuple[Path, ...]) -> list[dict[str, str]]:
    attachments = []
    remaining = MAX_IMAGE_BATCH_BYTES
    for path in images:
        try:
            with path.open("rb") as stream:
                data = stream.read(remaining + 1)
        except OSError as exc:
            raise BridgeError(f"Cannot open preview {path.name}: {exc}") from exc
        if len(data) > remaining:
            raise BridgeError("These attachments exceed the 5 MiB limit for one message.")
        remaining -= len(data)
        attachments.append({
            "name": path.name,
            "data": base64.b64encode(data).decode("ascii"),
            "mime": preview_mime(path),
        })
    return attachments


def same_chat(expected: str | None, actual: str) -> bool:
    """Whether a Gemini page at ``actual`` shows the conversation last seen at ``expected``.

    A new chat (/app) gets its own path (/app/<id>) once its first message is sent.
    """
    if not expected or expected == actual:
        return True
    return bool(_NEW_CHAT_PATH.match(expected)) and actual.startswith(expected.rstrip("/") + "/")


@dataclass(slots=True)
class SendReceipt:
    """Where a message went: the Gemini tab and the chat inside it."""

    tab_id: int | None
    title: str
    chat_path: str
    submitted: bool
    cleared_draft: str = ""  # chatcode's own message, left unsent in the box by an earlier run, that was replaced
    attached_by: str = ""  # how the chat page took the attachments: "paste", "file input" or "drop"
    # The message was sent with its attachments, but the conversation did not show them in its turn.
    attachments_unconfirmed: bool = False


def reply_to_relay_text(data: dict[str, Any]) -> str:
    """Rebuild Neon's reply from a ``neon_reply`` event as text the relay parser understands.

    The extension sends the rendered text plus the raw contents of each code block; the code blocks are
    fenced again so the parser sees the JSON exactly as Gemini's Copy button would give it.
    """
    blocks: list[str] = []
    for block in data.get("code_blocks") or []:
        if not isinstance(block, dict):
            continue
        code = str(block.get("code") or "").strip()
        if not code:
            continue
        lang = str(block.get("lang") or "").strip().lower()
        blocks.append(f"```{lang if lang in _PARSER_FENCE_LANGS else ''}\n{code}\n```")
    text = str(data.get("text") or "").strip()
    return "\n\n".join([*blocks, text]) if blocks else text


class ChatAutopilot:
    """Route messages to the chat picked for this session: Gemini, another chat site, or the clipboard."""

    def __init__(
        self,
        bridge: BrowserBridge | None,
        *,
        target: ChatTarget | None = None,
        provider: str = "clipboard",
        chat_url: str | None = None,
        selectors: dict[str, str] | None = None,
        enabled: bool = True,
        max_auto_turns: int = DEFAULT_MAX_AUTO_TURNS,
    ) -> None:
        self.bridge = bridge
        if target is None:
            target = (BUILT_IN[provider] if provider in ("gemini", "clipboard")
                      else ChatTarget("custom", "the chat tab", provider, chat_url, dict(selectors or {})))
        self.target = target
        self.pending_delivery: str | None = None
        self.recover_text: str | None = None  # submitted or possibly submitted message whose answer is not consumed
        self.recover_after: float | None = None
        self.recovery_attempts = 0
        self.recovery_error = ""  # why the last look for the answer found none, said once rather than at every look
        self.attempted_prompts: set[str] = set()
        self.sending = False  # a message is being typed into the chat page: not known yet whether it goes through
        self.sent_at = 0.0  # time.monotonic() of the delivery awaiting its answer
        # What the chat page last reported about the answer it awaits, and when (time.monotonic()).
        self.progress: dict[str, Any] | None = None
        self.progress_at = 0.0
        self.enabled = enabled and target.provider != "clipboard"
        self.max_auto_turns = max_auto_turns
        self.auto_turns = 0  # messages sent in a row without the user stepping in
        self.tab_id: int | None = None
        self.tab_title = ""
        self.chat_path: str | None = None
        self.started_at = time.time()
        self._recent_batches: dict[str, tuple[str, float]] = {}
        self._other_chats: dict[str, float] = {}  # tool calls the extension reported from another terminal's chat

    @property
    def provider(self) -> str:
        return self.target.provider

    @property
    def chat_url(self) -> str | None:
        return self.target.url

    @property
    def selectors(self) -> dict[str, str]:
        return self.target.selectors

    @property
    def name(self) -> str:
        return self.target.name

    def switch(self, target: ChatTarget, *, enabled: bool) -> None:
        """Send messages to ``target`` from now on. Its first message starts a new chat there."""
        self.target = target
        self.enabled = enabled and target.provider != "clipboard"
        self.auto_turns = 0
        self.pending_delivery = None
        self.recover_text = None
        self.tab_id, self.tab_title, self.chat_path = None, "", None

    @property
    def available(self) -> bool:
        """The connected extension supports the selected chat adapter and knows which one it is."""
        if self.provider == "clipboard" or self.bridge is None or not self.bridge.is_connected:
            return False
        return (self.bridge.supports(WEB_CHAT_FEATURE if self.provider == "web" else NEON_FEATURE)
                and self.bridge.provider_synced)

    @property
    def active(self) -> bool:
        return self.enabled and self.available

    @property
    def attachment_feature(self) -> str | None:
        if self.provider == "gemini":
            return IMAGE_FEATURE
        if self.provider == "web" and self.target.id == "chatgpt":
            return CHATGPT_IMAGE_FEATURE
        return None

    def text_attachment_budget(self, previews: tuple[Path, ...]) -> int:
        """Bytes available for an automatic result log after explicitly requested attachments."""
        feature = self.attachment_feature
        if not (self.active and self.bridge and feature and self.bridge.supports(feature)
                and self.bridge.supports(TEXT_ATTACHMENT_FEATURE)):
            return 0
        try:
            return max(0, MAX_IMAGE_BATCH_BYTES - sum(path.stat().st_size for path in previews))
        except OSError:
            return 0

    @property
    def extension_too_old(self) -> bool:
        return self.provider != "clipboard" and self.bridge is not None and self.bridge.is_connected and not self.available

    def accepts_reply(self, data: dict[str, Any]) -> bool:
        if self.provider == "web":
            tab = data.get("tab")
            return (isinstance(tab, dict) and data.get("provider") == "web" and self.pending_delivery is not None
                    and data.get("delivery_id") == self.pending_delivery and tab.get("id") == self.tab_id)
        return self.provider == "gemini" and data.get("provider", "gemini") == "gemini"

    def owns_chat(self, data: dict[str, Any]) -> bool:
        """Whether a reply came from this terminal's relay chat: the tab and conversation it last used."""
        if self.provider == "web":
            return self.accepts_reply(data)  # it answered this terminal's own delivery
        tab = data.get("tab") if isinstance(data.get("tab"), dict) else {}
        path = str(data.get("chat_path") or "")
        if self.tab_id is None:
            return False
        if tab.get("id") != self.tab_id:
            # The same conversation, opened in another tab. A blank new chat (/app) names no conversation.
            return bool(self.chat_path) and path == self.chat_path and not _NEW_CHAT_PATH.match(path)
        return same_chat(self.chat_path, path)

    def send(
        self,
        text: str,
        *,
        new_chat: bool = False,
        submit: bool = True,
        timeout: float = SEND_TIMEOUT_SEC,
        images: tuple[Path, ...] = (),
    ) -> SendReceipt:
        """Type ``text`` into the relay chat (or a new chat) and press send, unless ``submit`` is False.

        Raises BridgeError when the extension cannot do it; the caller falls back to the clipboard.
        """
        if self.bridge is None:
            raise BridgeError("The Chrome bridge is off.")
        if not self.active:
            raise BridgeError("The selected browser adapter is unavailable.")
        params: dict[str, Any] = {"text": text, "submit": submit, "timeout_ms": int(timeout * 1000)}
        if images:
            feature = self.attachment_feature
            if feature is None:
                raise BridgeError(f"Use the clipboard for the message and add attachments to {self.name} manually.")
            if not self.bridge.supports(feature):
                raise BridgeError("Reload the updated chatcode bridge extension to send attachments.")
            params["images"] = _encode_previews(images)
        # The same message sent again to the same chat, while the answer to the copy already there is looked for: should
        # this send fail, as while the chat still answers that copy, the looking goes on.
        looking = ((self.recover_after, self.recovery_attempts, self.recovery_error)
                   if self.provider == "web" and submit and not new_chat and self.recover_text == text
                   and self.recover_after is not None else None)
        # The answer awaited before this message: should the page take none of this one ("before-typing"), as while
        # the chat still answers, the page still watches for that answer, and chatcode waits for it again.
        earlier = (self.pending_delivery, self.recover_text, self.recover_after, self.recovery_attempts,
                   self.recovery_error)
        if self.provider == "web":
            if new_chat or submit:
                self.pending_delivery = None
                self.recover_text = None
                self.recover_after = None
                self.recovery_attempts = 0
                self.recovery_error = ""
            if new_chat:
                if self.tab_id is not None and self.tab_id >= 0:
                    params["reuse_tab_id"] = self.tab_id  # its window can show the new chat
                self.tab_id = None
                self.chat_path = None
                self.tab_title = ""
            if not new_chat and self.tab_id is None:
                raise BridgeError(f"No {self.name} chat is open yet: start a new chat to open one.")
            params.update(url=self.chat_url, selectors=self.selectors, delivery_id=uuid4().hex, name=self.name)
        if new_chat:
            params["new_chat"] = True
        elif self.tab_id is not None:
            params["tab_id"] = self.tab_id
            if self.chat_path:
                params["chat_path"] = self.chat_path
        # The extension waits for Gemini to finish any answer in progress before typing, within `timeout`.
        method = "chat.send" if self.provider == "web" else "neon.send"
        prompt_key = hashlib.sha256(text.encode("utf-8")).hexdigest()
        distinct_prompt = prompt_key not in self.attempted_prompts
        self.sending = True  # before recover_text is set: the web UI reads the status from its own thread
        if self.provider == "web" and submit:
            # The answer is recovered below this very message, by its text, with or without its attachments: had they
            # not reached the turn, the answer says so.
            self.recover_text = text
            self.attempted_prompts.add(prompt_key)
        try:
            result = self.bridge.request(method, params, timeout=timeout + 45)
        except BridgeError as exc:
            # Extension 0.9.1+ names the tab the message was meant for: it stays this terminal's chat, so sending
            # again, a new chat, or showing the chat window use that tab rather than another.
            tab = exc.data.get("tab") if isinstance(exc.data.get("tab"), dict) else {}
            if isinstance(tab.get("id"), int):
                self.tab_id, self.tab_title = tab["id"], str(tab.get("title") or "")
                self.chat_path = str(exc.data.get("chat_path") or "") or None
            # The message may be in the chat even so: sent but not seen as sent, left in the box and sent by the user, or
            # pasted from the clipboard. Look for an answer below it from time to time, never sending it again. Not when
            # the page took it back out of the box ("attachments"): it goes again at once, without its files. Not for
            # a message sent before, either, as an answer below that one would do.
            untouched = (self.provider == "web" and submit and not new_chat and exc.data.get("stage") == "before-typing"
                         and (earlier[0] is not None or earlier[2] is not None))
            if untouched:
                (self.pending_delivery, self.recover_text, self.recover_after, self.recovery_attempts,
                 self.recovery_error) = earlier
                if distinct_prompt:
                    self.attempted_prompts.discard(prompt_key)  # never in the chat: sent later, it is new there
            elif self.provider == "web" and submit and distinct_prompt and exc.data.get("stage") != "attachments":
                self.recover_after = time.monotonic() + PROGRESS_SILENCE_SEC
            elif looking is not None:
                self.recover_after, self.recovery_attempts, self.recovery_error = looking
            raise
        finally:
            self.sending = False
        if not isinstance(result, dict) or result.get("submitted") is not submit:
            raise BridgeError("The chat tab did not confirm the requested draft or submission.")
        if images and result.get("image_count") != len(images):
            raise BridgeError(f"The {self.name} tab did not confirm the requested attachments.")
        tab = result.get("tab") if isinstance(result.get("tab"), dict) else {}
        receipt = SendReceipt(
            tab_id=tab.get("id") if isinstance(tab.get("id"), int) else None,
            title=str(tab.get("title") or ""),
            chat_path=str(result.get("chat_path") or ""),
            submitted=result["submitted"],
            cleared_draft=str(result.get("cleared_draft") or ""),
            attached_by=str(result.get("attached_by") or "") if images else "",
            attachments_unconfirmed=bool(images) and result.get("attachments_unconfirmed") is True,
        )
        if receipt.submitted and receipt.tab_id is not None:
            self.tab_id, self.tab_title, self.chat_path = receipt.tab_id, receipt.title, receipt.chat_path or None
            if self.provider == "web":
                self.recover_text = text
                self.pending_delivery = params["delivery_id"]
                self.sent_at = time.monotonic()
                if distinct_prompt or new_chat:
                    self.recover_after = self.sent_at + PROGRESS_SILENCE_SEC
        return receipt

    @property
    def linked(self) -> bool:
        """Whether this terminal has a chat tab: one it typed into, or one the user linked to it."""
        return self.tab_id is not None

    def link(self, tab: dict[str, Any], chat_path: str | None) -> None:
        """Type into the conversation in ``tab`` from now on: an open chat the user linked to this terminal."""
        self.pending_delivery = None
        self.recover_text = None
        self.auto_turns = 0
        self.tab_id = tab.get("id") if isinstance(tab.get("id"), int) else None
        self.tab_title = str(tab.get("title") or "")
        self.chat_path = chat_path or None

    @property
    def closed(self) -> bool:
        """The conversation has no tab until the next message opens it again."""
        return self.tab_id == CLOSED_TAB

    def unlink(self) -> None:
        """Forget the chat tab, closed or linked to another terminal: the next message needs a new chat."""
        self.pending_delivery = None
        self.recover_text = None
        self.tab_id, self.tab_title, self.chat_path = None, "", None

    def note_progress(self, data: dict[str, Any]) -> None:
        """Keep what the chat page reports while it waits for the answer to this terminal's message.

        Reports carry the answer's text only when it changed, so the last text stays until a newer one comes.
        """
        if self.accepts_reply(data):
            earlier = self.progress if self.progress and self.progress.get("delivery_id") == data.get("delivery_id") else {}
            self.progress, self.progress_at = {**earlier, **data}, time.monotonic()

    def waiting(self) -> dict[str, Any] | None:
        """The answer this terminal waits for, as the chat page last described it, or None when nothing is awaited.

        Returns {"seconds": time since the message was sent, "report": the page's last report or None,
        "silent": seconds since that report, "can_finish": whether the extension can take the answer so far}.
        """
        if self.provider != "web" or self.pending_delivery is None:
            return None
        now = time.monotonic()
        report = self.progress if self.progress and self.progress.get("delivery_id") == self.pending_delivery else None
        supported = self.bridge is not None and self.bridge.supports(PROGRESS_FEATURE)
        return {"seconds": max(0.0, now - self.sent_at), "report": report,
                "silent": now - (self.progress_at if report is not None else self.sent_at),
                "can_finish": supported and self.bridge.is_connected, "reports": supported}

    def finish_now(self) -> None:
        """Have the chat page send the answer it shows now, finished or not. It comes back as a chat reply.

        Raises BridgeError if it cannot. The extension then no longer waits for the answer either.
        """
        if self.provider != "web" or self.pending_delivery is None:
            raise BridgeError(f"{self.name} is not answering a message from chatcode.")
        if self.bridge is None or not self.bridge.supports(PROGRESS_FEATURE):
            raise BridgeError("Reload the chatcode bridge extension in chrome://extensions to use the answer so far.")
        self.bridge.request("chat.finish", {"delivery_id": self.pending_delivery}, timeout=20)

    @property
    def can_retrieve(self) -> bool:
        return bool(self.provider == "web" and self.active and self.linked and not self.closed
                    and self.bridge is not None and self.bridge.supports(RETRIEVE_FEATURE)
                    and self.chat_path and self.recover_text)

    @property
    def answer_awaited(self) -> bool:
        """Whether the chat works on a message from this terminal, or chatcode still looks for the answer to one. A
        message typed then would find the chat answering, and chatcode would lose track of that answer: it waits."""
        if self.provider != "web" or not self.active:
            return False
        looking = (self.recover_after is not None and self.can_retrieve
                   and self.recovery_attempts < MAX_RECOVERY_ATTEMPTS)
        return self.sending or self.pending_delivery is not None or looking

    @property
    def retrieve_needed(self) -> bool:
        """Whether the answer has to be retrieved: sending the message failed, or the page awaiting it went quiet.

        While the message is typed in, or the page still reports on its answer, the answer comes by itself.
        """
        if self.sending or not self.can_retrieve:
            return False
        waiting = self.waiting()
        return waiting is None or waiting["silent"] >= PROGRESS_SILENCE_SEC

    def auto_recovery_due(self) -> bool:
        """Poll a possibly submitted turn without resubmitting it."""
        if not self.retrieve_needed or self.recover_after is None or self.recovery_attempts >= MAX_RECOVERY_ATTEMPTS:
            return False
        if time.monotonic() < self.recover_after:
            return False
        self.recovery_attempts += 1
        self.recover_after = time.monotonic() + RECOVERY_INTERVAL_SEC
        return True

    def unsent(self) -> None:
        """The last message never left the chat's message box. Sent again, it is in the chat for the first time, so
        its answer is looked for as for any new message; none can come before that."""
        if self.recover_text:
            self.attempted_prompts.discard(hashlib.sha256(self.recover_text.encode("utf-8")).hexdigest())
        self.recover_after = None

    def retrieve_answer(self) -> dict[str, Any]:
        """Recover the last unconsumed answer without sending another message."""
        if not self.can_retrieve or self.bridge is None:
            raise BridgeError("There is no unanswered relay message to retrieve in this chat.")
        result = self.bridge.request("chat.retrieve", {"tab_id": self.tab_id, "text": self.recover_text,
                                     "selectors": self.selectors}, timeout=25)
        if not isinstance(result, dict) or not isinstance(result.get("text"), str) or not result["text"].strip():
            raise BridgeError("The page did not return an answer.")
        self.pending_delivery = uuid4().hex  # ignore a late reply from the original watch
        return {**result, "provider": "web", "delivery_id": self.pending_delivery}

    def note_reply(self, data: dict[str, Any]) -> None:
        """Follow the chat a reply came from, so the answer to it goes back to the same conversation."""
        self.pending_delivery = None
        self.recover_text = None
        self.recover_after = None
        self.recovery_error = ""
        tab = data.get("tab") if isinstance(data.get("tab"), dict) else {}
        if isinstance(tab.get("id"), int):
            self.tab_id = tab["id"]
            self.tab_title = str(tab.get("title") or "")
            self.chat_path = str(data.get("chat_path") or "") or None

    def is_stale(self, data: dict[str, Any]) -> bool:
        """A reply that finished before this terminal started belongs to an earlier session."""
        finished_ms = data.get("finished_at")
        return isinstance(finished_ms, (int, float)) and finished_ms / 1000 < self.started_at - 1

    def seen_from_other_source(self, raw_json: str | None, source: str) -> bool:
        """True if this tool-call JSON was just handled from the other source.

        With the autopilot on, a user who also clicks Copy in Gemini delivers the same JSON twice: once from
        the Gemini tab and once from the clipboard. Repeats from the same source still run, because Neon may
        legitimately retry an identical call.
        """
        if not raw_json:
            return False
        key = _batch_key(raw_json)
        now = self._expire()
        previous = self._recent_batches.get(key)
        if previous is not None and (previous[0] != source or (self.provider == "web" and source == "clipboard")):
            return True
        self._recent_batches[key] = (source, now)
        return False

    def recently_handled(self, raw_json: str | None) -> bool:
        """True if this tool-call JSON was handled here moments ago, from either source."""
        self._expire()
        return bool(raw_json) and _batch_key(raw_json) in self._recent_batches

    def note_other_chat(self, raw_json: str | None) -> None:
        """Remember tool calls the extension reported from another terminal's chat, for when they are copied."""
        if raw_json:
            self._other_chats[_batch_key(raw_json)] = self._expire()

    def from_other_chat(self, raw_json: str | None) -> bool:
        self._expire()
        return bool(raw_json) and _batch_key(raw_json) in self._other_chats

    def _expire(self) -> float:
        now = time.monotonic()
        self._recent_batches = {k: v for k, v in self._recent_batches.items() if now - v[1] < DUPLICATE_WINDOW_SEC}
        self._other_chats = {k: t for k, t in self._other_chats.items() if now - t < DUPLICATE_WINDOW_SEC}
        return now


def _batch_key(raw_json: str) -> str:
    try:
        canonical = json.dumps(json.loads(raw_json), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    except (ValueError, TypeError):
        canonical = raw_json.strip()
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class GeminiAutopilot(ChatAutopilot):
    """Compatibility entry point for callers explicitly selecting the Gemini adapter."""

    def __init__(self, bridge: BrowserBridge | None, *, enabled: bool = True, max_auto_turns: int = DEFAULT_MAX_AUTO_TURNS):
        super().__init__(bridge, provider="gemini", enabled=enabled, max_auto_turns=max_auto_turns)
