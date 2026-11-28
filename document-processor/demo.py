"""Generate a small, entirely synthetic and non-normative local demo batch.

Usage: python demo.py <fresh-output-dir>
No medical information, actual organization, legal act or external service is used.
"""
from __future__ import annotations

import argparse
import io
import json
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader, simpleSplit
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas


def _pdf_font() -> str:
    windows_font = Path("C:/Windows/Fonts/arial.ttf")
    if windows_font.is_file():
        if "SyntheticArial" not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont("SyntheticArial", str(windows_font)))
        return "SyntheticArial"
    return "Helvetica"


def _image_font(size: int) -> ImageFont.ImageFont:
    windows_font = Path("C:/Windows/Fonts/arial.ttf")
    if windows_font.is_file():
        return ImageFont.truetype(str(windows_font), size)
    return ImageFont.load_default(size=size)


def _native_pdf(path: Path, threshold: int) -> None:
    font = _pdf_font()
    canvas = Canvas(str(path), pagesize=A4, invariant=1)
    canvas.setTitle("Synthetic non-normative delivery routing example")
    width, height = A4
    left, y = 48, height - 56
    entries = [
        (16, "SYNTHETIC NON-NORMATIVE DEMO"),
        (11, "Equipment delivery routing example. This is not a medical or legal instruction."),
        (13, "Rule DEMO-01"),
        (12, "Starting point: Synthetic Territory North."),
        (12, f"Shipments of up to {threshold} boxes go to Synthetic Depot A."),
        (12, "Larger shipments go to Synthetic Depot B."),
        (12, "Synthetic Depot A: Example City, 10 Sample Street."),
        (12, "Synthetic Depot B: Example City, 20 Sample Street."),
        (11, "All names, addresses, routing rules and quantities in this document are invented solely for software testing."),
    ]
    for size, paragraph in entries:
        canvas.setFont(font, size)
        for line in simpleSplit(paragraph, font, size, width - 2 * left):
            canvas.drawString(left, y, line)
            y -= size * 1.45
        y -= 12
    canvas.showPage()
    canvas.save()


def _centered(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int], text: str, font: ImageFont.ImageFont) -> None:
    left, top, right, bottom = box
    bounds = draw.multiline_textbbox((0, 0), text, font=font, spacing=8, align="center")
    x = left + (right - left - (bounds[2] - bounds[0])) / 2
    y = top + (bottom - top - (bounds[3] - bounds[1])) / 2 - bounds[1]
    draw.multiline_text((x, y), text, fill="black", font=font, spacing=8, align="center")


def _arrow(draw: ImageDraw.ImageDraw, start: tuple[int, int], end: tuple[int, int]) -> None:
    draw.line((start, end), fill="black", width=5)
    x, y = end
    if start[1] < y:
        draw.polygon(((x, y), (x - 10, y - 18), (x + 10, y - 18)), fill="black")
    elif start[0] < x:
        draw.polygon(((x, y), (x - 18, y - 10), (x - 18, y + 10)), fill="black")
    else:
        draw.polygon(((x, y), (x + 18, y - 10), (x + 18, y + 10)), fill="black")


def _scan_pdf(path: Path) -> None:
    image = Image.new("RGB", (1500, 1800), "white")
    try:
        draw = ImageDraw.Draw(image)
        heading, body = _image_font(43), _image_font(34)
        draw.text((80, 65), "SYNTHETIC NON-NORMATIVE SCAN", fill="black", font=heading)
        draw.text((80, 135), "Invented equipment deliveries - no medical or legal data", fill="black", font=body)
        draw.text((80, 230), "Rasterized table", fill="black", font=heading)
        xs, ys = [80, 565, 950, 1420], [315, 415, 515, 615, 715]
        for x in xs:
            draw.line((x, ys[0], x, ys[-1]), fill="black", width=4)
        for y in ys:
            draw.line((xs[0], y, xs[-1], y), fill="black", width=4)
        rows = [
            ("Demo territory", "Boxes", "Destination"),
            ("North", "Up to 10", "Depot A"),
            ("North", "Over 10", "Depot B"),
            ("South", "Any", "Depot C"),
        ]
        for row_index, row in enumerate(rows):
            for col_index, value in enumerate(row):
                _centered(draw, (xs[col_index], ys[row_index], xs[col_index + 1], ys[row_index + 1]), value, body)
        draw.text((80, 805), "Rasterized routing scheme", fill="black", font=heading)
        boxes = [
            ((510, 915, 990, 1030), "Start in North"),
            ((510, 1100, 990, 1220), "Count boxes"),
            ((120, 1350, 650, 1480), "Up to 10 boxes\nDepot A"),
            ((850, 1350, 1380, 1480), "Over 10 boxes\nDepot B"),
        ]
        for box, label in boxes:
            draw.rectangle(box, outline="black", width=4)
            _centered(draw, box, label, body)
        _arrow(draw, (750, 1030), (750, 1100))
        draw.line(((750, 1220), (750, 1280), (385, 1280)), fill="black", width=5)
        draw.line(((750, 1280), (1115, 1280)), fill="black", width=5)
        _arrow(draw, (385, 1280), (385, 1350))
        _arrow(draw, (1115, 1280), (1115, 1350))
        draw.text((80, 1620), "Testing fixture only. Not an actual order or organization.", fill="black", font=body)
        memory = io.BytesIO()
        image.save(memory, format="PNG")
        memory.seek(0)
        canvas = Canvas(str(path), pagesize=A4, invariant=1)
        canvas.setTitle("Synthetic non-normative raster table and scheme")
        width, height = A4
        canvas.drawImage(ImageReader(memory), 28, 28, width=width - 56, height=height - 56, preserveAspectRatio=True, anchor="c")
        canvas.showPage()
        canvas.save()
        memory.close()
    finally:
        image.close()


def generate_demo(output_dir: Path) -> Path:
    """Create exactly three PDFs plus their batch manifest in a fresh directory."""
    output_dir = Path(output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=False)
    _native_pdf(output_dir / "before.pdf", 10)
    _native_pdf(output_dir / "after.pdf", 12)
    _scan_pdf(output_dir / "scan.pdf")
    manifest = {
        "documents": [
            {"file": "before.pdf", "label": "Synthetic non-normative delivery rule before", "kind": "revision"},
            {"file": "after.pdf", "label": "Synthetic non-normative delivery rule after", "kind": "revision"},
            {"file": "scan.pdf", "label": "Synthetic non-normative raster table and scheme", "kind": "revision"},
        ],
        "comparisons": [{"before": "D01", "after": "D02", "mode": "revision"}],
    }
    manifest_path = output_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest_path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output_dir", type=Path, help="Fresh, nonexistent demo directory")
    args = parser.parse_args()
    try:
        manifest = generate_demo(args.output_dir)
    except FileExistsError:
        parser.error("Output directory already exists; choose a fresh directory to avoid overwriting files")
    print(f"Created synthetic non-normative fixtures: {manifest}")


if __name__ == "__main__":
    main()
