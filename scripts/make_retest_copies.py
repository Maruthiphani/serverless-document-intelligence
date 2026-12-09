"""Byte-distinct, content-identical copies of E2E fixtures for a fresh staging retest.

Arrival dedupes on (tenant, file hash, schema version), the hash being the
upload's bytes. Re-uploading a fixture that already reached ``done``
therefore returns the stored document and its old extraction. The staging
stack is single-tenant (IAM pinned to its ``TenantId``), so a fresh tenant is
not an option, and a schema version bump is a data-versioning decision.
This script writes copies whose bytes differ but whose parsed text does not:

  .pdf                 a PDF comment line after the final %%EOF
  .xlsx .docx .pptx    a ZIP archive comment (outside every part)
  .txt .csv            ``round`` extra trailing line breaks

Each copy's expected sidecar is copied alongside it. A copy is kept only
when its SHA-256 differs from the original and the local parse gives the
same block texts. Nothing is deleted locally or on the server.

    python scripts/make_retest_copies.py tests/fixtures/phase4 --round 1
    .\\scripts\\test-e2e.ps1 -InputPath tests\\fixtures\\out\\retest-1 -Tenant t-alpha

Use a new ``--round`` for every later retest of the same files.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import shutil
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from praj.engines.native_formats import MIME_BY_EXT, parse_document

_ZIP = {".xlsx", ".docx", ".pptx"}
_TEXT = {".txt", ".csv"}


def variant(data: bytes, ext: str, round_no: int) -> bytes:
    tag = f"praj-retest {round_no}"
    if ext == ".pdf":
        return data.rstrip(b"\r\n") + f"\n%{tag}\n".encode()
    if ext in _ZIP:
        out = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(data)) as src, zipfile.ZipFile(out, "w") as dst:
            for info in src.infolist():
                dst.writestr(info, src.read(info.filename))
            dst.comment = tag.encode()
        return out.getvalue()
    if ext in _TEXT:
        eol = b"\r\n" if b"\r\n" in data else b"\n"
        return data + eol * round_no
    raise ValueError(f"no content-preserving variant for {ext}")


def _texts(data: bytes, path: Path) -> list[tuple]:
    blocks, _ = parse_document(data, mime_type=MIME_BY_EXT[path.suffix.lower()], filename=path.name)
    return [(b.get("kind"), b.get("page"), b.get("text")) for b in blocks]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("inputs", nargs="+", type=Path, help="fixture files or folders")
    ap.add_argument("--round", type=int, default=1, help="retest number (>= 1)")
    ap.add_argument("--out", type=Path, help="default tests/fixtures/out/retest-<round>")
    args = ap.parse_args(argv)
    if args.round < 1:
        ap.error("--round must be >= 1")
    out = args.out or Path("tests/fixtures/out") / f"retest-{args.round}"
    files = [f for p in args.inputs for f in (sorted(p.iterdir()) if p.is_dir() else [p])
             if f.is_file() and not f.name.endswith(".json")]
    out.mkdir(parents=True, exist_ok=True)
    failed = 0
    for f in files:
        ext = f.suffix.lower()
        data = f.read_bytes()
        try:
            new = variant(data, ext, args.round)
        except ValueError as exc:
            print(f"SKIP  {f.name}: {exc}")
            continue
        same_hash = hashlib.sha256(new).digest() == hashlib.sha256(data).digest()
        if same_hash or _texts(new, f) != _texts(data, f):
            print(f"FAIL  {f.name}: {'hash unchanged' if same_hash else 'parsed text changed'}")
            failed += 1
            continue
        (out / f.name).write_bytes(new)
        sidecar = f.with_name(f.stem + ".expected.json")
        if sidecar.exists():
            shutil.copyfile(sidecar, out / sidecar.name)
        print(f"OK    {f.name}  sha256 {hashlib.sha256(new).hexdigest()[:12]}"
              f" (was {hashlib.sha256(data).hexdigest()[:12]})")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
