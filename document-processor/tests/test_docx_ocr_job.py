import json
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

from docx import Document
from PIL import Image, ImageDraw

from demo import generate_demo
from process_batch import run_batch
from vision import VisionError


class ScannedTableReader:
    def __init__(self, values=("10", "12")):
        self.values = iter(values)
        self.calls = []

    def read(self, image_path):
        self.calls.append(image_path)
        with Image.open(image_path) as image:
            if image.format != "PNG":
                raise AssertionError("A safe normalized image is required")
        return {"blocks": [{"kind": "table", "text": "Учебная таблица", "header_rows": 1, "review": False,
                            "rows": [["Параметр", "Значение"], ["Коробок на складе", next(self.values)]]}],
                "needs_review": False}


class WordOcrJobs(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.before = self._source("old.docx", "10")
        self.after = self._source("new.docx", "12")

    def _source(self, name, value):
        raster = self.root / f"{name}.png"
        with Image.new("RGB", (720, 420), "white") as image:
            canvas = ImageDraw.Draw(image)
            canvas.rectangle((20, 20, 700, 400), outline="black", width=4)
            canvas.text((45, 30), "Synthetic routing test", fill="black")
            canvas.text((70, 210), value, fill="black")
            image.save(raster)
        doc = Document()
        doc.add_paragraph("Вымышленный пример для тестирования")
        doc.add_picture(str(raster))
        output = self.root / name
        doc.save(output)
        return output

    def _manifest(self, before=None):
        file = self.root / "manifest.json"
        file.write_text(json.dumps({
            "documents": [{"file": str(before or self.before), "label": "До", "kind": "revision"},
                          {"file": str(self.after), "label": "После", "kind": "revision"}],
            "comparisons": [{"before": "D01", "after": "D02", "mode": "revision"}],
        }), encoding="utf-8")
        return file

    def test_word_only_ocr_appends_editable_table_and_compares_with_word_anchors(self):
        reader = ScannedTableReader()
        output = self.root / "result"
        summary = run_batch(self._manifest(), output, reader=reader, archive=True)
        self.assertEqual(len(reader.calls), 2)
        self.assertEqual(summary["comparisons"][0]["status"], "requires_review")
        for doc, value, original in zip(summary["documents"], ("10", "12"), (self.before, self.after)):
            self.assertEqual(doc["copy_method"], "original_with_ocr_appendix")
            self.assertEqual(doc["pages"][1]["status"], "vision")
            result = Document(output / doc["word"])
            self.assertIn("Вымышленный пример", result.paragraphs[0].text)
            self.assertEqual(len(result.inline_shapes), 1)
            self.assertEqual(result.tables[-1].cell(1, 1).text, value)
            self.assertIn("Блок Word 2 изображение 1", [paragraph.text for paragraph in result.paragraphs])
            with ZipFile(original) as left, ZipFile(output / doc["word"]) as right:
                self.assertEqual(set(left.namelist()), set(right.namelist()))
                for part in left.namelist():
                    if part != "word/document.xml":
                        self.assertEqual(left.read(part), right.read(part), part)
        report = "\n".join(p.text for p in Document(output / "comparison_report.docx").paragraphs)
        self.assertIn("D01, блок Word 2", report)
        self.assertIn("D02, блок Word 2", report)
        self.assertIn("Коробок на складе | 10", report)
        self.assertIn("Коробок на складе | 12", report)
        with ZipFile(output / "results.zip") as bundle:
            self.assertEqual(len(bundle.namelist()), 3)

    def test_explicit_pdf_pages_do_not_send_docx_images(self):
        inputs = self.root / "pdfs"
        generate_demo(inputs)
        reader = ScannedTableReader(("10",))
        output = self.root / "result"
        summary = run_batch(self._manifest(inputs / "scan.pdf"), output, reader=reader,
                            vision_pages={("D01", 1)})
        self.assertEqual(len(reader.calls), 1)
        self.assertEqual(summary["documents"][1]["copy_method"], "original_package")
        self.assertEqual((output / "D02_recovered.docx").read_bytes(), self.after.read_bytes())

    def test_failed_recognition_preserves_originals_and_marks_review(self):
        class Fails:
            def read(self, _):
                raise VisionError("Учебный отказ OCR.")

        output = self.root / "result"
        summary = run_batch(self._manifest(), output, reader=Fails())
        self.assertEqual(summary["comparisons"][0]["status"], "requires_review")
        for source, original in zip(summary["documents"], (self.before, self.after)):
            self.assertEqual(source["copy_method"], "original_package")
            self.assertEqual((output / source["word"]).read_bytes(), original.read_bytes())
            self.assertTrue(any("Учебный отказ" in note for unit in source["pages"] for note in unit["notes"]))
