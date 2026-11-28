from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

from docx import Document

from demo import generate_demo
from process_batch import run_batch
from vision import VisionError


class FixtureVision:
    """Prewritten expected OCR for synthetic scan only; not a model or benchmark."""

    def __init__(self):
        self.calls = []

    def read(self, image_path: Path) -> dict:
        self.calls.append(image_path)
        return {"needs_review": False, "blocks": [
            {"kind": "text", "text": "SYNTHETIC NON-NORMATIVE SCAN\nInvented equipment deliveries - no medical or legal data",
             "rows": [], "header_rows": 0, "review": False},
            {"kind": "table", "text": "Rasterized table", "header_rows": 1, "review": False,
             "rows": [["Demo territory", "Boxes", "Destination"], ["North", "Up to 10", "Depot A"],
                      ["North", "Over 10", "Depot B"], ["South", "Any", "Depot C"]]},
            {"kind": "image", "text": "Rasterized routing scheme", "rows": [], "header_rows": 0, "review": True},
            {"kind": "text", "text": "Testing fixture only. Not an actual order or organization.",
             "rows": [], "header_rows": 0, "review": False},
        ]}


class FailingVision:
    def read(self, image_path: Path):
        raise VisionError("Контрольная ошибка распознавания.")


class BatchTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.manifest = generate_demo(self.root / "input")
        self.output = self.root / "results"

    def test_local_batch_creates_exactly_n_plus_one_with_report_evidence(self):
        result = run_batch(self.manifest, self.output, archive=True)
        names = {f"D0{i}_recovered.docx" for i in range(1, 4)} | {"comparison_report.docx"}
        self.assertEqual({p.name for p in self.output.glob("*.docx")}, names)
        with ZipFile(self.output / "results.zip") as archive:
            self.assertEqual(set(archive.namelist()), names)
            self.assertIsNone(archive.testzip())
        self.assertEqual(result["mode"], "local-only")
        self.assertEqual(result["legal_status"], "not_verified")
        self.assertEqual([d["pages"][0]["status"] for d in result["documents"]], ["native", "native", "review"])
        report = Document(self.output / "comparison_report.docx")
        body = "\n".join(p.text for p in report.paragraphs)
        self.assertIn("up to 10 boxes", body)
        self.assertIn("up to 12 boxes", body)
        self.assertIn("D01, стр. PDF 1", body)
        self.assertIn("D02, стр. PDF 1", body)
        self.assertEqual(len(Document(self.output / "D03_recovered.docx").inline_shapes), 1)
        self.assertEqual(len(Document(self.output / "D03_recovered.docx").tables), 0)
        with self.assertRaises(FileExistsError):
            run_batch(self.manifest, self.output)

    def test_fixture_adapter_recovers_editable_table_and_keeps_scheme(self):
        adapter = FixtureVision()
        result = run_batch(self.manifest, self.output, reader=adapter)
        self.assertEqual(result["mode"], "test-adapter")
        self.assertEqual(len(adapter.calls), 1)
        self.assertEqual(result["documents"][2]["pages"][0]["status"], "vision")
        document = Document(self.output / "D03_recovered.docx")
        self.assertEqual(len(document.tables), 1)
        self.assertEqual(document.tables[0].cell(3, 2).text, "Depot C")
        self.assertEqual(len(document.inline_shapes), 1)

    def test_vision_failure_never_silently_drops_page(self):
        result = run_batch(self.manifest, self.output, reader=FailingVision())
        scan_page = result["documents"][2]["pages"][0]
        self.assertEqual(scan_page["status"], "review")
        self.assertIn("Контрольная ошибка распознавания.", scan_page["notes"])
        self.assertEqual(len(Document(self.output / "D03_recovered.docx").inline_shapes), 1)

    def test_selected_vision_page_never_submits_other_pages(self):
        adapter = FixtureVision()
        result = run_batch(self.manifest, self.output, reader=adapter, vision_pages={("D01", 1)})
        self.assertEqual(result["requested_vision_pages"], ["D01:1"])
        self.assertEqual([p.parent.name for p in adapter.calls], ["D01"])
        self.assertEqual([d["pages"][0]["status"] for d in result["documents"]], ["vision", "native", "review"])

    def test_out_of_range_selected_page_is_rejected_before_any_call(self):
        adapter = FixtureVision()
        with self.assertRaisesRegex(ValueError, "D02:2"):
            run_batch(self.manifest, self.output, reader=adapter, vision_pages={("D01", 1), ("D02", 2)})
        self.assertFalse(adapter.calls)

    def test_reject_manifest_with_amendment_used_as_revision(self):
        manifest = json.loads(self.manifest.read_text(encoding="utf8"))
        manifest["documents"][1]["kind"] = "amendment"
        self.manifest.write_text(json.dumps(manifest), encoding="utf8")
        with self.assertRaises(ValueError):
            run_batch(self.manifest, self.output)
        self.assertFalse(self.output.exists())
