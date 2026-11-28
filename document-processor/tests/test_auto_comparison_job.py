"""Synthetic local end-to-end chronology tests; no real orders, OCR or API."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from docx import Document
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

from process_batch import run_batch


_ACT = "Приказ от 01.02.2022 № 302-Д"
_SYNTHETIC = "Синтетический ненормативный пример. Не реальный приказ."
_OLDER = "02.03.2023"
_NEWER = "05.06.2024"


class AutomaticComparisonJobs(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def _word(self, filename: str, revision: str | None, value: str) -> Path:
        document = Document()
        document.add_paragraph(_SYNTHETIC)
        document.add_paragraph(_ACT)
        if revision:
            document.add_paragraph(f"Редакция от {revision}")
        table = document.add_table(rows=2, cols=3)
        rows = [["Учебная территория", "Коробок", "Вымышленный пункт"],
                ["Синтетический Север", value, "Склад А"]]
        for row, values in zip(table.rows, rows):
            for cell, text in zip(row.cells, values):
                cell.text = text
        document.add_paragraph(f"Плановый предел коробок: {value}")
        path = self.root / filename
        document.save(path)
        return path

    def _pdf(self, filename: str, revision: str, value: str) -> Path:
        # A real Cyrillic font gives native searchable PDF text, not an image.
        font_path = Path("C:/Windows/Fonts/arial.ttf")
        if not font_path.is_file():
            self.skipTest("Bundled test host has no Windows Arial for the optional native Cyrillic PDF fixture")
        name = "SyntheticAutoComparisonArial"
        pdfmetrics.registerFont(TTFont(name, str(font_path)))
        path = self.root / filename
        pdf = canvas.Canvas(str(path), pagesize=(612, 792), invariant=1)
        pdf.setFont(name, 11)
        for line, y in zip((_SYNTHETIC, _ACT, f"Редакция от {revision}",
                            f"Плановый предел коробок: {value}"), (740, 710, 680, 650)):
            pdf.drawString(45, y, line)
        pdf.save()
        return path

    def _manifest(self, sources: list[Path], comparisons=None) -> Path:
        manifest = self.root / "manifest.json"
        manifest.write_text(json.dumps({
            "documents": [{"file": str(path), "label": label, "kind": "revision"}
                          for path, label in zip(sources, ("Устаревший архив", "Самая новая версия"))],
            "comparisons": comparisons or [],
        }, ensure_ascii=False), encoding="utf-8")
        return manifest

    @staticmethod
    def _report_text(output: Path, summary: dict) -> str:
        report = Document(output / summary["report"])
        return "\n".join([*(paragraph.text for paragraph in report.paragraphs),
                          *(cell.text for table in report.tables for row in table.rows for cell in row.cells)])

    def test_newest_docx_inserted_first_uses_revision_date_not_act_date_or_filename(self):
        newer = self._word("old-1900-01-01.docx", _NEWER, "12")
        older = self._word("latest-2099-12-31.docx", _OLDER, "10")
        output = self.root / "result"
        summary = run_batch(self._manifest([newer, older]), output, auto_compare=True)
        self.assertEqual([(pair["before"], pair["after"], pair["mode"])
                          for pair in summary["comparisons"]], [("D02", "D01", "revision")])
        self.assertEqual(summary["requests_attempted"], 0)
        self.assertEqual(summary["mode"], "local-only")
        self.assertTrue(all(unit["status"] == "native" for document in summary["documents"]
                            for unit in document["pages"]))
        self.assertEqual((output / "D01_recovered.docx").read_bytes(), newer.read_bytes())
        self.assertEqual((output / "D02_recovered.docx").read_bytes(), older.read_bytes())
        report = self._report_text(output, summary)
        self.assertIn("Сравнение D02 и D01", report)
        self.assertIn("D02, блок Word 4", report)
        self.assertIn("D01, блок Word 4", report)
        self.assertIn("Синтетический Север | 10 | Склад А", report)
        self.assertIn("Синтетический Север | 12 | Склад А", report)
        self.assertIn(_OLDER, report)
        self.assertIn(_NEWER, report)

    def test_auto_comparison_handles_both_native_pdf_word_directions(self):
        for newer_format in ("docx", "pdf"):
            with self.subTest(newer_format=newer_format):
                if newer_format == "docx":
                    newer = self._word("archive-old.docx", _NEWER, "12")
                    older = self._pdf("current-new.pdf", _OLDER, "10")
                else:
                    newer = self._pdf("archive-old.pdf", _NEWER, "12")
                    older = self._word("current-new.docx", _OLDER, "10")
                output = self.root / f"mixed-{newer_format}"
                summary = run_batch(self._manifest([newer, older]), output, auto_compare=True)
                self.assertEqual([(pair["before"], pair["after"]) for pair in summary["comparisons"]], [("D02", "D01")])
                self.assertEqual(summary["requests_attempted"], 0)
                self.assertEqual({source["source_format"] for source in summary["documents"]}, {"pdf", "docx"})
                self.assertTrue(all(unit["status"] == "native" for document in summary["documents"]
                                    for unit in document["pages"]))
                report = self._report_text(output, summary)
                self.assertIn("Сравнение D02 и D01", report)
                if newer_format == "docx":
                    self.assertIn("D02, стр. PDF 1", report)
                    self.assertIn("D01, блок Word", report)
                else:
                    self.assertIn("D02, блок Word", report)
                    self.assertIn("D01, стр. PDF 1", report)
                self.assertIn("Плановый предел коробок: 10", report)
                self.assertIn("Плановый предел коробок: 12", report)

    def test_explicit_manual_pair_has_priority_over_auto_direction(self):
        newer = self._word("old.docx", _NEWER, "12")
        older = self._word("new.docx", _OLDER, "10")
        declared = [{"before": "D01", "after": "D02", "mode": "revision"}]
        summary = run_batch(self._manifest([newer, older], declared), self.root / "manual", auto_compare=True)
        self.assertEqual([(pair["before"], pair["after"], pair["mode"])
                          for pair in summary["comparisons"]], [("D01", "D02", "revision")])

    def test_equal_or_missing_revision_dates_do_not_guess_by_filename(self):
        for revision in (_OLDER, None):
            with self.subTest(revision=revision):
                first = self._word("old-1900.docx", revision, "12")
                second = self._word("new-2099.docx", revision, "10")
                output = self.root / ("tie" if revision else "no-revision")
                summary = run_batch(self._manifest([first, second]), output, auto_compare=True)
                self.assertEqual(summary["comparisons"], [])
                self.assertTrue((output / summary["report"]).is_file())
                self.assertEqual(summary["requests_attempted"], 0)


if __name__ == "__main__":
    unittest.main()
