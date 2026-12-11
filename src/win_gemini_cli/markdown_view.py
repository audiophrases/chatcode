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
