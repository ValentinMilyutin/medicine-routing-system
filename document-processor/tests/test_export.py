import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

from docx import Document
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from PIL import Image

from export import write_recovered, write_report


def _source(doc_id, **kwargs):
    return {
        "id": doc_id,
        "filename": f"{doc_id}.pdf",
        "label": f"Учебный документ {doc_id}",
        "kind": "revision",
        "source_url": None,
        "sha256": "f" * 64,
        "pages": [],
        **kwargs,
    }


def _block(kind, **kwargs):
    return {"kind": kind, "text": "", "rows": [], "image_path": None, "review": False, "note": "", **kwargs}


class WordExportTests(unittest.TestCase):
    def test_recovery_embeds_images_and_keeps_table_editable(self):
        with tempfile.TemporaryDirectory() as dirname:
            folder = Path(dirname)
            image = folder / "page.png"
            Image.new("RGB", (192, 96), "#efeedd").save(image)
            path = folder / "copy.docx"
            write_recovered(
                _source(
                    "D01", source_url="https://example.org/source.pdf",
                    pages=[{
                        "number": 7, "status": "vision", "notes": ["Нужна проверка числа в таблице."],
                        "blocks": [
                            _block("text", text="Сохранено число 12,5.\nНовая строка."),
                            _block("table", rows=[["Пункт", "Значение"], ["А", "0,5"], ["Б", ""]], header_rows=1),
                            _block("image", image_path=image),
                        ],
                    }],
                ),
                path,
            )
            package = Document(path)
            texts = "\n".join(paragraph.text for paragraph in package.paragraphs)
            self.assertIn("Правовой статус: не проверен", texts)
            self.assertIn("Страница PDF 7", texts)
            self.assertIn("Сохранено число 12,5.\nНовая строка.", texts)
            self.assertIn("распознана автоматически", texts)
            self.assertEqual([[c.text for c in row.cells] for row in package.tables[0].rows], [["Пункт", "Значение"], ["А", "0,5"], ["Б", ""]])
            self.assertIn("w:tblHeader", package.tables[0].rows[0]._tr.xml)
            self.assertEqual(len(package.inline_shapes), 1)
            self.assertIn("страница PDF 7", package.inline_shapes[0]._inline.docPr.get("descr"))
            self.assertEqual([rel.target_ref for rel in package.part.rels.values() if rel.reltype == RT.HYPERLINK], ["https://example.org/source.pdf"])
            with ZipFile(path) as archive:
                images = [entry for entry in archive.namelist() if entry.startswith("word/media/")]
                self.assertEqual(len(images), 1)
                self.assertEqual(archive.read(images[0]), image.read_bytes())

    def test_report_shows_exact_quotes_locations_and_date_scope(self):
        with tempfile.TemporaryDirectory() as dirname:
            path = Path(dirname) / "report.docx"
            documents = [
                _source("D01", document_date="2024-01-01", source_url="file:///some/file.pdf"),
                _source("D02", document_date="2025-01-01"),
            ]
            write_report(documents, [{
                "before": "D01", "after": "D02", "mode": "revision", "status": "complete", "notes": [],
                "changes": [{
                    "type": "changed", "category": "Числовое значение",
                    "before": "Маркер 12,5", "after": "Маркер 15,0", "before_page": 4, "after_page": 3, "note": "",
                }],
            }], path)
            package = Document(path)
            texts = "\n".join(paragraph.text for paragraph in package.paragraphs)
            self.assertIn("До (D01, стр. PDF 4): Маркер 12,5", texts)
            self.assertIn("После (D02, стр. PDF 3): Маркер 15,0", texts)
            self.assertIn("Самый поздний по указанной дате в этой подборке: D02", texts)
            self.assertIn("Правовой статус: не проверен", texts)
            self.assertFalse(any(rel.reltype == RT.HYPERLINK for rel in package.part.rels.values()))

    def test_missing_or_identical_dates_do_not_choose_candidate(self):
        with tempfile.TemporaryDirectory() as dirname:
            path = Path(dirname) / "report.docx"
            for other in (None, "2025-01-01"):
                with self.subTest(other=other):
                    write_report([_source("D01", document_date="2025-01-01"), _source("D02", document_date=other)], [], path)
                    texts = "\n".join(p.text for p in Document(path).paragraphs)
                    self.assertIn("Самый поздний по дате документ не определён", texts)
                    self.assertIn("Пары для сравнения не заданы", texts)


if __name__ == "__main__":
    unittest.main()
