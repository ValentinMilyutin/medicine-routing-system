"""Local batch runner: N public PDF/DOCX sources -> N Word copies + one report."""

from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import re
import sys
import tempfile
import warnings
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit
from zipfile import ZIP_DEFLATED, ZipFile

from chronology import infer_comparisons
from compare import compare_documents
from docx_input import MAX_DOCX_BLOCKS, extract_docx
from export import write_recovered, write_report
from pdf_input import extract_pdf
from vision import OpenAIVision, VisionError, VisionReader, load_key_file, validate_result


KINDS = {"revision", "amendment"}
MAX_TOTAL_PAGES = 100
MAX_WORD_OCR_IMAGES = 20
MAX_PDF_BYTES = 30 * 1024**2


def _allowed_url(url: object) -> bool:
    if (not isinstance(url, str) or len(url) > 2_000 or any(
            c.isspace() or c == "\\" or ord(c) < 33 or 0xD800 <= ord(c) <= 0xDFFF or c in "\ufffe\uffff" for c in url)):
        return False
    try:
        u = urlsplit(url)
        return (u.scheme in {"https", "http"} and bool(u.hostname) and u.username is None and
                u.password is None and (u.port is None or u.port > 0))
    except ValueError:
        return False


def _manifest(path: Path) -> tuple[list[dict], list[dict]]:
    if path.stat().st_size > 256_000:
        raise ValueError("Манифест больше 256 КБ.")
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(raw, dict) or set(raw) != {"documents", "comparisons"}:
        raise ValueError("Манифест должен содержать списки documents и comparisons.")
    if not isinstance(raw["documents"], list) or not 1 <= len(raw["documents"]) <= 15:
        raise ValueError("В одной пачке должно быть от 1 до 15 документов.")
    if not isinstance(raw["comparisons"], list) or len(raw["comparisons"]) > 30:
        raise ValueError("comparisons должен быть списком из не более 30 пар.")
    documents = []
    seen = set()
    for index, item in enumerate(raw["documents"], 1):
        doc_id = f"D{index:02}"
        if (not isinstance(item, dict) or set(item) - {"file", "label", "kind", "source_url", "document_date"} or
                not all(isinstance(item.get(key), str) and item[key].strip() for key in ("file", "label", "kind")) or
                item["kind"] not in KINDS):
            raise ValueError(f"{doc_id}: нужны file, label и kind (revision или amendment).")
        if len(item["label"]) > 250 or any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in item["label"]):
            raise ValueError(f"{doc_id}: недопустимое название документа.")
        src = (path.parent / item["file"]).resolve()
        if src.suffix.lower() not in {".pdf", ".docx"} or not src.is_file() or src in seen:
            raise ValueError(f"{doc_id}: нужен существующий PDF или DOCX, которого ещё нет в пачке.")
        if not 0 < src.stat().st_size <= MAX_PDF_BYTES:
            raise ValueError(f"{doc_id}: допустимый размер PDF/DOCX — до 30 МиБ на файл.")
        seen.add(src)
        source_url = item.get("source_url")
        if source_url is not None and not _allowed_url(source_url):
            raise ValueError(f"{doc_id}: source_url должен быть обычной ссылкой HTTP(S) без логина и пароля.")
        document_date = item.get("document_date")
        if document_date is not None:
            try:
                if date.fromisoformat(document_date).isoformat() != document_date:
                    raise ValueError
            except (TypeError, ValueError):
                raise ValueError(f"{doc_id}: document_date должен иметь формат ГГГГ-ММ-ДД.") from None
        documents.append({"id": doc_id, "filename": src.name, "label": item["label"].strip(),
                          "kind": item["kind"], "source_url": source_url, "document_date": document_date,
                          "source_format": src.suffix.lower()[1:],
                          "source_unit": "body_block" if src.suffix.lower() == ".docx" else "page",
                          "_input": src})
    by_id = {d["id"]: d for d in documents}
    pairs = []
    for i, pair in enumerate(raw["comparisons"], 1):
        error = f"Пара {i}: укажите разные идентификаторы before/after и корректный mode."
        if (not isinstance(pair, dict) or set(pair) != {"before", "after", "mode"} or
                any(not isinstance(pair[key], str) for key in pair) or
                pair["before"] not in by_id or pair["after"] not in by_id or pair["before"] == pair["after"] or
                pair["mode"] not in KINDS or pair in pairs):
            raise ValueError(error)
        before, after = by_id[pair["before"]], by_id[pair["after"]]
        if before["kind"] != "revision" or after["kind"] != pair["mode"]:
            raise ValueError(f"Пара {i}: before должен быть полной редакцией, kind у after должен совпадать с mode.")
        pairs.append(pair)
    return documents, pairs


def _source_image(image: Path, *, review: bool, note: str, reference_only: bool = False) -> dict:
    return {"kind": "image", "text": "", "rows": [], "header_rows": 0,
            "review": review, "image_path": image, "note": note, "reference_only": reference_only}


def _restore(page: dict, vision: VisionReader | None, vision_all: bool) -> dict:
    number, source = page["number"], page["image_path"]
    if not page["requires_vision"] and not vision_all:
        return {"number": number, "status": "native", "notes": [], "blocks": [
            {"kind": "text", "text": page["text"], "rows": [], "header_rows": 0,
             "image_path": None, "review": False, "note": ""}]}
    notes = [page["reason"]] if page["reason"] else []
    if vision is not None:
        try:
            result = validate_result(vision.read(source))
        except (VisionError, OSError) as exc:
            notes.append(str(exc) if isinstance(exc, VisionError) else "Не удалось прочитать изображение страницы.")
        else:
            blocks = []
            review = result["needs_review"]
            has_visual = False
            for original in result["blocks"]:
                block = {**original, "image_path": None, "note": ""}
                fragments = [block["text"], *(cell for row in block["rows"] for cell in row)]
                if any("[неразборчиво]" in fragment.casefold() for fragment in fragments):
                    block["review"] = True
                if block["kind"] == "image":
                    has_visual = review = True
                    if block["text"].strip():
                        blocks.append({**block, "kind": "text", "review": True,
                                       "note": "Подпись элемента на изображении оригинала."})
                    continue
                review = review or block["review"]
                blocks.append(block)
            has_editable_content = bool(blocks)
            blocks.append(_source_image(source, review=review, reference_only=not has_visual and not review,
                                        note=("Исходная страница со схемой или сложным элементом." if has_visual else
                                              "Исходная страница для сверки распознавания.")))
            notes.append("Машинная транскрипция. Сверьте с оригиналом, прежде чем использовать текст и числа.")
            return {"number": number, "status": "vision" if has_editable_content else "review", "notes": notes,
                    "blocks": blocks}
    else:
        notes.append("Локальный режим без распознавания изображения. Редактируемый текст не восстановлен.")
    return {"number": number, "status": "review", "notes": notes,
            "blocks": [_source_image(source, review=True, note="Исходная страница для ручной сверки")]}


def _recognize_word_images(document: dict, images: list[dict], reader: VisionReader) -> None:
    by_number = {unit["number"]: unit for unit in document["pages"]}
    appendices = []
    for image in images:
        number, index = image["number"], image["index"]
        unit = by_number[number]
        label = f"OCR изображения {index} в блоке Word {number}"
        if isinstance(reader, OpenAIVision) and reader.requests_used >= reader.max_requests:
            unit["notes"].append(f"{label}: достигнут предел запросов. Изображение сохранено.")
            continue
        try:
            result = validate_result(reader.read(image["image_path"]))
        except (VisionError, OSError) as exc:
            reason = str(exc) if isinstance(exc, VisionError) else "изображение не прочитано"
            unit["notes"].append(f"{label}: {reason}")
            continue

        cells = sum(len(row) for block in result["blocks"] for row in block["rows"])
        characters = sum(len(block["text"]) + sum(len(cell) for row in block["rows"] for cell in row)
                         for block in result["blocks"])
        if cells > 1500 or characters > 100_000:
            unit["notes"].append(f"{label}: результат слишком объёмный. Изображение сохранено для сверки.")
            continue
        recovered = [{**block, "review": True, "image_path": None,
                      "note": f"Изображение {index} в исходном блоке Word {number}. Машинная транскрипция."}
                     for block in result["blocks"] if block["kind"] in {"text", "table"}]
        if not recovered:
            unit["notes"].append(f"{label}: редактируемый текст или таблица не получены. Изображение сохранено.")
            continue

        # Keep the native blocks and the original raster unchanged. Only the OCR
        # text/table is new, and comparisons involving it always need review.
        unit["blocks"].extend(recovered)
        unit["status"] = "vision"
        unit["notes"].append(f"{label}: текст и таблицы вынесены в приложение к копии. Нужна сверка.")
        appendices.append({"number": number, "index": index, "blocks": recovered})
    if appendices:
        document["_ocr_appendices"] = appendices
        document["copy_method"] = "original_with_ocr_appendix"


def run_batch(manifest: Path, output: Path, *, reader: VisionReader | None = None,
              vision_all: bool = False, vision_pages: set[tuple[str, int]] | None = None,
              archive: bool = False, auto_compare: bool = False) -> dict:
    documents, pairs = _manifest(manifest.resolve())
    selection = None
    if vision_all and vision_pages is not None:
        raise ValueError("Выберите либо все страницы, либо конкретные страницы для API.")
    if (vision_all or vision_pages is not None) and reader is None:
        raise ValueError("Для распознавания изображений нужен Vision-адаптер.")
    ids = {d["id"] for d in documents}
    pdf_ids = {d["id"] for d in documents if d["source_format"] == "pdf"}
    if vision_pages is not None and (not vision_pages or any(
            ident not in ids or not 1 <= number <= MAX_TOTAL_PAGES for ident, number in vision_pages)):
        raise ValueError("Выбранной страницы нет в задании на обработку.")
    if vision_pages is not None and any(ident not in pdf_ids for ident, _ in vision_pages):
        raise ValueError("Vision принимает только страницы PDF, не блоки Word.")
    output = output.resolve()
    # An existing output directory is never reused; existing files cannot be overwritten.
    output.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix="page-assets-", dir=output) as tmp:
        assets = Path(tmp)
        remaining = MAX_TOTAL_PAGES
        remaining_word_blocks = MAX_DOCX_BLOCKS
        remaining_word_images = MAX_WORD_OCR_IMAGES
        word_images = {}
        # Preflight every source locally before making any network request.
        unprocessed = {}
        for source in documents:
            original = source.pop("_input")
            if source["source_format"] == "docx":
                if not remaining_word_blocks:
                    raise ValueError(f"Пачка превышает лимит в {MAX_DOCX_BLOCKS} блоков Word.")
                try:
                    # An explicit list of PDF pages must never send Word images in addition.
                    word_ocr_enabled = reader is not None and vision_pages is None
                    content = extract_docx(original, max_blocks=remaining_word_blocks,
                                           ocr_assets=(assets / source["id"] if word_ocr_enabled else None),
                                           ocr_max_images=remaining_word_images)
                except (OSError, ValueError, RuntimeError) as exc:
                    raise ValueError(f"{source['id']}: не удалось прочитать DOCX ({exc}).") from None
                source["_original_docx"] = content["original_bytes"]
                source["_original_docx_signed"] = content.get("signed", False)
                source["sha256"] = hashlib.sha256(content["original_bytes"]).hexdigest()
                unprocessed[source["id"]] = content["units"]
                word_images[source["id"]] = content["ocr_images"]
                remaining_word_images -= len(content["ocr_images"])
                source["copy_method"] = "original_package"
                remaining_word_blocks -= len(content["units"])
                continue
            source["sha256"] = hashlib.sha256(original.read_bytes()).hexdigest()
            if not remaining:
                raise ValueError(f"Пачка превышает лимит в {MAX_TOTAL_PAGES} страниц.")
            try:
                pages = extract_pdf(original, assets / source["id"], max_pages=remaining)
            except (OSError, ValueError, RuntimeError) as exc:
                raise ValueError(f"{source['id']}: не удалось прочитать PDF ({exc}).") from None
            if not pages:
                raise ValueError(f"{source['id']}: PDF без страниц.")
            unprocessed[source["id"]] = pages
            remaining -= len(pages)

        if vision_pages is not None:
            available = {(ident, p["number"]) for ident, pages in unprocessed.items()
                         if ident in pdf_ids for p in pages}
            invalid = vision_pages - available
            if invalid:
                details = ", ".join(f"{ident}:{number}" for ident, number in sorted(invalid))
                raise ValueError(f"В оригиналах не найдены указанные страницы PDF: {details}.")

        files = []
        for source in documents:
            ident = source["id"]
            source["pages"] = []
            if source["source_format"] == "docx":
                source["pages"] = unprocessed.pop(ident)
                if reader is not None:
                    _recognize_word_images(source, word_images.pop(ident), reader)
            else:
                for page in unprocessed.pop(ident):
                    selected = vision_pages is not None and (ident, page["number"]) in vision_pages
                    page_reader = reader if vision_pages is None or selected else None
                    source["pages"].append(_restore(page, page_reader, vision_all or selected))
            filename = f"{source['id']}_recovered.docx"
            write_recovered(source, output / filename)
            source.pop("_original_docx", None)
            source.pop("_ocr_appendices", None)
            files.append(filename)
        if auto_compare and not pairs and len(documents) >= 2:
            pairs, selection = infer_comparisons(documents)
        comparisons = compare_documents(documents, pairs)
        if selection is not None:
            for item in comparisons:
                item["notes"].insert(0, selection["reasons"][(item["before"], item["after"])])
        report_name = "comparison_report.docx"
        write_report(documents, comparisons, output / report_name, auto_selection=selection)
        files.append(report_name)

    if archive:
        with ZipFile(output / "results.zip", "x", compression=ZIP_DEFLATED) as bundle:
            for file in files:
                bundle.write(output / file, arcname=file)
    summary = {
        "mode": "openai" if isinstance(reader, OpenAIVision) else "test-adapter" if reader else "local-only",
        "legal_status": "not_verified",
        "documents": [{"id": d["id"], "source": d["filename"], "sha256": d["sha256"], "word": filename,
                       "source_format": d["source_format"], "source_unit": d["source_unit"],
                       "copy_method": d.get("copy_method", "reconstructed"),
                       "pages": [{"number": p["number"], "status": p["status"], "notes": p["notes"],
                                  "source_unit": d["source_unit"],
                                  "source_kind": p.get("source_kind", "page")}
                                 for p in d["pages"]]} for d, filename in zip(documents, files)],
        "comparisons": [{k: p[k] for k in ("before", "after", "mode", "status")} for p in comparisons],
        "report": report_name,
        "archive": "results.zip" if archive else None,
        "requests_attempted": reader.requests_used if isinstance(reader, OpenAIVision) else 0,
    }
    if isinstance(reader, OpenAIVision):
        summary["requests_attempted"] = reader.requests_used
        summary["reported_usage"] = reader.usage
    if vision_pages is not None:
        summary["requested_vision_pages"] = [f"{ident}:{number}" for ident, number in sorted(vision_pages)]
    if selection is not None:
        summary["comparison_selection"] = {"mode": "automatic", "requires_review": selection["requires_review"]}
    (output / "run_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path, help="Локальный JSON с PDF/DOCX и парами сравнения")
    parser.add_argument("--output", required=True, type=Path, help="Путь к новой папке результатов")
    parser.add_argument("--zip", action="store_true", help="Собрать Word-файлы также в ZIP")
    parser.add_argument("--auto-compare", action="store_true",
                        help="Если пары не указаны, подобрать их по реквизитам в содержимом документов")
    parser.add_argument("--live", action="store_true", help="Разрешить OCR нужных страниц PDF и встроенных изображений DOCX через OpenAI API")
    parser.add_argument("--model", help="Модель Responses API с поддержкой изображений и Structured Outputs")
    key_input = parser.add_mutually_exclusive_group()
    key_input.add_argument("--prompt-key", action="store_true", help="Ввести API-ключ скрыто в локальном терминале")
    key_input.add_argument("--key-file", type=Path, help="Прочитать API-ключ из локального файла, без вывода ключа")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--vision-all", action="store_true", help="Отправлять в API также страницы с простым текстом")
    scope.add_argument("--vision-page", action="append", metavar="D01:3",
                       help="Отправлять в API только указанные страницы PDF. Можно повторить.")
    parser.add_argument("--max-requests", type=int, default=20, help="Предел запросов за запуск (по умолчанию 20)")
    args = parser.parse_args()
    if args.live and not args.model:
        parser.error("--live требует --model")
    if not args.live and (args.model or args.vision_all or args.vision_page or args.prompt_key or args.key_file):
        parser.error("--model, --vision-all, --vision-page, --prompt-key и --key-file требуют --live")
    selected_pages = None
    if args.vision_page:
        selected_pages = set()
        for item in args.vision_page:
            match = re.fullmatch(r"(D\d{2}):([1-9]\d{0,2})", item, re.ASCII | re.IGNORECASE)
            if not match:
                parser.error("Указывайте страницы в формате D01:3 (третья страница первого PDF).")
            selected_pages.add((match[1].upper(), int(match[2])))
        if len(selected_pages) > args.max_requests:
            parser.error("Для выбранных страниц требуется не меньше запросов, чем задано в --max-requests.")
    try:
        reader = None
        if args.live:
            if args.prompt_key and not sys.stdin.isatty():
                raise ValueError("Скрытый ввод ключа доступен только в интерактивном локальном терминале.")
            if args.key_file:
                key = load_key_file(args.key_file)
            elif args.prompt_key:
                with warnings.catch_warnings():
                    warnings.simplefilter("error", getpass.GetPassWarning)
                    key = getpass.getpass("OpenAI API key (input hidden): ").strip()
            else:
                key = os.environ.get("OPENAI_API_KEY", "")
            reader = OpenAIVision(key, args.model, args.max_requests)
            del key
        summary = run_batch(args.manifest, args.output, reader=reader, vision_all=args.vision_all,
                            vision_pages=selected_pages, archive=args.zip, auto_compare=args.auto_compare)
    except (EOFError, getpass.GetPassWarning):
        print("Ошибка: скрытый ввод ключа недоступен. Запустите команду в локальном PowerShell.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Запуск отменён.", file=sys.stderr)
        return 130
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1
    pages_to_review = sum(p["status"] != "native" for d in summary["documents"] for p in d["pages"])
    pairs_to_review = sum(p["status"] != "complete" for p in summary["comparisons"])
    print(f"Результат: {len(summary['documents'])} Word-копий и отчёт. "
          f"Страниц PDF/блоков Word для сверки: {pages_to_review}; пар для сверки: {pairs_to_review}.")
    if args.live:
        print(f"Попыток запроса к OpenAI API: {summary['requests_attempted']}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
