"""Page and slide text, and image previews suitable for the Gemini composer."""

from __future__ import annotations

import io
import posixpath
from pathlib import Path
from typing import Any
from uuid import uuid4
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

import pypdfium2 as pdfium
from PIL import Image, ImageOps

from ..models import ExecutionContext, RiskLevel, ToolExecutionOutput, ToolSpec
from .archives import read_member, read_zip_member
from .common import fail, get_int, get_str, resolve_windows_path

PREVIEW_EDGE = 2048
MAX_TEXT_ATTACH_BYTES = 5 * 1024 * 1024
_IMAGE_FORMATS = ("JPEG", "PNG", "WEBP", "GIF", "BMP", "TIFF")
_SOURCE_ARGS = {"path": "file path", "member": "optional exact ZIP member"}


def _page_index(number: int, total: int) -> int:
    if not 1 <= number <= total:
        raise ValueError(f"Requested page/slide {number}; document has {total}.")
    return number - 1


def _slide_text(source: Path | io.BytesIO, number: int) -> tuple[str, int]:
    # Slide filenames do not necessarily follow presentation order after slides are rearranged.
    with ZipFile(source) as pptx:
        deck = ET.fromstring(read_member(pptx, "ppt/presentation.xml"))
        relationships = ET.fromstring(read_member(pptx, "ppt/_rels/presentation.xml.rels"))
        targets = {
            rel.get("Id"): rel.get("Target")
            for rel in relationships
            if rel.get("Type", "").endswith("/slide") and rel.get("TargetMode") != "External"
        }
        slides = deck.findall("./{*}sldIdLst/{*}sldId")
        slide = slides[_page_index(number, len(slides))]
        rel_id = next((v for k, v in slide.attrib.items() if k.endswith("}id")), None)
        target = targets.get(rel_id)
        if not target:
            raise ValueError("Slide relationship is missing.")
        name = posixpath.normpath(posixpath.join("ppt", target)).lstrip("/")
        root = ET.fromstring(read_member(pptx, name))
        lines = []
        for paragraph in root.iterfind(".//{*}p"):
            runs = []
            for node in paragraph.iter():
                tag = node.tag.rsplit("}", 1)[-1]
                if tag == "t":
                    runs.append(node.text or "")
                elif tag == "br":
                    runs.append("\n")
            lines.append("".join(runs))
        return "\n".join(filter(None, lines)), len(slides)


def handle_document_read(args: dict[str, Any], ctx: ExecutionContext) -> ToolExecutionOutput:
    try:
        path = resolve_windows_path(get_str(args, "path", required=True), ctx.cwd)
        member = get_str(args, "member")
        number = get_int(args, "page", 1)
        name = member or path.name
        suffix = Path(name).suffix.lower()
        if suffix == ".pdf":
            with pdfium.PdfDocument(read_zip_member(path, member) if member else path) as pdf:
                total = len(pdf)
                page = pdf[_page_index(number, total)]
                text = page.get_textpage().get_text_bounded().replace("\r\n", "\n")
                text = text.strip() or "(No embedded text on this page. Use image_view to inspect it.)"
            label = "Page"
        elif suffix == ".pptx":
            source = io.BytesIO(read_zip_member(path, member)) if member else path
            text, total = _slide_text(source, number)
            text = text or "(No slide text. Use zip_list for embedded media under ppt/media/.)"
            label = "Slide"
        else:
            return fail("document_read accepts PDF and PPTX files.")
        return ToolExecutionOutput(True, f"{name} — {label} {number} of {total}\n{text}")
    except (OSError, ValueError, RuntimeError, BadZipFile, ET.ParseError) as exc:
        return fail(str(exc))


def _flatten(original: Image.Image) -> Image.Image:
    """An image as a preview: at most PREVIEW_EDGE pixels a side, upright, transparency on white, in RGB."""
    if original.width * original.height > 64_000_000:
        raise ValueError("Image exceeds the 64 megapixel preview limit.")
    original.thumbnail((PREVIEW_EDGE, PREVIEW_EDGE), Image.Resampling.LANCZOS)
    rgba = ImageOps.exif_transpose(original).convert("RGBA")
    preview = Image.new("RGB", rgba.size, "white")
    preview.paste(rgba, mask=rgba.getchannel("A"))
    return preview


def _save_preview(preview: Image.Image, captures_dir: Path) -> Path:
    captures_dir.mkdir(parents=True, exist_ok=True)
    output = captures_dir / f"preview-{uuid4().hex}.jpg"
    try:
        preview.save(output, "JPEG", quality=88)
    except OSError:
        output.unlink(missing_ok=True)
        raise
    return output


def pasted_image(data: bytes, captures_dir: Path, thumbnail_edge: int = 480) -> tuple[Path, bytes]:
    """An image pasted into the web UI's chat box, as a preview to attach to the message the way image_view makes
    them, and a small JPEG of it for the chat to show. Raises ValueError for anything that is not a readable image."""
    try:
        with Image.open(io.BytesIO(data), formats=_IMAGE_FORMATS) as original:
            preview = _flatten(original)
    except (OSError, Image.DecompressionBombError) as exc:
        raise ValueError(f"This is not an image chatcode can read ({exc}).") from None
    output = _save_preview(preview, captures_dir)
    small = preview.copy()
    small.thumbnail((thumbnail_edge, thumbnail_edge), Image.Resampling.LANCZOS)
    thumbnail = io.BytesIO()
    small.save(thumbnail, "JPEG", quality=80)
    return output, thumbnail.getvalue()


def handle_image_view(args: dict[str, Any], ctx: ExecutionContext) -> ToolExecutionOutput:
    try:
        path = resolve_windows_path(get_str(args, "path", required=True), ctx.cwd)
        member = get_str(args, "member")
        number = get_int(args, "page", 1)
        name = member or path.name
        if Path(name).suffix.lower() == ".pdf":
            with pdfium.PdfDocument(read_zip_member(path, member) if member else path) as pdf:
                page = pdf[_page_index(number, len(pdf))]
                size = max(page.get_size())
                if size <= 0:
                    return fail("PDF page has no renderable area.")
                bitmap = page.render(scale=min(3, PREVIEW_EDGE / size))
                try:
                    preview = bitmap.to_pil().convert("RGB")
                finally:
                    bitmap.close()
            name += f" (page {number})"
        else:
            if number != 1:
                return fail("The page argument selects a PDF page. Images use the first frame.")
            source = io.BytesIO(read_zip_member(path, member)) if member else path
            with Image.open(source, formats=_IMAGE_FORMATS) as original:
                preview = _flatten(original)
        output = _save_preview(preview, ctx.captures_dir)
        return ToolExecutionOutput(
            ok=True,
            output=f"{name}: {preview.width}×{preview.height} preview {output.name}, to be attached to this message as an image.",
            artifacts=[str(output)],
            previews=[str(output)],
        )
    except (OSError, ValueError, RuntimeError, BadZipFile, Image.DecompressionBombError) as exc:
        return fail(str(exc))


def handle_file_attach(args: dict[str, Any], ctx: ExecutionContext) -> ToolExecutionOutput:
    try:
        path = resolve_windows_path(get_str(args, "path", required=True), ctx.cwd)
        if not path.exists():
            return fail(f"File does not exist: {path}")
        if not path.is_file():
            return fail(f"Target is not a regular file: {path}")
        size = path.stat().st_size
        if size == 0:
            return fail(f"File is empty: {path.name}")
        if size > MAX_TEXT_ATTACH_BYTES:
            return fail(
                f"File `{path.name}` is {size} bytes, exceeding the {MAX_TEXT_ATTACH_BYTES}-byte attachment limit."
            )
        raw = path.read_bytes()
        if b"\x00" in raw:
            return fail(f"File `{path.name}` appears to contain binary NUL bytes and cannot be attached as text.")
        try:
            raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            return fail(f"File `{path.name}` is not valid UTF-8 text: {exc}")
        return ToolExecutionOutput(
            ok=True,
            output=f"Attached text file `{path.name}` ({size} bytes) to this message.",
            artifacts=[str(path)],
            previews=[str(path)],
        )
    except (OSError, ValueError) as exc:
        return fail(str(exc))


DOCUMENT_TOOLS = [
    ToolSpec(
        name="document_read",
        risk=RiskLevel.READ,
        description="Read embedded text from one PDF page or PowerPoint slide.",
        parameters={**_SOURCE_ARGS, "page": "int=1 (1-based)"},
        handler=handle_document_read,
    ),
    ToolSpec(
        name="image_view",
        risk=RiskLevel.DESKTOP,
        description="Attach an image, a rendered PDF page, or an image inside a ZIP or PPTX.",
        parameters={**_SOURCE_ARGS, "page": "int=1 (1-based PDF page)"},
        handler=handle_image_view,
    ),
    ToolSpec(
        name="file_attach",
        risk=RiskLevel.DESKTOP,
        description="Attach a UTF-8 text or log file to the next message.",
        parameters={"path": "file path"},
        handler=handle_file_attach,
    ),
]
