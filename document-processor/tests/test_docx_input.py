from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
import warnings
from xml.etree import ElementTree as ET
from pathlib import Path
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile

from docx import Document
from docx.enum.style import WD_STYLE_TYPE
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import OxmlElement
from PIL import Image

from compare import compare_documents
from demo import generate_demo
from docx_input import DocxInputError, extract_docx
from pdf_input import extract_pdf
from process_batch import run_batch


def make_native(path: Path, threshold: int = 10) -> Path:
    """Public synthetic factory for local worker smoke tests; no clinical data."""
    document = Document()
    document.add_paragraph("SYNTHETIC NON-NORMATIVE equipment routing example")
    document.add_paragraph("")  # Source block 2 must not disappear from provenance.
    table = document.add_table(rows=3, cols=3)
    values = [["Demo zone", "Boxes", "Synthetic destination"],
              ["North", f"Up to {threshold}", "Depot A, 10 Sample Street"],
              ["South", "Any", "Depot B, 20 Sample Street"]]
    for row, entries in zip(table.rows, values):
        for cell, value in zip(row.cells, entries):
            cell.text = value
    document.add_paragraph(f"Batch size threshold: {threshold}")  # Source block 4.
    document.save(path)
    return path


def _rewrite(source: Path, target: Path, updates: dict[str, bytes]) -> Path:
    with ZipFile(source) as archive:
        parts = {name: archive.read(name) for name in archive.namelist()}
    parts.update(updates)
    with ZipFile(target, "w", compression=ZIP_DEFLATED) as archive:
        for name, value in parts.items():
            archive.writestr(name, value)
    return target


class CountingReader:
    def __init__(self):
        self.calls = []

    def read(self, path):
        self.calls.append(path)
        raise AssertionError("DOCX must not be rendered or submitted to Vision")


class DocxInputTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.native = make_native(self.root / "before.docx")

    def _manifest(self, entries: list[Path], comparisons=None):
        path = self.root / "manifest.json"
        path.write_text(json.dumps({
            "documents": [{"file": str(p), "label": f"Synthetic {i}", "kind": "revision"}
                          for i, p in enumerate(entries, 1)],
            "comparisons": comparisons or [],
        }), encoding="utf8")
        return path

    def test_native_paragraphs_empty_blocks_and_table_have_true_source_numbers(self):
        result = extract_docx(self.native)
        units = result["units"]
        self.assertEqual([unit["number"] for unit in units], [1, 2, 3, 4])
        self.assertEqual([unit["source_kind"] for unit in units], ["p", "p", "tbl", "p"])
        self.assertTrue(all(unit["status"] == "native" for unit in units))
        self.assertEqual(units[1]["blocks"][0]["text"], "")
        self.assertEqual(units[2]["blocks"][0]["rows"][1],
                         ["North", "Up to 10", "Depot A, 10 Sample Street"])
        self.assertEqual(result["original_bytes"], self.native.read_bytes())

    def test_two_docx_comparison_and_byte_identical_editable_copies(self):
        after = make_native(self.root / "after.docx", 12)
        manifest = self._manifest([self.native, after], [{"before": "D01", "after": "D02", "mode": "revision"}])
        reader = CountingReader()
        output = self.root / "results"
        result = run_batch(manifest, output, reader=reader, vision_all=True, archive=True)
        self.assertFalse(reader.calls)
        self.assertEqual(result["requests_attempted"], 0)
        self.assertEqual(result["comparisons"][0]["status"], "complete")
        for index, original in enumerate([self.native, after], 1):
            recovered = output / f"D{index:02}_recovered.docx"
            self.assertEqual(recovered.read_bytes(), original.read_bytes())
            source = result["documents"][index - 1]
            self.assertEqual(source["sha256"], hashlib.sha256(original.read_bytes()).hexdigest())
            self.assertEqual(source["copy_method"], "original_package")
            self.assertEqual(source["source_unit"], "body_block")
            self.assertEqual(len(Document(recovered).tables), 1)
        text = "\n".join(p.text for p in Document(output / "comparison_report.docx").paragraphs)
        self.assertIn("D01, блок Word 3", text)
        self.assertIn("D02, блок Word 4", text)
        self.assertNotIn("D01, стр. PDF", text)
        self.assertIn("Up to 10", text)
        self.assertIn("Up to 12", text)
        with ZipFile(output / "results.zip") as archive:
            self.assertEqual(set(archive.namelist()), {"D01_recovered.docx", "D02_recovered.docx", "comparison_report.docx"})

    def test_mixed_pdf_docx_comparison_keeps_each_source_unit(self):
        demo = generate_demo(self.root / "pdf-input")
        pdf = demo.parent / "before.pdf"
        text = extract_pdf(pdf, self.root / "images")[0]["text"]
        document = Document()
        for line in text.splitlines():
            document.add_paragraph(line.replace("up to 10 boxes", "up to 12 boxes"))
        after = self.root / "after.docx"
        document.save(after)
        result = run_batch(self._manifest([pdf, after], [{"before": "D01", "after": "D02", "mode": "revision"}]),
                           self.root / "mixed")
        self.assertEqual(result["comparisons"][0]["status"], "complete")
        self.assertEqual([source["source_format"] for source in result["documents"]], ["pdf", "docx"])
        report = "\n".join(p.text for p in Document(self.root / "mixed" / "comparison_report.docx").paragraphs)
        self.assertIn("D01, стр. PDF 1", report)
        self.assertIn("D02, блок Word", report)

    def test_visuals_and_merged_cells_preserved_in_original_copy_and_reviewed(self):
        image = self.root / "synthetic.png"
        Image.new("RGB", (40, 20), "navy").save(image)
        document = Document(self.native)
        document.add_picture(str(image))
        document.tables[0].cell(0, 0).merge(document.tables[0].cell(0, 1))
        path = self.root / "mixed.docx"
        document.save(path)
        units = extract_docx(path)["units"]
        self.assertEqual(units[2]["status"], "review")
        self.assertEqual(units[-1]["status"], "review")
        output = self.root / "mixed-result"
        result = run_batch(self._manifest([path, self.native], [{"before": "D01", "after": "D02", "mode": "revision"}]), output)
        self.assertEqual(result["comparisons"][0]["status"], "requires_review")
        self.assertEqual((output / "D01_recovered.docx").read_bytes(), path.read_bytes())
        with ZipFile(output / "D01_recovered.docx") as archive:
            self.assertEqual(archive.read("word/media/image1.png"), image.read_bytes())

    def test_headers_and_numbered_styles_cannot_claim_complete_text_comparison(self):
        document = Document(self.native)
        document.sections[0].header.paragraphs[0].text = "Synthetic header, not indexed"
        document.add_paragraph("Automatic list marker", style="List Bullet")
        path = self.root / "header.docx"
        document.save(path)
        units = extract_docx(path)["units"]
        self.assertTrue(all(unit["status"] == "review" for unit in units))
        self.assertIn("нумерация", " ".join(units[-1]["notes"]))

    def test_nonstandard_part_names_do_not_hide_headers_or_active_content(self):
        document = Document(self.native)
        document.sections[0].header.paragraphs[0].text = "Synthetic visible header"
        source = self.root / "header-source.docx"
        document.save(source)
        with ZipFile(source) as archive:
            parts = {name: archive.read(name) for name in archive.namelist()}
        parts["word/preamble.xml"] = parts.pop("word/header1.xml")
        parts["[Content_Types].xml"] = parts["[Content_Types].xml"].replace(b"/word/header1.xml", b"/word/preamble.xml")
        rels = parts["word/_rels/document.xml.rels"].replace(b'"header1.xml"', b'"preamble.xml"')
        parts["word/_rels/document.xml.rels"] = rels
        renamed = self.root / "renamed-header.docx"
        with ZipFile(renamed, "w", compression=ZIP_DEFLATED) as archive:
            for name, value in parts.items():
                archive.writestr(name, value)
        self.assertTrue(all(unit["status"] == "review" for unit in extract_docx(renamed)["units"]))
        # Active content cannot bypass the guard by using an innocent filename.
        for rel_suffix in (b"/oleObject", b"/control", b"/package", b"/vbaProject"):
            with self.subTest(rel_suffix=rel_suffix):
                path = _rewrite(renamed, self.root / "active.docx", {
                    "word/_rels/document.xml.rels": rels.replace(b"/header\"", rel_suffix + b'"'),
                })
                with self.assertRaises(DocxInputError):
                    extract_docx(path)
        path = _rewrite(renamed, self.root / "active-type.docx", {
            "[Content_Types].xml": parts["[Content_Types].xml"].replace(
                b"application/vnd.openxmlformats-officedocument.wordprocessingml.header+xml",
                b"application/vnd.ms-office.activeX+xml"),
        })
        with self.assertRaises(DocxInputError):
            extract_docx(path)

    def test_inherited_semantic_character_styles_and_defaults_require_review(self):
        document = Document(self.native)
        base = document.styles.add_style("SyntheticSuperscript", WD_STYLE_TYPE.CHARACTER)
        base.font.superscript = True
        child = document.styles.add_style("SyntheticInherited", WD_STYLE_TYPE.CHARACTER)
        child.base_style = base
        paragraph = document.add_paragraph("10")
        paragraph.add_run("2").style = child
        path = self.root / "styled.docx"
        document.save(path)
        unit = extract_docx(path)["units"][-1]
        self.assertEqual(unit["blocks"][0]["text"], "102")
        self.assertEqual(unit["status"], "review")
        self.assertIn("надстрочные", " ".join(unit["notes"]))
        # A valid styles part may have a nonstandard OPC name.
        with ZipFile(path) as archive:
            parts = {name: archive.read(name) for name in archive.namelist()}
        for styles_name in ("custom-formatting.xml", "custom-formatting.data"):
            with self.subTest(styles_part=styles_name):
                renamed_parts = dict(parts)
                renamed_parts[f"word/{styles_name}"] = renamed_parts.pop("word/styles.xml")
                for name in ("[Content_Types].xml", "word/_rels/document.xml.rels"):
                    renamed_parts[name] = renamed_parts[name].replace(b"styles.xml", styles_name.encode("ascii"))
                renamed = self.root / "renamed-styles.docx"
                with ZipFile(renamed, "w", compression=ZIP_DEFLATED) as archive:
                    for name, value in renamed_parts.items():
                        archive.writestr(name, value)
                self.assertEqual(extract_docx(renamed)["units"][-1]["status"], "review")
        document.styles["Default Paragraph Font"].font.hidden = True
        default = self.root / "default-hidden.docx"
        document.save(default)
        self.assertTrue(all(unit["status"] == "review" for unit in extract_docx(default)["units"]
                            if unit["number"] != 2))  # Empty paragraph has no hidden run.

    def test_external_hyperlinks_reviewed_without_fetch_and_external_images_rejected(self):
        document = Document(self.native)
        document.part.relate_to("https://example.invalid/demo", RT.HYPERLINK, is_external=True)
        linked = self.root / "linked.docx"
        document.save(linked)
        self.assertTrue(all(unit["status"] == "review" for unit in extract_docx(linked)["units"]))
        document.part.relate_to("https://example.invalid/image.png", RT.IMAGE, is_external=True)
        document.save(linked)
        with self.assertRaisesRegex(DocxInputError, "внешние ресурсы"):
            extract_docx(linked)

    def test_word_blocks_never_accepted_as_vision_pages(self):
        reader = CountingReader()
        with self.assertRaisesRegex(ValueError, "не блоки Word"):
            run_batch(self._manifest([self.native]), self.root / "bad-vision", reader=reader,
                      vision_pages={("D01", 1)})
        self.assertFalse(reader.calls)
        self.assertFalse((self.root / "bad-vision").exists())

    def test_hidden_tracked_and_unknown_content_never_silently_disappears(self):
        with ZipFile(self.native) as archive:
            original = archive.read("word/document.xml")
        replacements = [
            (b"<w:r>", b"<w:r><w:rPr><w:vanish/></w:rPr>"),
            (b"<w:r>", b"<w:r><w:unrecognizedDisplay/>"),
            (b"<w:r>", b'<w:r><x:t xmlns:x="urn:unknown">Opaque</x:t>'),
            (b"<w:r>", b"<w:r><w:ins/>"),
        ]
        for old, new in replacements:
            with self.subTest(insertion=new):
                path = _rewrite(self.native, self.root / "special.docx",
                                {"word/document.xml": original.replace(old, new, 1)})
                result = extract_docx(path)
                self.assertEqual(result["units"][0]["status"], "review")
                self.assertEqual(result["original_bytes"], path.read_bytes())

    def test_duplicate_and_zip_encrypted_parts_are_rejected(self):
        duplicate = self.root / "duplicate.docx"
        duplicate.write_bytes(self.native.read_bytes())
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            with ZipFile(duplicate, "a") as archive:
                archive.writestr("word/document.xml", b"<duplicate/>")
        with self.assertRaisesRegex(DocxInputError, "повторяющиеся"):
            extract_docx(duplicate)
        encrypted = bytearray(self.native.read_bytes())
        for signature, offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
            location = encrypted.find(signature)
            self.assertGreaterEqual(location, 0)
            encrypted[location + offset] |= 1
        path = self.root / "encrypted.docx"
        path.write_bytes(encrypted)
        with self.assertRaisesRegex(DocxInputError, "Зашифрованные части"):
            extract_docx(path)

    def test_invalid_docx_preflight_finishes_before_any_pdf_vision_call(self):
        demo = generate_demo(self.root / "pdf-input")
        broken = self.root / "invalid.docx"
        broken.write_bytes(b"Not a ZIP")
        reader = CountingReader()
        with self.assertRaisesRegex(ValueError, "DOCX"):
            run_batch(self._manifest([demo.parent / "scan.pdf", broken]), self.root / "preflight", reader=reader)
        self.assertFalse(reader.calls)
        self.assertFalse(list((self.root / "preflight").glob("*.docx")))

    def test_rejects_macro_legacy_encrypted_invalid_and_unsafe_packages(self):
        legacy = self.root / "legacy.docx"
        legacy.write_bytes(bytes.fromhex("D0CF11E0A1B11AE1") + b"placeholder")
        with self.assertRaisesRegex(DocxInputError, "Зашифрованный"):
            extract_docx(legacy)
        for updates in ({"../escape.xml": b"<x/>"}, {"word/vbaProject.bin": b"synthetic"},
                        {"word/document.xml": b"<broken"},
                        {"word/document.xml": b'<!DOCTYPE x [<!ENTITY a "z">]><x>&a;</x>'}):
            with self.subTest(parts=list(updates)):
                with self.assertRaises(DocxInputError):
                    extract_docx(_rewrite(self.native, self.root / "unsafe.docx", updates))
        with ZipFile(self.native) as archive:
            types = archive.read("[Content_Types].xml")
        types = types.replace(b"wordprocessingml.document.main+xml", b"word.document.macroEnabled.main+xml")
        with self.assertRaisesRegex(DocxInputError, "макросами"):
            extract_docx(_rewrite(self.native, self.root / "macro.docx", {"[Content_Types].xml": types}))
        macro_suffix = self.root / "source.docm"
        macro_suffix.write_bytes(self.native.read_bytes())
        with self.assertRaisesRegex(DocxInputError, "не .docm"):
            extract_docx(macro_suffix)

    def test_zip_and_block_resource_limits_do_not_truncate(self):
        with self.assertRaisesRegex(DocxInputError, "предел"):
            extract_docx(self.native, max_blocks=3)
        for bad in (0, True, 10_001):
            with self.subTest(max_blocks=bad), self.assertRaises(DocxInputError):
                extract_docx(self.native, max_blocks=bad)
        with patch("docx_input.MAX_PART_BYTES", 100):
            with self.assertRaisesRegex(DocxInputError, "размера"):
                extract_docx(self.native)
        with patch("docx_input.MAX_PARTS", 2):
            with self.assertRaisesRegex(DocxInputError, "числа частей"):
                extract_docx(self.native)
        with patch("docx_input.MAX_TEXT_CHARS", 10):
            with self.assertRaisesRegex(DocxInputError, "символов"):
                extract_docx(self.native)


class DocxRasterOcrTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.image = self.root / "synthetic.png"
        Image.new("RGBA", (120, 60), (10, 80, 140, 180)).save(self.image)
        self.source = self.root / "source.docx"
        self.assets = self.root / "ocr-assets"

    def make_images(self, count=1, *, table=False, same_paragraph=False):
        make_native(self.source)
        document = Document(self.source)
        shapes = []
        if table:
            shapes.append(document.tables[0].cell(1, 0).paragraphs[0].add_run().add_picture(str(self.image)))
        paragraph = document.add_paragraph()
        for index in range(count):
            if index and not same_paragraph:
                paragraph = document.add_paragraph()
            shapes.append(paragraph.add_run().add_picture(str(self.image)))
        document.save(self.source)
        return document, shapes

    def test_true_body_blocks_indices_original_bytes_and_lazy_default(self):
        self.make_images(2, table=True, same_paragraph=True)
        original = self.source.read_bytes()
        result = extract_docx(self.source)
        self.assertEqual(result["original_bytes"], original)
        self.assertEqual(result["ocr_images"], [])
        self.assertFalse(self.assets.exists())
        result = extract_docx(self.source, ocr_assets=self.assets)
        self.assertEqual([(item["number"], item["index"]) for item in result["ocr_images"]], [(3, 1), (5, 1), (5, 2)])
        # Repeated package image references reuse one normalized asset, not decode work.
        self.assertEqual(len({item["image_path"] for item in result["ocr_images"]}), 1)
        self.assertEqual(result["original_bytes"], original)
        with Image.open(result["ocr_images"][0]["image_path"]) as image:
            self.assertEqual((image.format, image.mode, image.size), ("PNG", "RGB", (120, 60)))
            self.assertFalse(image.info.get("exif"))

    def test_limits_zero_twenty_and_invalid_without_modifying_source(self):
        self.make_images(25)
        original = self.source.read_bytes()
        result = extract_docx(self.source, ocr_assets=self.assets, ocr_max_images=0)
        self.assertEqual(result["ocr_images"], [])
        self.assertFalse(self.assets.exists())
        result = extract_docx(self.source, ocr_assets=self.assets)
        self.assertEqual(len(result["ocr_images"]), 20)
        self.assertEqual([item["number"] for item in result["ocr_images"]], list(range(5, 25)))
        result = extract_docx(self.source, ocr_assets=self.root / "three", ocr_max_images=3)
        self.assertEqual(len(result["ocr_images"]), 3)
        for value in (-1, 21, True, 1.5):
            with self.subTest(value=value), self.assertRaises(DocxInputError):
                extract_docx(self.source, ocr_max_images=value)
        self.assertEqual(self.source.read_bytes(), original)

    def test_cropped_first_picture_retains_real_second_index(self):
        document, shapes = self.make_images(2, same_paragraph=True)
        crop = OxmlElement("a:srcRect")
        crop.set("l", "10000")
        shapes[0]._inline.xpath(".//pic:blipFill")[0].insert(1, crop)
        document.save(self.source)
        result = extract_docx(self.source, ocr_assets=self.assets)
        self.assertEqual([(item["number"], item["index"]) for item in result["ocr_images"]], [(5, 2)])
        self.assertIn("обрезанное", " ".join(result["units"][4]["notes"]))

    def test_transformed_and_unsupported_raster_data_stay_manual(self):
        document, shapes = self.make_images()
        shapes[0]._inline.xpath(".//a:xfrm")[0].set("rot", "600000")
        document.save(self.source)
        self.assertEqual(extract_docx(self.source, ocr_assets=self.assets)["ocr_images"], [])
        self.assertFalse(self.assets.exists())
        self.make_images()
        for blob in (b"not an image", b'<svg xmlns="http://www.w3.org/2000/svg"/>'):
            with self.subTest(data=blob):
                modified = _rewrite(self.source, self.root / "bad-raster.docx", {"word/media/image1.png": blob})
                result = extract_docx(modified, ocr_assets=self.assets)
                self.assertEqual(result["ocr_images"], [])
                self.assertEqual(result["original_bytes"], modified.read_bytes())
                self.assertEqual(result["units"][4]["status"], "review")
        self.assertFalse(self.assets.exists())

    def test_animated_png_not_transcribed_as_if_only_first_frame_existed(self):
        self.make_images()
        animation = self.root / "animation.png"
        with Image.new("RGB", (20, 20), "red") as one, Image.new("RGB", (20, 20), "blue") as two:
            one.save(animation, format="PNG", save_all=True, append_images=[two], duration=100)
        modified = _rewrite(self.source, self.root / "animated.docx", {"word/media/image1.png": animation.read_bytes()})
        result = extract_docx(modified, ocr_assets=self.assets)
        self.assertEqual(result["ocr_images"], [])
        self.assertFalse(self.assets.exists())
        self.assertIn("Анимированное", " ".join(result["units"][4]["notes"]))

    def test_only_main_relationship_and_embedded_references_are_used(self):
        self.make_images()
        with ZipFile(self.source) as archive:
            main = archive.read("word/document.xml")
            rels = archive.read("word/_rels/document.xml.rels")
        blip = ET.fromstring(main).find(".//{http://schemas.openxmlformats.org/drawingml/2006/main}blip")
        rid = blip.attrib["{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed"].encode("ascii")
        unreferenced = _rewrite(self.source, self.root / "unused.docx", {"word/media/unused.png": self.image.read_bytes()})
        self.assertEqual(len(extract_docx(unreferenced, ocr_assets=self.assets)["ocr_images"]), 1)
        for updates in (
            {"word/_rels/document.xml.rels": rels.replace(b"/image\"", b"/hyperlink\"")},
            {"word/document.xml": main.replace(b"r:embed=", b"r:link=")},
            {"word/document.xml": main.replace(b'r:embed="' + rid + b'"', b'r:embed="unknown"')},
        ):
            with self.subTest(parts=list(updates)):
                modified = _rewrite(self.source, self.root / "wrong-rel.docx", updates)
                result = extract_docx(modified, ocr_assets=self.root / "no-candidates")
                self.assertEqual(result["ocr_images"], [])

    def test_hidden_direct_inherited_default_and_nonvisual_pictures_are_not_exposed(self):
        for hidden_kind in ("direct", "inherited", "default", "docPr", "cNvPr"):
            with self.subTest(hidden_kind=hidden_kind):
                document, shapes = self.make_images()
                paragraph = document.paragraphs[-1]
                if hidden_kind == "direct":
                    paragraph.runs[0].font.hidden = True
                elif hidden_kind == "inherited":
                    base = document.styles.add_style("HiddenBase", WD_STYLE_TYPE.CHARACTER)
                    base.font.hidden = True
                    child = document.styles.add_style("HiddenChild", WD_STYLE_TYPE.CHARACTER)
                    child.base_style = base
                    paragraph.runs[0].style = child
                elif hidden_kind == "default":
                    document.styles["Default Paragraph Font"].font.hidden = True
                elif hidden_kind == "docPr":
                    shapes[0]._inline.docPr.set("hidden", "1")
                else:
                    shapes[0]._inline.xpath(".//pic:cNvPr")[0].set("hidden", "true")
                document.save(self.source)
                result = extract_docx(self.source, ocr_assets=self.assets)
                self.assertEqual(result["ocr_images"], [])
                self.assertFalse(self.assets.exists())

    def test_signature_parts_and_strict_word_disable_candidates(self):
        self.make_images()
        with ZipFile(self.source) as archive:
            main = archive.read("word/document.xml")
            content_types = archive.read("[Content_Types].xml")
        signed = _rewrite(self.source, self.root / "signed.docx", {
            "_xmlsignatures/sig1.xml": b'<Signature xmlns="http://www.w3.org/2000/09/xmldsig#"/>',
        })
        result = extract_docx(signed, ocr_assets=self.assets)
        self.assertTrue(result["signed"])
        self.assertEqual(result["ocr_images"], [])
        self.assertIn("Подпись не проверялась", " ".join(result["notes"]))
        self.assertEqual(result["original_bytes"], signed.read_bytes())
        # Signature detection must not rely on a conventional folder or suffix.
        typed_signature = _rewrite(self.source, self.root / "typed-signature.docx", {
            "word/approval.data": b'<Signature xmlns="http://www.w3.org/2000/09/xmldsig#"/>',
            "[Content_Types].xml": content_types.replace(b"</Types>", b'<Override PartName="/word/approval.data" ContentType="application/vnd.openxmlformats-package.digital-signature-xmlsignature+xml"/></Types>'),
        })
        self.assertTrue(extract_docx(typed_signature, ocr_assets=self.assets)["signed"])
        strict = _rewrite(self.source, self.root / "strict.docx", {
            "word/document.xml": main.replace(b"http://schemas.openxmlformats.org/wordprocessingml/2006/main",
                                               b"http://purl.oclc.org/ooxml/wordprocessingml/main"),
        })
        result = extract_docx(strict, ocr_assets=self.assets)
        self.assertEqual(result["ocr_images"], [])
        self.assertIn("OOXML Strict", " ".join(result["notes"]))
        self.assertFalse(self.assets.exists())

    def test_safe_pixel_byte_budgets_skip_without_loss_or_asset_creation(self):
        self.make_images()
        for setting in ("MAX_OCR_SOURCE_PIXELS", "MAX_OCR_TOTAL_SOURCE_PIXELS", "MAX_OCR_TOTAL_OUTPUT_PIXELS",
                        "MAX_OCR_IMAGE_BYTES", "MAX_OCR_INPUT_BYTES", "MAX_OCR_OUTPUT_BYTES"):
            with self.subTest(setting=setting), patch(f"docx_input.{setting}", 1):
                result = extract_docx(self.source, ocr_assets=self.assets)
                self.assertEqual(result["ocr_images"], [])
                self.assertEqual(result["original_bytes"], self.source.read_bytes())
                self.assertFalse(self.assets.exists())

    def test_large_jpeg_is_bounded_and_exif_normalized(self):
        photo = self.root / "synthetic.jpg"
        with Image.new("RGB", (5000, 1000), "#abcdef") as image:
            exif = Image.Exif()
            exif[274] = 6
            image.save(photo, exif=exif)
        self.image = photo
        self.make_images()
        result = extract_docx(self.source, ocr_assets=self.assets)
        self.assertEqual(len(result["ocr_images"]), 1)
        with Image.open(result["ocr_images"][0]["image_path"]) as image:
            self.assertEqual(image.size, (480, 2400))
            self.assertEqual(image.mode, "RGB")
            self.assertFalse(image.getexif())

    def test_existing_asset_not_overwritten(self):
        self.make_images()
        self.assets.mkdir()
        existing = self.assets / "block-00005-image-01.png"
        existing.write_bytes(b"existing artifact")
        with self.assertRaises(FileExistsError):
            extract_docx(self.source, ocr_assets=self.assets)
        self.assertEqual(existing.read_bytes(), b"existing artifact")


if __name__ == "__main__":
    unittest.main()
