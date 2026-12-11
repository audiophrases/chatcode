from win_gemini_cli.chat_log import MAX_TEXT, ChatLog
from win_gemini_cli.markdown_view import markdown_html


def test_html_written_in_an_answer_is_shown_as_text():
    html = markdown_html('<script>alert(1)</script>\n\n<img src=x onerror="alert(1)"> and <b>bold</b>')
    assert "<script" not in html and "<img" not in html and "<b>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html and "&lt;b&gt;bold&lt;/b&gt;" in html


def test_only_web_and_mail_links_are_links_and_pictures_are_not_loaded():
    html = markdown_html("[a](https://example.com/x) [b](mailto:me@example.com) [c](javascript:alert(1)) "
                         "[d](/api/repo) [e](data:text/html,hi) <https://example.org> ![f](https://example.com/f.png)")
    assert '<a href="https://example.com/x">a</a>' in html and '<a href="mailto:me@example.com">b</a>' in html
    assert '<a href="https://example.org">https://example.org</a>' in html
    assert "javascript:" not in html.replace("[c](javascript:alert(1))", "")
    for refused in ("[c](javascript:alert(1))", "[d](/api/repo)", "[e](data:text/html,hi)"):
        assert refused in html  # left as the text it was
    assert "<img" not in html and '<a href="https://example.com/f.png">f</a>' in html


def test_tables_struck_text_and_line_breaks_are_kept():
    html = markdown_html("| A | B | C |\n| :---: | ---: | --- |\n| 1 | 2 | ~~3~~ |\n\nline one\nline two")
    assert '<th class="align-center">A</th>' in html and '<td class="align-right">2</td>' in html
    assert "<td><s>3</s></td>" in html and "style=" not in html  # the web UI's CSP refuses style attributes
    assert "<p>line one<br />\nline two</p>" in html


def test_the_chat_log_formats_only_what_it_is_told_is_markdown():
    log = ChatLog()
    log.add("assistant", "# Title\n\n- item", markdown=True)
    log.add("notice", "# not a heading")
    log.add("assistant", "x" * (MAX_TEXT + 10) + " **tail**", markdown=True)
    formatted, notice, long = log.snapshot()["entries"]
    assert formatted["html"] == "<h1>Title</h1>\n<ul>\n<li>item</li>\n</ul>\n" and "markdown" not in formatted
    assert "html" not in notice
    assert long["truncated"] and "tail" not in long["html"]  # formatted as far as it is kept
