"""Create editable Word copies and a source-unit-referenced comparison report."""

from __future__ import annotations

import re
from collections import Counter
from copy import deepcopy
import hashlib
from io import BytesIO
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit
from zipfile import ZipFile

from docx import Document
from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor
from lxml import etree
from PIL import Image


_FONT = "Arial"
_XML_FORBIDDEN = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_PAGE_WIDTH = 6.7
_IMAGE_HEIGHT = 6.55
_MAX_IMAGE_BYTES = 32 * 1024 * 1024
_MAX_IMAGE_PIXELS = 36_000_000

_CHANGE_TITLES = {
    "added": "Добавление",
    "removed": "Удаление",
    "changed": "Изменение",
    "moved": "Перенос",
    "review": "На проверку",
}


def _text(value: str) -> str:
    # Word cannot store these code points; keep the loss visible.
    return _XML_FORBIDDEN.sub("�", value)


def _element(tag: str, **attributes: str):
    element = OxmlElement(tag)
    for key, value in attributes.items():
        element.set(qn(f"w:{key}"), value)
    return element


def _new_document(title: str):
    doc = Document()
    section = doc.sections[0]
    section.page_width, section.page_height = Inches(8.5), Inches(11)
    section.left_margin = section.right_margin = Inches(0.9)
    section.top_margin = section.bottom_margin = Inches(0.8)
    for name, size, bold, before, after in (
        ("Normal", 11, False, 0, 6),
        ("Title", 23, True, 0, 12),
        ("Heading 1", 15, True, 15, 6),
        ("Heading 2", 12, True, 10, 4),
        ("Caption", 10, False, 3, 8),
        ("List Bullet", 11, False, 0, 4),
    ):
        style = doc.styles[name]
        style.font.name, style.font.size, style.font.bold = _FONT, Pt(size), bold
        style.font.italic = False
        style.font.color.rgb = RGBColor.from_string("000000")
        props = style.paragraph_format
        props.space_before, props.space_after, props.line_spacing = Pt(before), Pt(after), 1.1
        rpr = style.element.get_or_add_rPr()
        fonts = rpr.rFonts
        for attribute in ("asciiTheme", "hAnsiTheme", "eastAsiaTheme", "cstheme"):
            fonts.attrib.pop(qn(f"w:{attribute}"), None)
        for attribute in ("ascii", "hAnsi", "eastAsia", "cs"):
            fonts.set(qn(f"w:{attribute}"), _FONT)
        lang = rpr.find(qn("w:lang"))
        if lang is not None:
            rpr.remove(lang)
        rpr.append(_element("w:lang", val="ru-RU"))
        ppr = style.element.get_or_add_pPr()
        border = ppr.find(qn("w:pBdr"))
        if border is not None:
            ppr.remove(border)
    doc.styles["Title"].paragraph_format.keep_with_next = True
    doc.core_properties.title = title
    doc.core_properties.author = ""
    doc.core_properties.language = "ru-RU"
    doc.core_properties.comments = ""
    doc.add_paragraph(title, style="Title")
    return doc


def _paragraph(doc, value: str, *, style: str | None = None):
    return doc.add_paragraph(_text(value), style=style)


def _line(doc, label: str, value: str, *, compact: bool = False):
    p = doc.add_paragraph()
    p.add_run(label + " ").bold = True
    p.add_run(_text(value))
    if compact:
        p.paragraph_format.space_after = Pt(3)
    return p


def _source_link(doc, value: str | None):
    if not value:
        return
    # Accept only visible HTTP(S) hyperlinks supplied by the manifest. There is
    # no external media embedding, connection to the source, or URL fetch here.
    if any(c.isspace() or ord(c) < 32 or c == "\\" for c in value) or _XML_FORBIDDEN.search(value):
        return
    try:
        url = urlsplit(value)
        if url.scheme not in ("https", "http") or not url.hostname or url.username is not None:
            return
        _ = url.port  # Reject invalid or out-of-range ports.
    except ValueError:
        return
    paragraph = doc.add_paragraph()
    paragraph.add_run("Ссылка из списка источников: ")
    hyperlink = OxmlElement("w:hyperlink")
    hyperlink.set(qn("r:id"), paragraph.part.relate_to(value, RT.HYPERLINK, is_external=True))
    run = OxmlElement("w:r")
    props = OxmlElement("w:rPr")
    props.append(_element("w:color", val="154789"))
    props.append(_element("w:u", val="single"))
    run.append(props)
    text = OxmlElement("w:t")
    text.text = f"{url.hostname} (открыть источник)"
    run.append(text)
    hyperlink.append(run)
    paragraph._p.append(hyperlink)


def _editable_table(doc, rows: list[list[str]], header_rows: int = 0):
    if not rows or not rows[0] or any(len(row) != len(rows[0]) for row in rows):
        raise ValueError("Ожидалась непустая прямоугольная таблица")
    if type(header_rows) is not int or not 0 <= header_rows <= min(4, len(rows)):
        raise ValueError("Недопустимое число строк заголовка таблицы")
    cols = len(rows[0])
    table = doc.add_table(rows=len(rows), cols=cols)
    table.style = "Table Grid"
    table.autofit = False
    widths = [max(10, min(55, max(len(cell) for cell in column))) for column in zip(*rows)]
    total_weight = sum(widths)
    widths = [Inches(_PAGE_WIDTH * weight / total_weight) for weight in widths]
    for column, width in zip(table.columns, widths):
        column.width = width

    tblpr = table._tbl.tblPr
    borders = OxmlElement("w:tblBorders")
    for side in ("top", "left", "bottom", "right", "insideH", "insideV"):
        borders.append(_element(f"w:{side}", val="single", sz="4", color="D9D9D9"))
    tblpr.insert_element_before(borders, "w:shd", "w:tblLayout", "w:tblCellMar", "w:tblLook")
    margins = OxmlElement("w:tblCellMar")
    for side, width in (("top", "75"), ("left", "90"), ("bottom", "75"), ("right", "90")):
        margins.append(_element(f"w:{side}", w=width, type="dxa"))
    tblpr.insert_element_before(margins, "w:tblLook")

    for index, (row, values) in enumerate(zip(table.rows, rows)):
        is_header = index < header_rows
        if is_header:
            row._tr.get_or_add_trPr().append(_element("w:tblHeader", val="1"))
        for cell, value, width in zip(row.cells, values, widths):
            cell.width = width
            if is_header:
                cell._tc.get_or_add_tcPr().append(_element("w:shd", fill="E5EDF5"))
            cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
            p = cell.paragraphs[0]
            p.paragraph_format.space_before = p.paragraph_format.space_after = Pt(0)
            if re.fullmatch(r"[+−-]?\d+(?:[.,]\d+)?%?", value.strip()):
                p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            run = p.add_run(_text(value))
            run.font.size = Pt(10)
            run.bold = is_header
    return table


def _image(doc, path: Path, page: int, *, label: str = "Изображение из оригинала",
           max_height: float = _IMAGE_HEIGHT):
    if path.stat().st_size > _MAX_IMAGE_BYTES:
        raise ValueError(f"Изображение на странице PDF {page} превышает 32 МБ")
    with Image.open(path, formats=["PNG", "JPEG"]) as image:
        width, height = image.size
        if not width or not height or width * height > _MAX_IMAGE_PIXELS:
            raise ValueError(f"Неподдерживаемый размер изображения на странице PDF {page}")
        image.verify()
    # Inline media only, with content packed into the DOCX, not linked.
    display_width = min(_PAGE_WIDTH, max_height * width / height, width / 96)
    paragraph = doc.add_paragraph()
    paragraph.paragraph_format.keep_with_next = True
    paragraph.paragraph_format.space_before = Pt(5)
    paragraph.paragraph_format.space_after = Pt(2)
    paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
    shape = paragraph.add_run().add_picture(
        str(path), width=Inches(display_width), height=Inches(display_width * height / width)
    )
    caption = f"{label} (страница PDF {page})"
    shape._inline.docPr.set("descr", caption)
    _paragraph(doc, caption, style="Caption")


def _write_word_with_appendix(data: bytes, document: dict, path: Path) -> None:
    if document.get("_original_docx_signed"):
        raise ValueError("Нельзя дописывать OCR к подписанному Word-документу.")

    appendix = Document()
    appendix.add_page_break()
    appendix.add_paragraph().add_run("Результат распознавания изображений").bold = True
    _paragraph(appendix, "Исходное содержимое и изображения сохранены. Ниже — автоматическая транскрипция, которую нужно сверить с оригиналом.")
    for image in document["_ocr_appendices"]:
        heading = appendix.add_paragraph()
        heading.add_run(f"Блок Word {image['number']} изображение {image['index']}").bold = True
        heading.paragraph_format.keep_with_next = True
        for block in image["blocks"]:
            if block["text"]:
                _paragraph(appendix, block["text"])
            if block["kind"] == "table":
                table = _editable_table(appendix, block["rows"], block["header_rows"])
                # Direct borders and margins travel with the table. Don't refer
                # to template styles that may not exist in the uploaded package.
                style_ref = table._tbl.tblPr.find(qn("w:tblStyle"))
                if style_ref is not None:
                    table._tbl.tblPr.remove(style_ref)

    main_part = "word/document.xml"
    with ZipFile(BytesIO(data)) as original:
        # Preserve namespaces (including mc:Ignorable), relationships, and every
        # other part verbatim. The input package was preflighted before any OCR.
        parser = etree.XMLParser(resolve_entities=False, no_network=True, recover=False, huge_tree=False)
        source = etree.fromstring(original.read(main_part), parser=parser)
        target = source.find(qn("w:body"))
        if target is None:
            raise ValueError("Неподдерживаемый формат исходного тела Word.")
        section = target.find(qn("w:sectPr"))
        position = target.index(section) if section is not None else len(target)
        for item in appendix.element.body:
            if item.tag == qn("w:sectPr"):
                continue
            target.insert(position, deepcopy(item))
            position += 1
        replacement = etree.tostring(source, encoding="UTF-8", xml_declaration=True, standalone=True)
        with path.open("xb") as output, ZipFile(output, "w") as result:
            for info in original.infolist():
                result.writestr(info, replacement if info.filename == main_part else original.read(info))


def write_recovered(document: dict, path: Path) -> None:
    """Preserve original Word body, optionally adding OCR, or reconstruct PDF."""
    if document.get("source_format") == "docx":
        data = document.get("_original_docx")
        if not isinstance(data, bytes) or hashlib.sha256(data).hexdigest() != document["sha256"]:
            raise ValueError("Не найдена проверенная исходная копия Word.")
        if document.get("_ocr_appendices"):
            _write_word_with_appendix(data, document, path)
            return
        with path.open("xb") as output:
            output.write(data)
        return
    doc = _new_document("Восстановленная копия документа")
    doc.add_paragraph().add_run(_text(document["label"])).bold = True
    _line(doc, "Оригинал:", f"{document['filename']} ({document['id']})", compact=True)
    if document.get("document_date"):
        _line(doc, "Указанная дата документа:", document["document_date"], compact=True)
    _source_link(doc, document.get("source_url"))
    _line(doc, "Правовой статус:", "не проверен. При расхождениях сверяйтесь с оригиналом.")
    _paragraph(doc, "Номера в заголовках относятся к страницам исходного PDF, а не к страницам Word.")

    table_index = 0
    for page in document["pages"]:
        number = page["number"]
        _paragraph(doc, f"Страница PDF {number}", style="Heading 1")
        if page["status"] == "vision":
            _line(doc, "Нужна сверка:", "страница распознана автоматически, результат не проверен человеком.")
        elif page["status"] == "review":
            _line(doc, "Нужна сверка:", "страница восстановлена не полностью или сохранена как изображение.")
        for note in page["notes"]:
            _paragraph(doc, note, style="Caption")
        previous_kind = None
        for block in page["blocks"]:
            kind = block["kind"]
            if kind != "image" and (block["review"] or block["note"]):
                p = _line(doc, "Нужна сверка:" if block["review"] else "Примечание:", block["note"] or "см. оригинал.")
                # Long blocks will still be allowed to flow across pages.
                p.paragraph_format.keep_with_next = True
                if previous_kind == "table":
                    p.paragraph_format.space_before = Pt(5)
            if kind == "text":
                p = _paragraph(doc, block["text"])
                if previous_kind == "table" and not (block["review"] or block["note"]):
                    p.paragraph_format.space_before = Pt(5)
            elif kind == "table":
                table_index += 1
                p = _paragraph(doc, f"Таблица {table_index} (страница PDF {number})", style="Caption")
                p.paragraph_format.keep_with_next = True
                if block["text"]:
                    p = _paragraph(doc, block["text"])
                    p.paragraph_format.keep_with_next = True
                _editable_table(doc, block["rows"], block.get("header_rows", 0))
            elif kind == "image":
                if block["text"]:
                    p = _paragraph(doc, block["text"])
                    p.paragraph_format.keep_with_next = True
                image_only_first = number == 1 and len(page["blocks"]) == 1
                _image(doc, Path(block["image_path"]), number,
                       label=block["note"].rstrip(".") or "Изображение из оригинала",
                       max_height=5.7 if image_only_first else _IMAGE_HEIGHT)
            else:
                raise ValueError(f"Неизвестный тип блока: {kind}")
            previous_kind = kind
    doc.save(path)


def _location(doc_id: str, page: int | None, source_format: str = "pdf") -> str:
    unit = "блок Word" if source_format == "docx" else "стр. PDF"
    return f"{doc_id}, {unit} {page}" if page is not None else doc_id


def _latest_date(doc, documents: list[dict]) -> None:
    if not documents:
        return
    if any(not entry.get("document_date") for entry in documents):
        _paragraph(doc, "Самый поздний по дате документ не определён: даты указаны не для всех файлов.")
        return
    dates = [(date.fromisoformat(source["document_date"]), source) for source in documents]
    newest = max(issued_on for issued_on, _ in dates)
    newest_sources = [source for issued_on, source in dates if issued_on == newest]
    if len(newest_sources) != 1:
        ids = ", ".join(source["id"] for source in newest_sources)
        _paragraph(doc, f"Самый поздний по дате документ не определён: дата {newest.isoformat()} совпадает у файлов {ids}.")
        return
    source = newest_sources[0]
    _line(doc, "Самый поздний по указанной дате в этой подборке:", f"{source['id']} — {source['label']} ({newest.isoformat()}). Даты взяты из задания на сравнение и не проверены по оригиналам.")


def write_report(documents: list[dict], comparisons: list[dict], path: Path, *,
                 auto_selection: dict | None = None) -> None:
    """Write one report for manually selected or source-inferred pairs."""
    by_id = {document["id"]: document for document in documents}
    doc = _new_document("Отчёт о различиях между документами")
    if auto_selection is None:
        _paragraph(doc, "В отчёте сопоставлены только указанные пары документов. Цитаты и ссылки на страницы PDF или блоки Word помогают проверить различия по оригиналам.")
    else:
        _paragraph(doc, "Автоматическое сравнение: пары и направление «до → после» определяются по реквизитам, датам редакций и явным ссылкам внутри документов. Имена, порядок загрузки и время создания файлов не используются.")
    if any(source.get("source_format") == "docx" for source in documents):
        _paragraph(doc, "Блок Word — непосредственный элемент тела исходного DOCX: абзац (включая пустой), таблица или иной элемент. Номер — его позиция по порядку в XML тела документа; это не номер страницы. Колонтитулы и сноски не входят в нумерацию блоков. Сравнивается извлечённое содержимое, а не оформление документа.")
    _line(doc, "Правовой статус:", "не проверен. Порядок сравнения файлов не подтверждает, какой акт действует. Отчёт не устанавливает правовые или медицинские последствия различий.")
    _line(doc, "Обработано:", f"документов — {len(documents)}, пар для сравнения — {len(comparisons)}.")
    if auto_selection is not None:
        _paragraph(doc, "Как определён порядок версий", style="Heading 1")
        for note in auto_selection["notes"]:
            _paragraph(doc, note, style="List Bullet")
        if auto_selection["requires_review"]:
            _paragraph(doc, "Для неразобранных документов проверьте реквизиты по оригиналам и при необходимости укажите пару «До → После» вручную.")
        if not comparisons:
            _paragraph(doc, "Не удалось надёжно определить ни одной пары. Различия между документами не оценивались.")
    else:
        _latest_date(doc, documents)
    if not comparisons and auto_selection is None:
        _paragraph(doc, "Пары для сравнения не заданы. Различия между документами не оценивались.")

    _paragraph(doc, "Документы и источники", style="Heading 1")
    for source in documents:
        p = _line(doc, f"{source['id']}.", source["label"], compact=True)
        p.paragraph_format.keep_with_next = True
        suffix = "акт с поправками" if source["kind"] == "amendment" else "полная версия"
        date_note = f" Указанная дата: {source['document_date']}." if source.get("document_date") else ""
        role = ("акт с поправками" if source["kind"] == "amendment" else "документ") if auto_selection is not None else f"{suffix}, по заданию на сравнение"
        _paragraph(doc, f"{source['filename']} ({role}).{date_note}", style="Caption")
        is_word = source.get("source_format") == "docx"
        if is_word:
            if source.get("copy_method") == "original_with_ocr_appendix":
                _paragraph(doc, "Тело исходного DOCX и изображения сохранены. Распознанный текст и редактируемые таблицы добавлены в приложение к Word-копии. Сопоставления с результатом OCR предварительные.", style="Caption")
            else:
                _paragraph(doc, "Исходный DOCX сохранён без перестроения: редактируемые элементы, оформление и встроенные изображения оставлены в копии. Сложные элементы отмечены для ручной сверки, не считались отсутствующими и не сравнивались автоматически.", style="Caption")
        needs_review = [str(page["number"]) for page in source["pages"] if page["status"] != "native"]
        if needs_review:
            label = "Нужна сверка блоков Word: " if is_word else "Нужна сверка страниц PDF: "
            _paragraph(doc, label + ", ".join(needs_review) + ".", style="Caption")
        _source_link(doc, source.get("source_url"))

    for comparison in comparisons:
        before, after = comparison["before"], comparison["after"]
        _paragraph(doc, f"Сравнение {before} и {after}", style="Heading 1")
        _line(doc, f"До · {before}.", by_id[before]["label"], compact=True)
        _line(doc, f"После · {after}.", by_id[after]["label"], compact=True)
        if comparison["mode"] == "amendment":
            _paragraph(doc, "Представлен отдельный акт с поправками. Отсутствие текста базового документа в акте с поправками не считается удалением.")
        if comparison["status"] == "requires_review":
            _line(doc, "Нужна ручная проверка:", "есть неполные данные или фрагменты, которые нельзя уверенно сопоставить.")
        for note in comparison["notes"]:
            _paragraph(doc, note, style="List Bullet")
        changes = comparison["changes"]
        counts = Counter(change["type"] for change in changes)
        if counts:
            totals = "; ".join(f"{label.lower()} — {counts[key]}" for key, label in _CHANGE_TITLES.items() if counts[key])
            _line(doc, "Результаты:", totals + ".")
        elif comparison["status"] == "complete":
            _paragraph(doc, "Различий в сопоставленном тексте и таблицах не обнаружено.")
        else:
            _paragraph(doc, "Уверенно сопоставить различия не удалось.")
        for index, change in enumerate(changes, 1):
            title = _CHANGE_TITLES[change["type"]]
            _paragraph(doc, f"{index} {title}", style="Heading 2")
            if change["category"]:
                _line(doc, "Тема:", change["category"], compact=True)
            for label, field, doc_id in (("До", "before", before), ("После", "after", after)):
                page_number = change[f"{field}_page"]
                source_format = by_id[doc_id].get("source_format", "pdf")
                if change[field]:
                    _line(doc, f"{label} ({_location(doc_id, page_number, source_format)}):", change[field])
                elif page_number is not None:
                    _line(doc, f"{label}:", _location(doc_id, page_number, source_format))
            if change["note"]:
                _paragraph(doc, change["note"], style="Caption")
    doc.save(path)
