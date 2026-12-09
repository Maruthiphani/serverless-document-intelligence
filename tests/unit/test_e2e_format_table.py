"""The E2E script's format table must match IngestLambda routing.

Regression: images were routed to Textract in 74d7dfd, but scripts/test-e2e.ps1
still marked .png/.jpg/.tiff UNSUPPORTED and never uploaded them.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _ingest_exts(table: str) -> set[str]:
    cfn = (ROOT / "infra/cloudformation/main.yaml").read_text(encoding="utf-8")
    block = re.search(table + r" = \{(.*?)\}", cfn, re.DOTALL)
    assert block, f"{table} not found in IngestLambda"
    return set(re.findall(r'"(\.[a-z]+)":', block.group(1)))


def _ingest_async_exts() -> set[str]:
    return _ingest_exts("_ASYNC_MIME") | _ingest_exts("_SYNC_MIME")


def _script_text() -> str:
    return (ROOT / "scripts/test-e2e.ps1").read_text(encoding="utf-8-sig")


def _script_table() -> dict[str, bool]:
    rows = re.findall(
        r'^\s*"(\.[a-z]+)"\s*=\s*@\{\s*Supported\s*=\s*\$(true|false)', _script_text(), re.MULTILINE
    )
    assert rows, "FormatSupport table not found in test-e2e.ps1"
    return {ext: flag == "true" for ext, flag in rows}


def _script_upload_mimes() -> set[str]:
    line = next(ln for ln in _script_text().splitlines() if ln.strip().startswith("$mime = @{"))
    return set(re.findall(r'"(\.[a-z]+)"\s*=', line))


def test_script_supports_exactly_the_formats_ingest_routes() -> None:
    supported = {ext for ext, ok in _script_table().items() if ok}
    assert supported == _ingest_async_exts()


def test_images_are_supported_by_the_script() -> None:
    table = _script_table()
    for ext in (".png", ".jpg", ".jpeg", ".tif", ".tiff"):
        assert table[ext] is True, ext


def test_deployh47_native_formats_are_routed_and_supported() -> None:
    native = {".docx", ".doc", ".xlsx", ".xls", ".csv", ".txt", ".eml", ".msg", ".html", ".pptx"}
    assert native <= _ingest_exts("_SYNC_MIME")
    assert not native & _ingest_exts("_ASYNC_MIME")  # never sent to Textract
    table = _script_table()
    assert all(table[ext] for ext in native)


def test_ingest_and_parser_agree_on_mime_types() -> None:
    from praj.engines.native_formats import MIME_BY_EXT

    cfn = (ROOT / "infra/cloudformation/main.yaml").read_text(encoding="utf-8")
    for table in ("_ASYNC_MIME", "_SYNC_MIME"):
        block = re.search(table + r" = \{(.*?)\}", cfn, re.DOTALL).group(1)
        for ext, mime in re.findall(r'"(\.[a-z]+)": "([^"]+)"', block):
            assert MIME_BY_EXT[ext] == mime, ext


def test_every_supported_format_has_an_upload_mime() -> None:
    supported = {ext for ext, ok in _script_table().items() if ok}
    assert supported <= _script_upload_mimes()
