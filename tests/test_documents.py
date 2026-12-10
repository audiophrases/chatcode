import io
from zipfile import ZipFile

import pytest
from PIL import Image

from win_gemini_cli.models import ExecutionContext
from win_gemini_cli.tools import get_tool_map
from win_gemini_cli.tools import archives


@pytest.fixture
def run(tmp_path):
    ctx = ExecutionContext(tmp_path, tmp_path / "captures", tmp_path / "logs")
    return lambda tool, **args: get_tool_map()[tool].handler(args, ctx)


def test_zip_members_are_read_in_memory_and_json_can_be_paged(tmp_path, run, monkeypatch):
    with ZipFile(tmp_path / "data.zip", "w") as archive:
        archive.writestr("a.txt", "a")
        archive.writestr("../fora/lliçó.json", '{"tema":"art"}'.encode("utf-16"))
    listing = run("zip_list", path="data.zip", limit=1)
    assert listing.ok and "Next offset: 1" in listing.output
    assert "lliçó.json" in run("zip_list", path="data.zip", offset=1).output
    result = run("fs_read", path="data.zip", member="../fora/lliçó.json", offset=9, limit=3)
    assert result.ok and result.output.endswith("\nart") and "Next offset: 12" in result.output
    assert not (tmp_path.parent / "fora/lliçó.json").exists()
    assert not run("fs_read", path="data.zip", member="missing").ok
    monkeypatch.setattr(archives, "MAX_MEMBER_BYTES", 4)
    assert not run("fs_read", path="data.zip", member="../fora/lliçó.json").ok


def test_search_reports_skips_and_returns_context_for_large_minified_json(tmp_path, run):
    (tmp_path / "lesson.json").write_text('{"image":"' + 'A' * 1_600_000 + '","answer":"Quatre"}')
    assert "skipped 1 large file" in run("fs_search", path=".", query="Quatre").output
    result = run("fs_search", path="lesson.json", query="Quatre")
    assert result.ok and 'lesson.json:1:' in result.output and '"answer":"Quatre"' in result.output


def test_reordered_slides_and_embedded_image(tmp_path, run):
    path = tmp_path / "quiz.pptx"
    pixels = io.BytesIO()
    Image.new("RGBA", (2600, 1300), (0, 255, 0, 128)).save(pixels, "PNG")
    with ZipFile(path, "w") as z:
        z.writestr("ppt/presentation.xml",
                   '<p xmlns:r="urn:rel"><sldIdLst><sldId r:id="b"/><sldId r:id="a"/></sldIdLst></p>')
        z.writestr("ppt/_rels/presentation.xml.rels", '<rels>'
                   '<r Id="a" Type="urn:rel/slide" Target="slides/slide1.xml"/>'
                   '<r Id="b" Type="urn:rel/slide" Target="/ppt/slides/slide4.xml"/></rels>')
        z.writestr("ppt/slides/slide4.xml", "<slide><p><r><t>Quiz</t></r><r><t> 4</t></r></p></slide>")
        z.writestr("ppt/media/imatge.png", pixels.getvalue())
    slide = run("document_read", path="quiz.pptx")
    assert slide.ok and "Slide 1 of 2" in slide.output and "Quiz 4" in slide.output
    assert not run("document_read", path="quiz.pptx", page=3).ok
    result = run("image_view", path="quiz.pptx", member="ppt/media/imatge.png")
    assert result.ok and len(result.artifacts) == 1
    with Image.open(result.artifacts[0]) as preview:
        assert preview.format == "JPEG" and preview.size == (2048, 1024)
        red, green, blue = preview.getpixel((1, 1))
        assert 120 < red < 135 and green > 250 and 120 < blue < 135
    assert not run("image_view", path="quiz.pptx", member="ppt/presentation.xml").ok


def test_scanned_pdf_from_archive_and_invalid_page(tmp_path, run):
    pdf = io.BytesIO()
    Image.new("RGB", (240, 160), "red").save(pdf, "PDF")
    with ZipFile(tmp_path / "worksheets.zip", "w") as z:
        z.writestr("quiz.pdf", pdf.getvalue())
    args = {"path": "worksheets.zip", "member": "quiz.pdf"}
    text = run("document_read", **args)
    assert text.ok and "Page 1 of 1" in text.output and "image_view" in text.output
    preview = run("image_view", **args)
    assert preview.ok
    with Image.open(preview.artifacts[0]) as image:
        assert image.getpixel((10, 10))[0] > 240
    assert not run("image_view", **args, page=2).ok
    (tmp_path / "broken.pdf").write_bytes(b"not a PDF")
    assert not run("document_read", path="broken.pdf").ok


def test_file_attach_text_validation_and_limits(tmp_path, run):
    good = tmp_path / "build.log"
    good.write_text("line 1\nline 2\n", encoding="utf-8")
    attached = run("file_attach", path="build.log")
    assert attached.ok and attached.artifacts == [str(good)] and attached.previews == [str(good)]

    assert not run("file_attach", path="missing.log").ok
    assert not run("file_attach", path=".").ok

    empty = tmp_path / "empty.txt"
    empty.write_text("", encoding="utf-8")
    assert not run("file_attach", path="empty.txt").ok

    binary = tmp_path / "blob.bin"
    binary.write_bytes(b"abc\x00def")
    assert not run("file_attach", path="blob.bin").ok
