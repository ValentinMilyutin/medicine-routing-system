"""Local PDF input with conservative native-text gating and original-page images.

This is a layout heuristic, not a proof that OCR/text extraction is accurate.
Every page is rendered even when native text is usable.  Callers must give each
document its own assets directory, and must route ``requires_vision`` pages to
visual extraction rather than treating their retained text as complete.
"""
from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

import pypdfium2 as pdfium
from pypdf import PdfReader

MAX_INPUT_BYTES = 64 * 1024 * 1024
MAX_NATIVE_STREAM_BYTES = 8 * 1024 * 1024
MAX_NATIVE_CHARS = 200_000
RENDER_SCALE = 2.5  # About 180 dpi for small table cells; caps below still apply.
MAX_RENDER_SIDE = 2400
MAX_RENDER_PIXELS = 6_000_000

REASON_LABELS = {
    "simple_native_text": "Простой текстовый макет; используется текстовый слой PDF",
    "raster_image_present": "На странице есть растровое изображение; требуется визуальная проверка",
    "form_xobject_present": "Есть составной объект PDF, который может содержать таблицу, схему или изображение",
    "unknown_xobject_present": "Обнаружен неподдержанный графический объект PDF",
    "annotations_or_widgets_present": "Есть аннотации или поля формы, не полностью представленные обычным текстом",
    "native_content_stream_limit": "Текстовый поток страницы превышает допустимый размер",
    "vector_graphics_or_table_present": "Есть векторная графика, сетка таблицы или схема",
    "rotated_or_skewed_content": "Есть повёрнутые или наклонённые элементы страницы",
    "inline_raster_image_present": "Встроенное растровое изображение требует визуальной проверки",
    "native_text_limit": "Извлечённый текст страницы превышает допустимый размер",
    "missing_or_sparse_native_text": "Текстовый слой отсутствует или слишком мал; страница может быть сканом",
    "unmapped_native_glyphs": "Некоторые символы текстового слоя не удалось корректно декодировать",
    "unsupported_native_characters": "В текстовом слое есть неподдержанные или служебные символы",
    "columnar_or_borderless_table_layout": "Возможны колонки или таблица без границ; порядок чтения требует проверки",
    "native_parser_page_count_mismatch": "Средства чтения PDF определили разное количество страниц",
    "native_parser_unavailable": "Текстовый анализ PDF недоступен; используются изображения страниц",
    "native_page_extraction_failed": "Не удалось надёжно извлечь текст этой страницы; требуется визуальное распознавание",
}


class PdfInputError(ValueError):
    """The input could not be processed completely within the configured limits."""


def _resolve(obj: Any) -> Any:
    return obj.get_object() if hasattr(obj, "get_object") else obj


def _resource_flags(page: Any) -> list[str]:
    """Images/forms can contain information absent from the native text layer."""
    flags: list[str] = []
    resources = _resolve(page.get("/Resources", {}))
    xobjects = _resolve(resources.get("/XObject", {})) if resources else {}
    for reference in xobjects.values():
        obj = _resolve(reference)
        subtype = str(obj.get("/Subtype", ""))
        if subtype == "/Image":
            flags.append("raster_image_present")
        elif subtype == "/Form":
            # A form may itself contain nested text, drawings, tables or images.
            # We deliberately do not assume it is an unimportant decoration.
            flags.append("form_xobject_present")
        else:
            flags.append("unknown_xobject_present")
    return flags


def _native_page(page: Any) -> tuple[str, list[str]]:
    flags = _resource_flags(page)
    if page.get("/Annots"):
        flags.append("annotations_or_widgets_present")
    contents = page.get_contents()
    if contents is not None:
        data = contents.get_data()
        if len(data) > MAX_NATIVE_STREAM_BYTES:
            return "", flags + ["native_content_stream_limit"]
        paint_ops = {b"S", b"s", b"f", b"F", b"f*", b"B", b"B*", b"b", b"b*", b"sh"}
        for operands, operator in contents.operations:
            if operator in paint_ops:
                flags.append("vector_graphics_or_table_present")
            if operator in {b"Tm", b"cm"} and len(operands) >= 4:
                if abs(float(operands[1])) > 0.001 or abs(float(operands[2])) > 0.001:
                    flags.append("rotated_or_skewed_content")
            if operator in {b"BI", b"INLINE IMAGE"}:
                flags.append("inline_raster_image_present")
    text = page.extract_text(extraction_mode="layout") or ""
    if "\x00" in text:
        flags.append("unsupported_native_characters")
    text = text.replace("\x00", "").strip()
    if len(text) > MAX_NATIVE_CHARS:
        return "", flags + ["native_text_limit"]
    significant = "".join(char for char in text if not char.isspace())
    words = re.findall(r"\w+", text, flags=re.UNICODE)
    if len(significant) < 40 or len(words) < 6:
        flags.append("missing_or_sparse_native_text")
    if "\ufffd" in text or re.search(r"\(cid:\d+\)", text):
        flags.append("unmapped_native_glyphs")
    if any((ord(char) < 32 and char not in "\n\r\t") or 0xE000 <= ord(char) <= 0xF8FF for char in text):
        flags.append("unsupported_native_characters")
    # Borderless tables and multi-column layouts need a visual reading-order check.
    gapped_lines = sum(bool(re.search(r"\S {4,}\S", line.strip())) for line in text.splitlines())
    if gapped_lines >= 2:
        flags.append("columnar_or_borderless_table_layout")
    return text, list(dict.fromkeys(flags))


def _render_page(page: Any, destination: Path) -> None:
    width, height = page.get_size()
    if not all(math.isfinite(value) and value > 0 for value in (width, height)):
        raise PdfInputError("Invalid PDF page dimensions")
    scale = min(
        RENDER_SCALE,
        MAX_RENDER_SIDE / max(width, height),
        math.sqrt(MAX_RENDER_PIXELS / (width * height)),
    )
    # Account for PDFium's integer rounding of raster dimensions.
    while math.ceil(width * scale) * math.ceil(height * scale) > MAX_RENDER_PIXELS:
        scale *= 0.999
    bitmap = None
    source = image = None
    try:
        bitmap = page.render(scale=scale)
        source = bitmap.to_pil()
        image = source.convert("RGB")  # Detach from the native bitmap before closing it.
        if max(image.size) > MAX_RENDER_SIDE or image.width * image.height > MAX_RENDER_PIXELS:
            raise PdfInputError("Rendered page exceeds raster limits")
        image.save(destination, format="PNG")
    finally:
        if image is not None:
            image.close()
        if source is not None:
            source.close()
        if bitmap is not None:
            bitmap.close()


def _fallback_text(page: Any) -> str:
    textpage = None
    try:
        textpage = page.get_textpage()
        count = min(textpage.count_chars(), MAX_NATIVE_CHARS)
        return textpage.get_text_range(count=count).strip() if count else ""
    except Exception:
        return ""
    finally:
        if textpage is not None:
            textpage.close()


def extract_pdf(path: Path, assets_dir: Path, *, max_pages: int = 100) -> list[dict]:
    """Return all PDF pages, with a PNG and an explicit visual-extraction decision.

    Limits are checked before rendering.  Over-limit/invalid inputs raise
    ``PdfInputError`` instead of silently truncating the document.  The native
    parser is best-effort; a parser failure still permits PDFium-rendered pages,
    but every affected page is marked for visual extraction.
    """
    if isinstance(max_pages, bool) or not isinstance(max_pages, int) or max_pages < 1:
        raise ValueError("max_pages must be a positive integer")
    path = Path(path).resolve()
    assets_dir = Path(assets_dir).resolve()
    if not path.is_file():
        raise FileNotFoundError(path)
    if path.stat().st_size > MAX_INPUT_BYTES:
        raise PdfInputError(f"PDF exceeds {MAX_INPUT_BYTES} input bytes")
    pdf = None
    try:
        pdf = pdfium.PdfDocument(str(path))
        count = len(pdf)
        if not count:
            raise PdfInputError("PDF has no pages")
        if count > max_pages:
            raise PdfInputError(f"PDF has {count} pages; max_pages is {max_pages}")
        with path.open("rb") as stream:
            reader = None
            parser_reason = ""
            try:
                reader = PdfReader(stream, strict=False)
                if reader.is_encrypted and not reader.decrypt(""):
                    raise PdfInputError("Password-protected PDF is not supported")
                if len(reader.pages) != count:
                    reader = None
                    parser_reason = "native_parser_page_count_mismatch"
            except PdfInputError:
                raise
            except Exception:
                reader = None
                parser_reason = "native_parser_unavailable"
            assets_dir.mkdir(parents=True, exist_ok=True)
            result: list[dict] = []
            for index in range(count):
                page = pdf[index]
                try:
                    image_path = assets_dir / f"page-{index + 1:03d}.png"
                    _render_page(page, image_path)
                    if reader is None:
                        text, flags = _fallback_text(page), [parser_reason]
                    else:
                        try:
                            text, flags = _native_page(reader.pages[index])
                        except Exception:
                            text, flags = _fallback_text(page), ["native_page_extraction_failed"]
                    result.append({
                        "number": index + 1,
                        "text": text,
                        "image_path": image_path,
                        "requires_vision": bool(flags),
                        "reason": "; ".join(REASON_LABELS[flag] for flag in flags)
                        if flags else REASON_LABELS["simple_native_text"],
                    })
                finally:
                    page.close()
            return result
    except PdfInputError:
        raise
    except Exception as error:
        raise PdfInputError(f"PDF extraction could not complete: {type(error).__name__}: {error}") from error
    finally:
        if pdf is not None:
            pdf.close()
