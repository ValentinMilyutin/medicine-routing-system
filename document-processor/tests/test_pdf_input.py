from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen.canvas import Canvas
from reportlab.lib.utils import ImageReader

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from demo import generate_demo
from pdf_input import MAX_RENDER_PIXELS, MAX_RENDER_SIDE, REASON_LABELS, PdfInputError, extract_pdf


def check_demo_native_pair_and_raster_fallback(tmp_path: Path) -> None:
    root = tmp_path / "demo"
    manifest_path = generate_demo(root)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert [item["file"] for item in manifest["documents"]] == ["before.pdf", "after.pdf", "scan.pdf"]
    assert manifest["comparisons"] == [{"before": "D01", "after": "D02", "mode": "revision"}]
    before = extract_pdf(root / "before.pdf", tmp_path / "before-assets")
    after = extract_pdf(root / "after.pdf", tmp_path / "after-assets")
    scan = extract_pdf(root / "scan.pdf", tmp_path / "scan-assets")
    assert len(before) == len(after) == len(scan) == 1
    assert "10 boxes" in before[0]["text"]
    assert "12 boxes" in after[0]["text"]
    for page in before + after:
        assert page["number"] == 1
        assert page["requires_vision"] is False, page["reason"]
        assert page["reason"] == REASON_LABELS["simple_native_text"]
    assert scan[0]["requires_vision"] is True
    assert REASON_LABELS["raster_image_present"] in scan[0]["reason"]
    for page in before + after + scan:
        assert isinstance(page["image_path"], Path)
        with Image.open(page["image_path"]) as image:
            assert image.mode == "RGB"
            assert image.width * image.height <= MAX_RENDER_PIXELS
            assert max(image.size) <= MAX_RENDER_SIDE
            assert min(image.size) >= 1400  # Typical A4 rendered at 2.5x, not a low-res preview.


def check_page_limit_rejects_instead_of_truncating(tmp_path: Path) -> None:
    path = tmp_path / "two.pdf"
    canvas = Canvas(str(path), pagesize=A4)
    for i in range(2):
        canvas.drawString(50, 700, f"Synthetic page {i + 1}")
        canvas.showPage()
    canvas.save()
    assets = tmp_path / "assets"
    with unittest.TestCase().assertRaisesRegex(PdfInputError, "max_pages"):
        extract_pdf(path, assets, max_pages=1)
    assert not assets.exists()
    pages = extract_pdf(path, assets, max_pages=2)
    assert [page["number"] for page in pages] == [1, 2]
    assert all(page["image_path"].is_file() for page in pages)


def check_native_vector_table_requires_vision(tmp_path: Path) -> None:
    path = tmp_path / "table.pdf"
    canvas = Canvas(str(path), pagesize=A4)
    canvas.drawString(50, 760, "Synthetic non-normative table with enough native words for extraction")
    for y in (600, 630, 660, 690):
        canvas.line(50, y, 500, y)
    for x in (50, 250, 500):
        canvas.line(x, 600, x, 690)
    canvas.drawString(60, 670, "Demo territory")
    canvas.drawString(260, 670, "Synthetic destination")
    canvas.showPage()
    canvas.save()
    page = extract_pdf(path, tmp_path / "assets")[0]
    assert page["requires_vision"] is True
    assert REASON_LABELS["vector_graphics_or_table_present"] in page["reason"]
    assert "Synthetic" in page["text"]


def check_render_dimensions_are_bounded(tmp_path: Path) -> None:
    path = tmp_path / "huge-page.pdf"
    canvas = Canvas(str(path), pagesize=(15_000, 15_000))
    canvas.drawString(50, 14_000, "Synthetic oversized page")
    canvas.showPage()
    canvas.save()
    page = extract_pdf(path, tmp_path / "assets")[0]
    with Image.open(page["image_path"]) as image:
        assert max(image.size) <= MAX_RENDER_SIDE
        assert image.width * image.height <= MAX_RENDER_PIXELS


def check_fresh_demo_directory_and_invalid_limits(tmp_path: Path) -> None:
    with unittest.TestCase().assertRaises(FileExistsError):
        generate_demo(tmp_path)
    for limit in (0, -1, True, 1.5):
        with unittest.TestCase().assertRaisesRegex(ValueError, "positive integer"):
            extract_pdf(tmp_path / "missing.pdf", tmp_path / "assets", max_pages=limit)


def check_invalid_pdf_is_an_explicit_error(tmp_path: Path) -> None:
    path = tmp_path / "invalid.pdf"
    path.write_bytes(b"not a PDF")
    with unittest.TestCase().assertRaisesRegex(PdfInputError, "could not complete"):
        extract_pdf(path, tmp_path / "assets")


class PdfInputTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="minzdrav-synthetic-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_demo_native_pair_and_raster_fallback(self) -> None:
        check_demo_native_pair_and_raster_fallback(self.root)

    def test_page_limit_rejects_instead_of_truncating(self) -> None:
        check_page_limit_rejects_instead_of_truncating(self.root)

    def test_native_vector_table_requires_vision(self) -> None:
        check_native_vector_table_requires_vision(self.root)

    def test_render_dimensions_are_bounded(self) -> None:
        check_render_dimensions_are_bounded(self.root)

    def test_fresh_demo_directory_and_invalid_limits(self) -> None:
        check_fresh_demo_directory_and_invalid_limits(self.root)

    def test_invalid_pdf_is_an_explicit_error(self) -> None:
        check_invalid_pdf_is_an_explicit_error(self.root)

    def test_borderless_native_table_requires_vision(self) -> None:
        path = self.root / "borderless.pdf"
        canvas = Canvas(str(path), pagesize=A4)
        canvas.drawString(50, 760, "Synthetic non-normative equipment delivery table")
        for y, left, right in [(700, "North territory", "Synthetic Depot A"), (670, "South territory", "Synthetic Depot B"), (640, "West territory", "Synthetic Depot C")]:
            canvas.drawString(50, y, left)
            canvas.drawString(320, y, right)
        canvas.showPage()
        canvas.save()
        page = extract_pdf(path, self.root / "assets")[0]
        self.assertTrue(page["requires_vision"])
        self.assertIn(REASON_LABELS["columnar_or_borderless_table_layout"], page["reason"])

    def test_mixed_native_text_and_image_requires_vision(self) -> None:
        path = self.root / "mixed.pdf"
        canvas = Canvas(str(path), pagesize=A4)
        canvas.drawString(50, 760, "Synthetic non-normative native text with an important raster figure")
        with Image.new("RGB", (50, 50), "gray") as image:
            canvas.drawImage(ImageReader(image), 50, 600, width=100, height=100)
        canvas.showPage()
        canvas.save()
        page = extract_pdf(path, self.root / "assets")[0]
        self.assertTrue(page["requires_vision"])
        self.assertIn(REASON_LABELS["raster_image_present"], page["reason"])
        self.assertIn("Synthetic", page["text"])

    def test_native_parser_failure_keeps_image_and_requires_vision(self) -> None:
        root = self.root / "demo"
        generate_demo(root)
        with patch("pdf_input._native_page", side_effect=ValueError("synthetic failure")):
            page = extract_pdf(root / "before.pdf", self.root / "assets")[0]
        self.assertTrue(page["requires_vision"])
        self.assertEqual(page["reason"], REASON_LABELS["native_page_extraction_failed"])
        self.assertTrue(page["image_path"].is_file())
        self.assertIn("SYNTHETIC", page["text"])


if __name__ == "__main__":
    unittest.main()
