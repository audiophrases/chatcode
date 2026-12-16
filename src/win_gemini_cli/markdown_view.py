"""A chat's answer, written in Markdown, as HTML for the web UI's chat view.

The Markdown comes from the chat page (chrome-extension/src/markdown.js) or from the chat's own final answer, so it is
treated as untrusted: HTML written in it shows as text, links go only to web and mail addresses, and pictures stay
links, since the web UI loads nothing from other sites. Tables, struck text and line breaks are kept as the chat
showed them.
"""

from __future__ import annotations

from markdown_it import MarkdownIt

_md = MarkdownIt("commonmark", {"html": False, "breaks": True}).enable(["table", "strikethrough"]).disable("image")
_md.validateLink = lambda url: url.strip().lower().startswith(("http://", "https://", "mailto:"))

# markdown-it aligns a table's columns with a style attribute, which the web UI's Content-Security-Policy refuses.
_ALIGN = {"text-align:left": "align-left", "text-align:center": "align-center", "text-align:right": "align-right"}


def markdown_html(text: str) -> str:
    """``text`` (Markdown) as HTML that is safe to put in the chat view."""
    tokens = _md.parse(text)
    for token in tokens:
        if token.type in ("th_open", "td_open") and (style := token.attrs.pop("style", None)):
            if style in _ALIGN:
                token.attrSet("class", _ALIGN[str(style)])
    return _md.renderer.render(tokens, _md.options, {})


def markdown_plain_text(text: str) -> str:
    """Render Markdown as readable plain text for native notifications."""
    parts = []
    lists = []

    def linebreak(count=1):
        if not parts:
            return
        while parts and not parts[-1].strip():
            parts.pop()
        if parts:
            parts.append("\n" * count)

    for token in _md.parse(text):
        kind = token.type
        if kind in ("bullet_list_open", "ordered_list_open"):
            linebreak()
            lists.append(None if kind == "bullet_list_open" else int(token.attrGet("start") or 1))
        elif kind in ("bullet_list_close", "ordered_list_close"):
            lists.pop()
            linebreak(1 if lists else 2)
        elif kind == "list_item_open":
            linebreak()
            number = lists[-1]
            parts.append("  " * (len(lists) - 1) + ("• " if number is None else f"{number}. "))
            if number is not None:
                lists[-1] += 1
        elif kind == "inline":
            links = []
            for child in token.children or []:
                if child.type in ("text", "code_inline"):
                    parts.append(child.content)
                elif child.type in ("softbreak", "hardbreak"):
                    linebreak()
                elif child.type == "link_open":
                    links.append((child.attrGet("href"), len(parts)))
                elif child.type == "link_close" and links:
                    href, start = links.pop()
                    if href and "".join(parts[start:]) != href:
                        parts.append(f" ({href})")
        elif kind in ("paragraph_close", "heading_close"):
            linebreak(1 if lists else 2)
        elif kind in ("fence", "code_block"):
            linebreak()
            parts.append(token.content.rstrip())
            linebreak(2)
        elif kind in ("th_close", "td_close"):
            parts.append(" | ")
        elif kind == "tr_close":
            if parts and parts[-1] == " | ":
                parts.pop()
            linebreak()
        elif kind in ("table_close", "blockquote_close", "hr"):
            linebreak(2)
    return "".join(parts).strip()
