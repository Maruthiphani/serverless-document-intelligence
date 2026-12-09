"""Render digital E2E PDF fixtures into scanned-PDF / PNG / JPG / TIFF variants.

Usage:
    .venv\\Scripts\\python.exe -m pip install -r requirements-fixtures.txt
    .venv\\Scripts\\python.exe scripts/make_format_fixtures.py tests/fixtures/e2e_invoice_a.pdf [...]

For <name>.pdf writes, next to it:
    <name>_scanned.pdf   image-only PDF (slight skew, blur, noise, JPEG artefacts; no text layer)
    <name>.png / <name>.jpg / <name>.tiff
    <name>_scanned.expected.json   copy of <name>.expected.json (images share the
                                   original sidecar via test-e2e.ps1's ChangeExtension lookup)
"""
from __future__ import annotations

import io
import random
import shutil
import sys
from pathlib import Path

import pypdfium2 as pdfium
from PIL import Image, ImageFilter
from pypdf import PdfReader

DPI = 200


def render_first_page(pdf: Path) -> Image.Image:
    doc = pdfium.PdfDocument(str(pdf))
    try:
        return doc[0].render(scale=DPI / 72).to_pil().convert("RGB")
    finally:
        doc.close()


def scanned_look(img: Image.Image, seed: int) -> Image.Image:
    rnd = random.Random(seed)  # deterministic so fixture hashes are stable
    g = img.convert("L").rotate(0.7, resample=Image.BICUBIC, expand=False, fillcolor=255)
    g = g.filter(ImageFilter.GaussianBlur(0.6))
    px = g.load()
    w, h = g.size
    for _ in range(w * h // 400):  # sparse speckle noise
        x, y = rnd.randrange(w), rnd.randrange(h)
        px[x, y] = rnd.choice((0, 90, 200))
    buf = io.BytesIO()
    g.save(buf, "JPEG", quality=70)  # scanner-style compression artefacts
    return Image.open(io.BytesIO(buf.getvalue())).convert("L")


def make_variants(pdf: Path) -> list[Path]:
    img = render_first_page(pdf)
    stem = pdf.with_suffix("")
    out = {
        "scanned": stem.with_name(stem.name + "_scanned.pdf"),
        "png": stem.with_suffix(".png"),
        "jpg": stem.with_suffix(".jpg"),
        "tiff": stem.with_suffix(".tiff"),
    }
    scanned_look(img, seed=len(pdf.name)).save(out["scanned"], "PDF", resolution=DPI)
    img.save(out["png"], "PNG", dpi=(DPI, DPI))
    img.save(out["jpg"], "JPEG", quality=90, dpi=(DPI, DPI))
    img.convert("L").save(out["tiff"], "TIFF", dpi=(DPI, DPI))  # uncompressed: widest Textract compat

    # self-check: the "scanned" PDF must force OCR (no extractable text layer)
    text = "".join(p.extract_text() or "" for p in PdfReader(out["scanned"]).pages).strip()
    assert not text, f"{out['scanned']} unexpectedly has a text layer: {text[:60]!r}"

    sidecar = pdf.with_suffix(".expected.json")
    if sidecar.exists():
        shutil.copyfile(sidecar, out["scanned"].with_suffix(".expected.json"))
    return list(out.values())


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    for arg in argv:
        for p in make_variants(Path(arg)):
            print(f"{p}  {p.stat().st_size} bytes")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
