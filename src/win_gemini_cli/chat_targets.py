"""The chats chatcode can type into, picked in the web UI's chat view and remembered between runs."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

SELECTOR_KEYS = ("composer", "send", "reply", "user", "busy")
MAX_SELECTOR = 500


@dataclass(frozen=True)
class ChatTarget:
    """Where messages go: a chat site the extension types into, or the clipboard."""

    id: str  # "gemini", "chatgpt", "claude", "custom" or "clipboard"
    name: str
    provider: str  # "gemini" (src/neon.js), "web" (src/web-chat.js) or "clipboard"
    url: str | None = None
    selectors: dict[str, str] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        data: dict[str, Any] = {"target": self.id}
        if self.id == "custom":
            data.update(url=self.url, selectors=dict(self.selectors))
        return data


# Each site's page as it was when checked. A site that changes its page needs its selectors updated here; until
# then the web UI's "Other website" option takes selectors of the user's own.
BUILT_IN: dict[str, ChatTarget] = {
    "gemini": ChatTarget("gemini", "Gemini", "gemini"),
    # Checked on chatgpt.com, signed out, in Dec 2026: a textarea, one button that turns from "Send message" into
    # "Stop generating", and turns marked with data-message-role. The data-message-author-role and data-testid
    # names are those of the signed-in page in 2025. Signed in, in Dec 2026: a ProseMirror message box, turns keyed by
    # prompt id with the user's bubble and the answer marked inside each (src/web-chat.js follows those turns by key).
    "chatgpt": ChatTarget("chatgpt", "ChatGPT", "web", "https://chatgpt.com/", {
        "composer": '#prompt-textarea, textarea[name="prompt"], div.ProseMirror[contenteditable="true"]',
        "send": 'button[data-composer-submit], button[data-testid="send-button"], #composer-submit-button',
        "reply": '[data-message-role="assistant"], [data-message-author-role="assistant"], '
                 '[data-chatgpt-assistant-response] [data-markdown-text-style="assistant-message"]',
        "user": '[data-message-role="user"], [data-message-author-role="user"], '
                '[data-accepted-prompt-id] [data-user-message-bubble="true"]',
        "busy": 'button[data-stop-generating], button[data-testid="stop-button"], '
                '[data-message-role="assistant"] [aria-busy="true"]',
    }),
    # claude.ai's signed-in page as of 2025; it shows only a sign-in page to a signed-out browser.
    "claude": ChatTarget("claude", "Claude", "web", "https://claude.ai/new", {
        "composer": 'div.ProseMirror[contenteditable="true"]',
        "send": 'button[aria-label="Send message" i]',
        "reply": "[data-is-streaming]",
        "user": '[data-testid="user-message"]',
        "busy": '[data-is-streaming="true"], button[aria-label="Stop response" i]',
    }),
    # Checked on grok.com, signed out, in Dec 2026: a rich-text message box and a send button with a test id. Signed
    # out, Grok asks you to sign up instead of answering, so its answers are found as on any unknown site
    # (src/web-chat.js): the conversation turn (role="article") after your message.
    "grok": ChatTarget("grok", "Grok", "web", "https://grok.com/", {
        "composer": 'div[contenteditable="true"][data-query-bar-editor], div.ProseMirror[contenteditable="true"]',
        "send": 'button[data-testid="chat-submit"]',
    }),
    # chat.deepseek.com shows only a sign-in page to a signed-out browser, so nothing more could be checked: its page
    # is worked out as on any unknown site, and Enter sends.
    "deepseek": ChatTarget("deepseek", "DeepSeek", "web", "https://chat.deepseek.com/"),
    # Checked on chat.qwen.ai, signed out, in Dec 2026: one textarea ("Ask Qwen") and, once it holds text, a button
    # labelled "Send", which the defaults find. Signed out, Qwen first asks for your age, so its answers were not
    # seen: they are found as on any unknown site.
    "qwen": ChatTarget("qwen", "Qwen", "web", "https://chat.qwen.ai/"),
    "clipboard": ChatTarget("clipboard", "Clipboard", "clipboard"),
}
DEFAULT = BUILT_IN["gemini"]

# What the web UI lists, in order: id, name, and a note shown as the option's tooltip.
CHOICES = [
    ("gemini", "Gemini", "Types into gemini.google.com in a Chrome tab beside chatcode."),
    ("chatgpt", "ChatGPT", "Types into chatgpt.com in a Chrome tab beside chatcode."),
    ("claude", "Claude", "Types into claude.ai in a Chrome tab beside chatcode. Sign in to Claude in Chrome first."),
    ("grok", "Grok", "Types into grok.com in a Chrome tab beside chatcode. Sign in to Grok in Chrome first."),
    ("deepseek", "DeepSeek", "Types into chat.deepseek.com in a Chrome tab beside chatcode. Sign in to DeepSeek in Chrome first."),
    ("qwen", "Qwen", "Types into chat.qwen.ai in a Chrome tab beside chatcode. Sign in to Qwen in Chrome first."),
    ("custom", "Other website…", "Types into the chat at an address you choose. Page selectors are optional."),
    ("clipboard", "Clipboard", "Copies each message for you to paste into any chat."),
]


GEMINI_ORIGIN = "https://gemini.google.com"


def _origin(url: str | None) -> str:
    try:
        parts = urlsplit(url or "")
    except ValueError:
        return ""
    return f"{parts.scheme}://{parts.netloc}".lower() if parts.scheme in {"http", "https"} and parts.netloc else ""


# Each built-in chat site's address, as chrome-extension/src/shared.js lists them for linking chats from its popup.
ORIGINS = {"gemini": GEMINI_ORIGIN, **{key: _origin(target.url) for key, target in BUILT_IN.items() if target.url}}


def target_for_page(url: str, current: ChatTarget | None = None) -> ChatTarget | None:
    """The chat whose site shows ``url``: a built-in one, or ``current`` when it is another website on that site."""
    origin = _origin(url)
    if not origin:
        return None
    if current is not None and current.id == "custom" and _origin(current.url) == origin:
        return current
    return next((BUILT_IN[key] for key, site in ORIGINS.items() if site == origin), None)


def chat_url(value: Any) -> str:
    """An http(s) address without credentials in it, or ValueError."""
    if isinstance(value, str):
        value = value.strip()
        try:
            url = urlsplit(value)
            if (url.scheme in {"http", "https"} and url.hostname and url.username is None and url.password is None
                    and (url.port is None or url.port > 0) and len(value) <= 2000):
                return value
        except ValueError:
            pass
    raise ValueError("Enter the chat's address, starting with https:// (without a user name or password in it).")


def custom_target(url: Any, selectors: Any = None) -> ChatTarget:
    url = chat_url(url)
    chosen: dict[str, str] = {}
    if selectors is not None:
        if not isinstance(selectors, dict):
            raise ValueError("Expected page selectors as an object.")
        for key, value in selectors.items():
            if key not in SELECTOR_KEYS or not isinstance(value, str) or len(value) > MAX_SELECTOR:
                raise ValueError(f"Unknown or overlong page selector: {key}.")
            if value.strip():
                chosen[key] = value.strip()
    return ChatTarget("custom", urlsplit(url).hostname or url, "web", url, chosen)


def parse_target(data: Any) -> ChatTarget:
    """The chat named by the web UI's request (or a saved choice): {"target": id} plus a url for "custom"."""
    if not isinstance(data, dict):
        raise ValueError("Expected a chat to switch to.")
    target = data.get("target")
    if target == "custom":
        return custom_target(data.get("url"), data.get("selectors"))
    if isinstance(target, str) and target in BUILT_IN:
        return BUILT_IN[target]
    raise ValueError("Choose one of the listed chats.")


def load(path: Path) -> ChatTarget:
    """The chat picked last time, or Gemini."""
    try:
        return parse_target(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return DEFAULT


def save(path: Path, target: ChatTarget) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(target.to_json(), indent=2), encoding="utf-8")
    except OSError:
        pass  # the choice still holds for this run
