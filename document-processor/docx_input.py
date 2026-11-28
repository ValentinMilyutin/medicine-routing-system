"""Bounded, local-only OOXML inspection; never render or execute Word content.

``pages`` is the batch processor's historical unit container. For Word each unit
is an actual direct child of ``w:body`` and ``number`` is its 1-based position,
including empty paragraphs. The final section properties are not a content unit.
The original validated package is returned verbatim for the editable copy; the
extracted text is only a comparison index, not a replacement for that package.
"""

from __future__ import annotations

import io
import math
import posixpath
import re
import stat
import zlib
import warnings
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED, ZipFile

from PIL import Image, ImageOps, UnidentifiedImageError


MAX_DOCX_BYTES = 30 * 1024**2
MAX_PART_BYTES = 16 * 1024**2
MAX_UNCOMPRESSED_BYTES = 64 * 1024**2
MAX_PARTS = 2_000
MAX_XML_ELEMENTS = 300_000
MAX_DOCX_BLOCKS = 10_000
MAX_TEXT_CHARS = 1_000_000
MAX_STYLES = 4_096
MAX_OCR_IMAGES = 20
MAX_OCR_IMAGE_BYTES = 8 * 1024**2
MAX_OCR_INPUT_BYTES = 32 * 1024**2
MAX_OCR_SOURCE_PIXELS = 16_000_000
MAX_OCR_TOTAL_SOURCE_PIXELS = 64_000_000
MAX_OCR_OUTPUT_PIXELS = 6_000_000
MAX_OCR_TOTAL_OUTPUT_PIXELS = 48_000_000
MAX_OCR_OUTPUT_BYTES = 32 * 1024**2
MAX_OCR_SIDE = 2_400
_DRAWING_NS = {"http://schemas.openxmlformats.org/drawingml/2006/main",
               "http://purl.oclc.org/ooxml/drawingml/main"}
_PICTURE_NS = {"http://schemas.openxmlformats.org/drawingml/2006/picture",
               "http://purl.oclc.org/ooxml/drawingml/picture"}
_REL_NS = {"http://schemas.openxmlformats.org/officeDocument/2006/relationships",
           "http://purl.oclc.org/ooxml/officeDocument/relationships"}
_SIGNED_NOTE = ("Обнаружены части электронной подписи. Подпись не проверялась; распознавание изображений "
                "и добавление текста к исходному DOCX отключены, чтобы не нарушить подпись.")
_WORD_NS = {"http://schemas.openxmlformats.org/wordprocessingml/2006/main",
            "http://purl.oclc.org/ooxml/wordprocessingml/main"}
_MAIN_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
_OFFICE_REL_SUFFIX = "/officeDocument"
_ANCILLARY = {"header", "footer", "footnotes", "endnotes", "comments"}
_ANCILLARY_NOTE = "Колонтитулы, сноски или комментарии сохранены в исходном Word, но не включены в сравнение."
_DTD = re.compile(br"<!\s*(?:DOCTYPE|ENTITY)\b", re.I)
_FEATURES = {
    "drawing": "встроенное изображение, диаграмма или другой графический объект",
    "pict": "графический объект старого формата",
    "object": "встроенный объект",
    "altChunk": "вставка внешнего формата",
    "sdt": "элемент управления содержимым",
    "customXml": "обёртка пользовательской XML-разметки",
    "ins": "непринятые исправления",
    "del": "непринятые исправления",
    "moveFrom": "непринятый перенос текста",
    "moveTo": "непринятый перенос текста",
    "fldSimple": "автоматическое поле Word",
    "fldChar": "автоматическое поле Word",
    "instrText": "код автоматического поля Word",
    "footnoteReference": "ссылка на сноску",
    "endnoteReference": "ссылка на концевую сноску",
    "commentReference": "комментарий",
    "numPr": "автоматическая нумерация списка не развёрнута в текст",
    "vanish": "скрытый текст",
    "webHidden": "текст, скрытый в веб-представлении Word",
    "rPrChange": "непринятые изменения оформления",
    "pPrChange": "непринятые изменения оформления",
    "vertAlign": "надстрочные или подстрочные символы",
    "txbxContent": "текстовое поле",
    "subDoc": "составной документ",
    "sym": "символ, заданный кодом шрифта, а не текстом",
    "ptab": "позиционная табуляция",
    "oMath": "формула Office Math",
    "oMathPara": "формула Office Math",
    "AlternateContent": "альтернативные представления содержимого",
}


class DocxInputError(ValueError):
    """The file is unsafe, invalid or outside the documented local limits."""


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _parse_xml(data: bytes, name: str):
    # UTF-16/32 XML may contain NUL bytes between the declaration characters.
    if _DTD.search(data.replace(b"\0", b"")):
        raise DocxInputError(f"{name}: DTD и объявления сущностей не поддерживаются.")
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise DocxInputError(f"{name}: некорректный XML.") from exc
    stack, count = [(root, 0)], 0
    while stack:
        node, depth = stack.pop()
        count += 1
        if count > MAX_XML_ELEMENTS or depth > 100:
            raise DocxInputError(f"{name}: XML превышает предел сложности.")
        stack.extend((child, depth + 1) for child in node)
    return root


def _package(data: bytes) -> tuple[dict[str, bytes], list[str], dict]:
    if data.startswith(bytes.fromhex("D0CF11E0A1B11AE1")):
        raise DocxInputError("Зашифрованный Word или старый формат DOC не поддерживается.")
    try:
        with ZipFile(io.BytesIO(data)) as archive:
            infos = archive.infolist()
            if not 1 <= len(infos) <= MAX_PARTS:
                raise DocxInputError("Пакет Word превышает предел числа частей.")
            names, size = set(), 0
            for info in infos:
                name = info.filename
                segments = PurePosixPath(name).parts
                if (not name or "\\" in name or ":" in name or name.startswith("/") or
                        ".." in segments or name.casefold() in names or "\x00" in name or
                        stat.S_ISLNK(info.external_attr >> 16)):
                    raise DocxInputError("Недопустимые или повторяющиеся имена частей Word.")
                names.add(name.casefold())
                if info.flag_bits & 1:
                    raise DocxInputError("Зашифрованные части Word не поддерживаются.")
                if info.compress_type not in {ZIP_STORED, ZIP_DEFLATED}:
                    raise DocxInputError("Неподдерживаемое сжатие пакета Word.")
                size += info.file_size
                if (info.file_size > MAX_PART_BYTES or size > MAX_UNCOMPRESSED_BYTES or
                        info.file_size > max(1, info.compress_size) * 1_000):
                    raise DocxInputError("Пакет Word превышает предел распакованного размера или сжатия.")
                lower = name.casefold()
                if any(marker in lower for marker in ("vbaproject", "vbadata", "activex/", "embeddings/")):
                    raise DocxInputError("Макросы, ActiveX и вложенные исполняемые/OLE-объекты не поддерживаются.")
            # Never extract ZIP paths to disk; CRC and declared size are checked by read().
            parts = {info.filename: archive.read(info) for info in infos if not info.is_dir()}
    except (BadZipFile, RuntimeError, NotImplementedError, EOFError, zlib.error) as exc:
        raise DocxInputError("Некорректный или зашифрованный пакет DOCX.") from exc
    required = {"[Content_Types].xml", "_rels/.rels", "word/document.xml"}
    if not required <= parts.keys():
        raise DocxInputError("В пакете отсутствуют обязательные части DOCX.")
    roots = {name: _parse_xml(content, name) for name, content in parts.items()
             if name.lower().endswith((".xml", ".rels"))}
    types = roots["[Content_Types].xml"]
    if types.tag != "{http://schemas.openxmlformats.org/package/2006/content-types}Types":
        raise DocxInputError("Некорректная таблица типов частей DOCX.")
    for node in types:
        content_type = node.attrib.get("ContentType", "").casefold()
        if any(marker in content_type for marker in ("macroenabled", "vbaproject", "vbadata", "activex", "oleobject")):
            raise DocxInputError("Формат Word с макросами, ActiveX или OLE не поддерживается.")
    if not any(node.attrib.get("PartName") == "/word/document.xml" and
               node.attrib.get("ContentType") == _MAIN_TYPE for node in types):
        raise DocxInputError("Не подтверждён тип обычного документа DOCX без макросов.")
    # OPC identifies XML by content type, not filename extension. A valid styles
    # or header part may be named *.data; skipping it could hide semantic text.
    defaults = {node.attrib.get("Extension", "").lower(): node.attrib.get("ContentType", "")
                for node in types if _local(node.tag) == "Default"}
    overrides = {node.attrib.get("PartName", "").lstrip("/"): node.attrib.get("ContentType", "")
                 for node in types if _local(node.tag) == "Override"}
    for name, content in parts.items():
        content_type = overrides.get(name, defaults.get(name.rpartition(".")[2].lower(), ""))
        if name not in roots and content_type.lower().endswith(("+xml", "/xml")):
            roots[name] = _parse_xml(content, name)
    root_rels = roots["_rels/.rels"]
    office_rels = [node for node in root_rels if node.attrib.get("Type", "").endswith(_OFFICE_REL_SUFFIX)]
    if (len(office_rels) != 1 or office_rels[0].attrib.get("Target", "").lstrip("/") != "word/document.xml" or
            office_rels[0].attrib.get("TargetMode") == "External"):
        raise DocxInputError("Некорректная связь главной части DOCX.")
    notes = []
    for node in types:
        content_type = node.attrib.get("ContentType", "")
        if any(content_type.endswith(f".{suffix}+xml") for suffix in _ANCILLARY):
            notes.append(_ANCILLARY_NOTE)
    for name, root in roots.items():
        if _local(root.tag) in {"hdr", "ftr", "footnotes", "endnotes", "comments"}:
            notes.append(_ANCILLARY_NOTE)
        if name.lower().endswith(".rels"):
            if root.tag != "{http://schemas.openxmlformats.org/package/2006/relationships}Relationships":
                raise DocxInputError("Некорректная часть связей DOCX.")
            rel_ids = set()
            for rel in root:
                rel_type = rel.attrib.get("Type", "")
                lowered_type = rel_type.casefold()
                if (any(marker in lowered_type for marker in ("vbaproject", "vbadata", "activex", "oleobject")) or
                        lowered_type.endswith(("/package", "/control"))):
                    raise DocxInputError("Макросы, ActiveX и вложенные исполняемые/OLE-объекты не поддерживаются.")
                if rel_type.rsplit("/", 1)[-1] in _ANCILLARY:
                    notes.append(_ANCILLARY_NOTE)
                rel_id = rel.attrib.get("Id")
                if not rel_id or rel_id in rel_ids:
                    raise DocxInputError("Повторяющийся или пустой идентификатор связи DOCX.")
                rel_ids.add(rel_id)
                if rel.attrib.get("TargetMode", "").casefold() == "external":
                    if not rel.attrib.get("Type", "").endswith("/hyperlink"):
                        raise DocxInputError("DOCX содержит внешние ресурсы; их получение запрещено.")
                    notes.append("Внешние гиперссылки сохранены, но не открывались и не сравнивались.")
                else:
                    target = rel.attrib.get("Target", "")
                    base = "" if name == "_rels/.rels" else name.rsplit("/_rels/", 1)[0]
                    resolved = posixpath.normpath(posixpath.join(base, target)).lstrip("/")
                    if (not target or "\\" in target or ":" in target or resolved.startswith("../") or
                            resolved not in parts):
                        raise DocxInputError("Некорректная или отсутствующая внутренняя часть DOCX.")
    for name in parts:
        if re.fullmatch(r"word/(?:header\d*|footer\d*|footnotes|endnotes|comments)\.xml", name):
            notes.append(_ANCILLARY_NOTE)
        if name.startswith(("word/charts/", "word/diagrams/", "word/glossary/")):
            notes.append("Дополнительные графические или служебные части сохранены без автоматического сравнения.")
    return parts, list(dict.fromkeys(notes)), roots


def _visible_text(element, ns: str) -> str:
    pieces = []
    for node in element.iter():
        if node.tag == f"{{{ns}}}t":
            pieces.append(node.text or "")
        elif node.tag == f"{{{ns}}}tab":
            pieces.append("\t")
        elif node.tag == f"{{{ns}}}noBreakHyphen":
            pieces.append("\u2011")
        elif node.tag == f"{{{ns}}}softHyphen":
            pieces.append("\u00ad")
        elif node.tag in {f"{{{ns}}}br", f"{{{ns}}}cr"}:
            pieces.append("\n")
    return "".join(pieces)


def _features(element) -> list[str]:
    notes = [_FEATURES[_local(node.tag)] for node in element.iter() if _local(node.tag) in _FEATURES]
    # Do not silently treat newly encountered, potentially visible XML content as
    # absent. Ordinary formatting/property subtrees do not themselves add text.
    allowed = {"p", "r", "t", "tab", "br", "cr", "noBreakHyphen", "softHyphen", "hyperlink",
               "bookmarkStart", "bookmarkEnd", "proofErr", "permStart", "permEnd",
               "lastRenderedPageBreak", "tbl", "tr", "tc"}
    properties = {"pPr", "rPr", "tblPr", "tblGrid", "trPr", "tcPr"}
    pending = [element]
    while pending:
        node = pending.pop()
        local = _local(node.tag)
        namespace = node.tag.removeprefix("{").rsplit("}", 1)[0]
        if local in properties and namespace in _WORD_NS:
            continue
        if ((local not in allowed or namespace not in _WORD_NS) and local not in _FEATURES):
            notes.append(f"Нестандартный элемент Word ({local}) сохранён без полного извлечения.")
        pending.extend(node)
    return list(dict.fromkeys(notes))


def _table(element, ns: str) -> tuple[list[list[str]], int, list[str]]:
    q = lambda name: f"{{{ns}}}{name}"
    rows, headers, notes = [], 0, []
    for row in element.findall(q("tr")):
        cells = []
        for cell in row.findall(q("tc")):
            cells.append("\n".join(_visible_text(p, ns) for p in cell.iter(q("p"))))
        rows.append(cells)
        if len(rows) == headers + 1 and row.find(f"{q('trPr')}/{q('tblHeader')}") is not None:
            headers += 1
    if not rows or not rows[0] or any(len(row) != len(rows[0]) for row in rows):
        notes.append("Непрямоугольная или пустая таблица требует проверки структуры.")
    if any(_local(node.tag) in {"gridSpan", "vMerge", "hMerge", "gridBefore", "gridAfter"}
           for node in element.iter()):
        notes.append("Объединённые или пропущенные ячейки сохранены, но структура не сопоставлялась.")
    if len(list(element.iter(q("tbl")))) > 1:
        notes.append("Вложенная таблица сохранена без автоматического сопоставления структуры.")
    if any(child.tag != q("tr") and _local(child.tag) not in {"tblPr", "tblGrid"} for child in element):
        notes.append("Нестандартные блоки таблицы сохранены без полного извлечения.")
    return rows, min(headers, 4), notes


def _signed_package(parts: dict, roots: dict) -> bool:
    return (any(name.lower().startswith("_xmlsignatures/") for name in parts) or
            any(root.tag == "{http://www.w3.org/2000/09/xmldsig#}Signature" for root in roots.values()) or
            any("digital-signature" in node.attrib.get("ContentType", "").lower() or
                "digital-signature" in node.attrib.get("Type", "").lower()
                for root in roots.values() for node in root))


class _OcrImageSkipped(ValueError):
    pass


def _normalize_raster(raw: bytes, budget: dict) -> bytes:
    """Decode only bounded static raster data, discard metadata and emit RGB PNG."""
    if not raw or len(raw) > MAX_OCR_IMAGE_BYTES:
        raise _OcrImageSkipped("Размер встроенного изображения превышает предел 8 МиБ.")
    budget["input_bytes"] += len(raw)
    if budget["input_bytes"] > MAX_OCR_INPUT_BYTES:
        raise _OcrImageSkipped("Достигнут общий предел байтов изображений для распознавания.")
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(io.BytesIO(raw), formats=["PNG", "JPEG", "BMP"]) as probe:
            width, height = probe.size
            pixels = width * height
            if (not width or not height or max(width, height) > 16_384 or
                    pixels > MAX_OCR_SOURCE_PIXELS):
                raise _OcrImageSkipped("Размер растра превышает безопасный предел для распознавания.")
            if getattr(probe, "is_animated", False):
                raise _OcrImageSkipped("Анимированное изображение сохранено только в исходном Word.")
            ratio = min(1, MAX_OCR_SIDE / max(width, height), math.sqrt(MAX_OCR_OUTPUT_PIXELS / pixels))
            target = (max(1, int(width * ratio)), max(1, int(height * ratio)))
            # Reserve work before decode, including attempts which later fail.
            budget["source_pixels"] += pixels
            budget["output_pixels"] += target[0] * target[1]
            if (budget["source_pixels"] > MAX_OCR_TOTAL_SOURCE_PIXELS or
                    budget["output_pixels"] > MAX_OCR_TOTAL_OUTPUT_PIXELS):
                raise _OcrImageSkipped("Достигнут общий предел пикселей изображений для распознавания.")
            probe.verify()
        with Image.open(io.BytesIO(raw), formats=["PNG", "JPEG", "BMP"]) as image:
            image.thumbnail(target, Image.Resampling.LANCZOS)
            ImageOps.exif_transpose(image, in_place=True)
            with image.convert("RGBA") as rgba, Image.new("RGB", rgba.size, "white") as normalized:
                with rgba.getchannel("A") as alpha:
                    normalized.paste(rgba, mask=alpha)
                output = io.BytesIO()
                normalized.save(output, format="PNG", compress_level=6)
                data = output.getvalue()
    budget["output_bytes"] += len(data)
    if len(data) > MAX_OCR_IMAGE_BYTES or budget["output_bytes"] > MAX_OCR_OUTPUT_BYTES:
        raise _OcrImageSkipped("Нормализованные изображения превышают безопасный предел байтов.")
    return data


def _ocr_rasters(body, parts: dict, roots: dict, assets: Path, max_images: int,
                 hidden_blocks: set[int]) -> tuple[list[dict], dict]:
    """Use only existing, validated image relationships of the main Word part."""
    relationships = roots.get("word/_rels/document.xml.rels")
    images_by_id = {}
    if relationships is not None:
        for rel in relationships:
            if (rel.tag == "{http://schemas.openxmlformats.org/package/2006/relationships}Relationship" and
                    rel.attrib.get("Type", "").endswith("/image") and
                    rel.attrib.get("TargetMode", "").lower() != "external"):
                target = posixpath.normpath(posixpath.join("word", rel.attrib.get("Target", ""))).lstrip("/")
                if target in parts:  # Already checked by _package; never fetch a URI.
                    images_by_id[rel.attrib["Id"]] = target
    result, notes, cache, rejected = [], {}, {}, {}
    budget = {"input_bytes": 0, "output_bytes": 0, "source_pixels": 0, "output_pixels": 0}
    attempts = 0
    blocked_ancestors = {"AlternateContent", "Choice", "Fallback", "grpSp", "wgp", "ins", "del", "moveTo", "moveFrom"}

    def note(number: int, text: str):
        notes.setdefault(number, []).append(text)

    for number, element in enumerate(body, 1):
        if number in hidden_blocks:
            note(number, "Скрытое содержимое блока не предлагается для распознавания и не добавляется как видимый текст.")
            continue
        index = 0
        pending = [(element, ())]
        while pending:
            node, ancestors = pending.pop()
            pending.extend((child, (*ancestors, node)) for child in reversed(list(node)))
            namespace = node.tag.removeprefix("{").rsplit("}", 1)[0]
            if namespace not in _DRAWING_NS or _local(node.tag) != "blip":
                continue
            index += 1
            if len(result) >= max_images or attempts >= MAX_OCR_IMAGES:
                note(number, "Достигнут предел изображений для распознавания; оставшаяся графика сохранена для ручной сверки.")
                return result, notes
            picture = next((parent for parent in reversed(ancestors)
                            if parent.tag in {f"{{{namespace}}}pic" for namespace in _PICTURE_NS}), None)
            drawing = next((parent for parent in reversed(ancestors) if _local(parent.tag) in {"inline", "anchor", "drawing"}), picture)
            if drawing is not None and any(
                    _local(child.tag) in {"docPr", "cNvPr"} and any(
                        _local(attribute) == "hidden" and value.lower() not in {"0", "false", "off"}
                        for attribute, value in child.attrib.items()) for child in drawing.iter()):
                note(number, "Скрытое изображение сохранено только в исходном Word и не предлагается для распознавания.")
                continue
            if (picture is None or list(node) or
                    any(_local(parent.tag) in blocked_ancestors for parent in ancestors) or
                    any(_local(child.tag) == "srcRect" or
                        (_local(child.tag) == "xfrm" and any(child.attrib.get(key, "0") not in {"0", "false", "off"}
                                                             for key in ("rot", "flipH", "flipV")))
                        for child in picture.iter())):
                note(number, "Сложное, обрезанное или преобразованное изображение оставлено для ручной сверки.")
                continue
            rel_id = next((node.attrib.get(f"{{{ns}}}embed") for ns in _REL_NS
                           if node.attrib.get(f"{{{ns}}}embed")), None)
            target = images_by_id.get(rel_id)
            if target is None:
                note(number, "Не найдена безопасная внутренняя связь изображения; распознавание не выполнялось.")
                continue
            if target in rejected:
                note(number, rejected[target])
                continue
            if target not in cache:
                attempts += 1
                if (budget["input_bytes"] >= MAX_OCR_INPUT_BYTES or
                        budget["source_pixels"] >= MAX_OCR_TOTAL_SOURCE_PIXELS or
                        budget["output_pixels"] >= MAX_OCR_TOTAL_OUTPUT_PIXELS or
                        budget["output_bytes"] >= MAX_OCR_OUTPUT_BYTES):
                    note(number, "Достигнут общий безопасный предел обработки изображений; требуется ручная сверка.")
                    return result, notes
                try:
                    png = _normalize_raster(parts[target], budget)
                except _OcrImageSkipped as exc:
                    rejected[target] = str(exc)
                    note(number, str(exc))
                    continue
                except (UnidentifiedImageError, OSError, ValueError, SyntaxError,
                        Image.DecompressionBombError, Image.DecompressionBombWarning):
                    rejected[target] = "Повреждённое или неподдерживаемое растровое/векторное изображение сохранено только в исходном Word."
                    note(number, rejected[target])
                    continue
                assets.mkdir(parents=True, exist_ok=True)
                output = assets / f"block-{number:05d}-image-{index:02d}.png"
                with output.open("xb") as stream:
                    stream.write(png)
                cache[target] = output
            result.append({"number": number, "index": index, "image_path": cache[target]})
    return result, notes


def extract_docx(path: Path, *, max_blocks: int = MAX_DOCX_BLOCKS,
                 ocr_assets: Path | None = None, ocr_max_images: int = MAX_OCR_IMAGES) -> dict:
    """Return validated original bytes plus comparison units anchored to Word body.

    Unsupported visual/semantic features are never rebuilt or discarded: their
    unit is ``review`` and the whole original DOCX remains the recovered copy.
    """
    path = Path(path)
    if path.suffix.lower() != ".docx":
        raise DocxInputError("Поддерживается только обычный .docx, не .doc и не .docm.")
    if type(max_blocks) is not int or not 1 <= max_blocks <= MAX_DOCX_BLOCKS:
        raise DocxInputError("Некорректный предел числа блоков Word.")
    if type(ocr_max_images) is not int or not 0 <= ocr_max_images <= MAX_OCR_IMAGES:
        raise DocxInputError("Предел изображений Word должен быть целым числом от 0 до 20.")
    if not 0 < path.stat().st_size <= MAX_DOCX_BYTES:
        raise DocxInputError("Допустимый размер DOCX — до 30 МиБ.")
    data = path.read_bytes()
    if len(data) > MAX_DOCX_BYTES:
        raise DocxInputError("DOCX изменился или превышает предел размера.")
    parts, global_notes, xml_roots = _package(data)
    signed = _signed_package(parts, xml_roots)
    if signed:
        global_notes.append(_SIGNED_NOTE)
    root = xml_roots["word/document.xml"]
    ns = root.tag.removeprefix("{").rsplit("}", 1)[0]
    if ns not in _WORD_NS or _local(root.tag) != "document":
        raise DocxInputError("Неподдерживаемая главная XML-часть Word.")
    strict = ns == "http://purl.oclc.org/ooxml/wordprocessingml/main"
    if strict and ocr_assets is not None:
        global_notes.append("Формат OOXML Strict сохранён без добавлений; распознавание встроенных изображений требует ручной сверки.")
    body = root.find(f"{{{ns}}}body")
    if body is None or len(root.findall(f"{{{ns}}}body")) != 1:
        raise DocxInputError("В DOCX отсутствует тело документа.")
    section_positions = [index for index, child in enumerate(body) if child.tag == f"{{{ns}}}sectPr"]
    if len(section_positions) > 1 or (section_positions and section_positions[0] != len(body) - 1):
        raise DocxInputError("Некорректное расположение свойств раздела в теле DOCX.")
    if len(body) > max_blocks + 1:
        raise DocxInputError(f"Word превышает предел в {max_blocks} блоков тела документа.")
    if any(child is not body and (list(child) or _local(child.tag) != "background") for child in root):
        global_notes.append("Содержимое вне тела Word сохранено, но не включено в сравнение.")
    units, total_chars = [], 0
    style_notes, based_on, default_styles = {}, {}, {}
    # OPC part names are arbitrary. Inspect actual styles XML roots instead of
    # assuming the usual filename, and carry semantic properties through styles.
    style_roots = [item for item in xml_roots.values() if item.tag == f"{{{ns}}}styles"]
    for styles in style_roots:
        for style in styles:
            if _local(style.tag) == "docDefaults":
                global_notes.extend(_FEATURES[_local(child.tag)] for child in style.iter()
                                    if _local(child.tag) in _FEATURES)
                continue
            if _local(style.tag) != "style":
                continue
            style_id = style.attrib.get(f"{{{ns}}}styleId")
            if not style_id:
                continue
            style_notes.setdefault(style_id, set()).update(
                _FEATURES[_local(child.tag)] for child in style.iter() if _local(child.tag) in _FEATURES)
            if len(style_notes) > MAX_STYLES:
                raise DocxInputError("Стили Word превышают предел сложности.")
            if style.attrib.get(f"{{{ns}}}default", "").lower() in {"1", "true", "on"}:
                default_styles.setdefault(style.attrib.get(f"{{{ns}}}type"), set()).add(style_id)
            parent = style.find(f"{{{ns}}}basedOn")
            if parent is not None:
                based_on.setdefault(style_id, set()).add(parent.attrib.get(f"{{{ns}}}val"))
    for _ in range(64):
        changed = False
        for style, parents in based_on.items():
            inherited = set().union(*(style_notes.get(parent, set()) for parent in parents)) - style_notes[style]
            if inherited:
                style_notes[style].update(inherited)
                changed = True
        if not changed:
            break
    else:
        raise DocxInputError("Наследование стилей Word превышает предел сложности.")
    for number, element in enumerate(body, 1):
        kind = _local(element.tag)
        if kind == "sectPr":
            continue
        if len(units) >= max_blocks:
            raise DocxInputError(f"Word превышает предел в {max_blocks} блоков тела документа.")
        notes = [*global_notes, *_features(element)]
        for node in element.iter():
            for tag, property_tag, style_type in (("p", "pPr/pStyle", "paragraph"),
                                                 ("r", "rPr/rStyle", "character"),
                                                 ("tbl", "tblPr/tblStyle", "table")):
                if node.tag == f"{{{ns}}}{tag}":
                    style_ref = node.find("/".join(f"{{{ns}}}{part}" for part in property_tag.split("/")))
                    style_ids = ({style_ref.attrib.get(f"{{{ns}}}val")} if style_ref is not None
                                 else default_styles.get(style_type, set()))
                    for style_id in style_ids:
                        notes.extend(sorted(style_notes.get(style_id, set())))
        text, rows, headers = "", [], 0
        if kind == "p":
            text = _visible_text(element, ns)
            block_kind = "text"
        elif kind == "tbl":
            rows, headers, table_notes = _table(element, ns)
            notes.extend(table_notes)
            block_kind = "table"
        else:
            text = _visible_text(element, ns)
            block_kind = "text"
            notes.append(f"Неподдерживаемый блок Word ({kind}) сохранён только в исходной копии.")
        total_chars += len(text) + sum(len(cell) for row in rows for cell in row)
        if total_chars > MAX_TEXT_CHARS:
            raise DocxInputError("Извлечённый текст Word превышает 1 млн символов.")
        notes = list(dict.fromkeys(notes))
        units.append({"number": number, "status": "review" if notes else "native", "notes": notes,
                      "source_format": "docx", "source_unit": "body_block", "source_kind": kind,
                      "blocks": [{"kind": block_kind, "text": text, "rows": rows, "header_rows": headers,
                                  "image_path": None, "review": bool(notes), "note": "; ".join(notes)}]})
    if not units:
        raise DocxInputError("Word не содержит блоков тела документа.")
    images = []
    if ocr_assets is not None and not signed and not strict:
        hidden_blocks = {unit["number"] for unit in units if any(
            value in unit["notes"] for value in (_FEATURES["vanish"], _FEATURES["webHidden"]))}
        images, image_notes = _ocr_rasters(body, parts, xml_roots, Path(ocr_assets), ocr_max_images, hidden_blocks)
        for unit in units:
            if unit["number"] in image_notes:
                unit["notes"] = list(dict.fromkeys([*unit["notes"], *image_notes[unit["number"]]]))
                unit["status"] = "review"
                for block in unit["blocks"]:
                    block["review"], block["note"] = True, "; ".join(unit["notes"])
    return {"units": units, "original_bytes": data, "notes": global_notes, "ocr_images": images, "signed": signed}
