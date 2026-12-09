"""Native parsing of office / text / email formats.

Fixtures come from scripts/make_office_fixtures.py, built from the hand-written
``*.expected.json`` ground truth (never from extraction output).
"""

from __future__ import annotations

import importlib.util
import io
import json
import zipfile
from email.message import EmailMessage
from pathlib import Path

import pytest

from praj.engines import native_formats as nf
from praj.engines.native_formats import MIME_BY_EXT, parse_document, sniff
from praj.errors import ParseFailed
from praj.workflow.stages import parse as parse_stage
from praj.workflow.stages._checkpoint import InMemoryCheckpointStore

FIX = Path(__file__).resolve().parents[1] / "fixtures"
NATIVE = (".docx", ".doc", ".xlsx", ".xls", ".csv", ".txt", ".eml", ".msg", ".html", ".pptx")
NAMES = ("e2e_invoice_a", "e2e_invoice_b")


def _parse(path: Path, ext: str | None = None) -> tuple[list[dict], list[str]]:
    return parse_document(path.read_bytes(), mime_type=MIME_BY_EXT[ext or path.suffix], filename=path.name)


def _lines(blocks: list[dict]) -> list[dict]:
    return [b for b in blocks if b["kind"] == "LINE"]


def _money(text: str) -> str:
    return text.replace("$", "").replace(",", "")


def _truth_values(name: str) -> list[str]:
    t = json.loads((FIX / f"{name}.expected.json").read_text(encoding="utf-8-sig"))
    f = dict(t["fields"])
    street, city = f.pop("vendor_address").split(", ", 1)
    values = [*f.values(), street, city]
    return values + [v for item in t["line_items"] for v in item.values()]


def _docx_bytes(**replace: bytes) -> bytes:
    """The invoice A .docx with members replaced or added."""
    src = zipfile.ZipFile(io.BytesIO((FIX / "e2e_invoice_a.docx").read_bytes()))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as out:
        for info in src.infolist():
            out.writestr(info.filename, replace.pop(info.filename, src.read(info.filename)))
        for name, data in replace.items():
            out.writestr(name, data)
    return buf.getvalue()


# ------------------------------------------------------------ all 10 formats


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("ext", NATIVE)
def test_every_ground_truth_value_is_available_as_evidence(name: str, ext: str) -> None:
    blocks, notes = _parse(FIX / f"{name}{ext}")
    texts = [_money(b["text"]) for b in _lines(blocks)]
    missing = [v for v in _truth_values(name) if not any(_money(v) in t for t in texts)]
    assert missing == [], f"{name}{ext}: {missing}"
    assert notes == []


@pytest.mark.parametrize("ext", NATIVE)
def test_blocks_keep_the_shared_block_shape(ext: str) -> None:
    blocks, _ = _parse(FIX / f"e2e_invoice_a{ext}")
    ids = [b["id"] for b in blocks]
    assert len(ids) == len(set(ids))
    by_id = {b["id"]: b for b in blocks}
    for b in blocks:
        assert set(b) >= {"id", "page", "bbox", "text", "kind"} and isinstance(b["page"], int)
        if b["kind"] == "LINE":
            assert b["ref"] and b["text"] == b["text"].strip()
            for child in b.get("children", []):
                assert by_id[child]["parent"] == b["id"]


@pytest.mark.parametrize("ext", NATIVE)
def test_sniffed_format_matches_extension(ext: str) -> None:
    data = (FIX / f"e2e_invoice_a{ext}").read_bytes()
    expected = {".csv": None, ".txt": None, ".html": None, ".eml": None}.get(ext, ext.lstrip("."))
    assert sniff(data) == expected


# ------------------------------------------------------------ provenance / tables


def test_xlsx_cells_carry_sheet_and_cell_refs_and_cached_formula_values() -> None:
    blocks, _ = _parse(FIX / "e2e_invoice_a.xlsx")
    refs = {b["ref"]: b["text"] for b in _lines(blocks)}
    assert refs["Invoice!D15"] == "536.25"  # =D13+D14, Excel's cached value
    assert refs["Invoice!C15"] == "Total Due:"
    assert refs["Invoice!E3"] == "2026-12-01"  # date cell rendered as ISO date
    assert refs["Invoice!D9"] == "150.00"  # =B9*C9 with "$"#,##0.00 format


def test_xls_reads_cached_formula_results() -> None:
    blocks, _ = _parse(FIX / "e2e_invoice_b.xls")
    refs = {b["ref"]: b["text"] for b in _lines(blocks)}
    assert refs["Invoice!D14"] == "1299.00"
    assert refs["Invoice!B9"] == "25"


def test_xlsx_formula_without_cached_value_is_noted_not_invented() -> None:
    from openpyxl import Workbook

    wb = Workbook()
    wb.active["A1"], wb.active["B1"], wb.active["C1"] = 2, 3, "=A1*B1"
    buf = io.BytesIO()
    wb.save(buf)
    blocks, notes = parse_document(buf.getvalue(), mime_type=MIME_BY_EXT[".xlsx"])
    assert [b["text"] for b in _lines(blocks)] == ["2", "3"]
    assert any("C1" in n and "not evaluated" in n for n in notes)


def test_line_item_cells_keep_row_and_column() -> None:
    for ext, row_ref in ((".docx", "table 1 row 2 col 4"), (".html", "table 1 row 2 col 4"),
                         (".pptx", "slide 1 table 1 row 2 col 4"), (".csv", "row 10 col 4")):
        blocks, _ = _parse(FIX / f"e2e_invoice_a{ext}")
        refs = {b["ref"]: b["text"] for b in _lines(blocks)}
        assert _money(refs[row_ref]) == "150.00", ext


def test_pptx_pages_follow_slide_order() -> None:
    blocks, _ = _parse(FIX / "e2e_invoice_a.pptx")
    total = next(b for b in _lines(blocks) if b["text"].startswith("Total Due"))
    assert total["page"] == 2 and total["ref"] == "slide 2"


@pytest.mark.parametrize(("ext", "attachment"), [(".eml", "e2e_invoice_a.pdf"), (".msg", "e2e_invoice_a.docx")])
def test_email_headers_body_and_attachment(ext: str, attachment: str) -> None:
    blocks, notes = _parse(FIX / f"e2e_invoice_a{ext}")
    lines = _lines(blocks)
    assert lines[0]["text"].startswith("From: Acme Widgets LLC Billing")
    assert any(b["ref"] == "header Subject" and "INV-E2E-001" in b["text"] for b in lines)
    assert any(b["ref"] == "body" and "Please find attached" in b["text"] for b in lines)
    att = [b for b in lines if b["ref"].startswith(f"attachment {attachment}")]
    assert any(b["text"].startswith("Total Due") for b in att)
    assert {b["page"] for b in att} == {2}  # attachment gets its own page after the body
    assert notes == []


def test_legacy_doc_matches_docx_text() -> None:
    doc = [b["text"] for b in _lines(_parse(FIX / "e2e_invoice_a.doc")[0])]
    docx = [b["text"] for b in _lines(_parse(FIX / "e2e_invoice_a.docx")[0])]
    assert doc == docx


# ------------------------------------------------------------ bad input


@pytest.mark.parametrize("name", ["encrypted.docx", "encrypted.xls"])
def test_password_protected_office_files_are_rejected(name: str) -> None:
    with pytest.raises(ParseFailed, match="password-protected"):
        _parse(FIX / "security" / name)


@pytest.mark.parametrize(
    ("data", "ext", "match"),
    [
        (b"", ".docx", "empty"),
        (b"PK\x03\x04garbage", ".docx", "corrupt archive"),
        (bytes.fromhex("D0CF11E0A1B11AE1") + b"\0" * 100, ".doc", "corrupt OLE"),
        (b"just words", ".docx", "not a valid docx"),
        (b"\x00\x01\x02binary", ".txt", "not text"),
        (b"no markup here", ".html", "not HTML"),
        (b"plain text, no headers\n", ".eml", "not an RFC 5322 email"),
        (b"\x89PNG\r\n\x1a\n" + b"\0" * 20, ".png", "needs OCR"),
        (b"   \n\n  ", ".txt", "no extractable text"),
    ],
)
def test_empty_corrupt_and_unsupported_inputs_fail_closed(data: bytes, ext: str, match: str) -> None:
    with pytest.raises(ParseFailed, match=match):
        parse_document(data, mime_type=MIME_BY_EXT[ext])


@pytest.mark.parametrize(("real", "declared"), [(".docx", ".xlsx"), (".xls", ".doc"), (".msg", ".doc")])
def test_wrong_extension_is_rejected_not_reinterpreted(real: str, declared: str) -> None:
    data = (FIX / f"e2e_invoice_a{real}").read_bytes()
    with pytest.raises(ParseFailed, match="but the file is declared"):
        parse_document(data, mime_type=MIME_BY_EXT[declared])


def test_pdf_content_with_office_extension_is_rejected() -> None:
    with pytest.raises(ParseFailed, match="content is pdf"):
        parse_document((FIX / "e2e_invoice_a.pdf").read_bytes(), mime_type=MIME_BY_EXT[".docx"])


def test_unknown_extension_is_identified_by_content() -> None:
    blocks, _ = parse_document((FIX / "e2e_invoice_a.docx").read_bytes(), mime_type="application/octet-stream",
                               filename="upload.bin")
    assert any(b["text"] == "INV-E2E-001" for b in blocks)


def test_zip_bomb_is_rejected() -> None:
    with pytest.raises(ParseFailed, match="zip bomb"):
        parse_document(_docx_bytes(**{"word/media/pad.bin": b"\0" * (8 * 1024 * 1024)}),
                       mime_type=MIME_BY_EXT[".docx"])


def test_path_traversal_member_is_rejected() -> None:
    with pytest.raises(ParseFailed, match="unsafe path"):
        parse_document(_docx_bytes(**{"../../evil.txt": b"x"}), mime_type=MIME_BY_EXT[".docx"])


def test_xml_entities_are_rejected() -> None:
    bomb = (b'<?xml version="1.0"?><!DOCTYPE d [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;&a;">]>'
            b'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            b"<w:body><w:p><w:r><w:t>&b;</w:t></w:r></w:p></w:body></w:document>")
    with pytest.raises(ParseFailed, match="DTD or entities"):
        parse_document(_docx_bytes(**{"word/document.xml": bomb}), mime_type=MIME_BY_EXT[".docx"])


def test_macros_are_noted_and_never_executed() -> None:
    blocks, notes = parse_document(_docx_bytes(**{"word/vbaProject.bin": b"Attribute VB_Name"}),
                                   mime_type=MIME_BY_EXT[".docx"])
    assert any(b["text"] == "INV-E2E-001" for b in blocks)
    assert any("macros present; not executed" in n for n in notes)


def test_html_ignores_script_style_and_never_fetches() -> None:
    html = (b"<html><head><style>p{color:red}</style><script>steal()</script></head><body>"
            b'<p>Invoice #: X-1</p><img src="http://169.254.169.254/latest/meta-data/">'
            b"<iframe src='http://example.invalid'>frame text</iframe></body></html>")
    blocks, _ = parse_document(html, mime_type="text/html")
    assert [b["text"] for b in _lines(blocks)] == ["Invoice #: X-1"]


# ------------------------------------------------------------ text encodings / csv


def test_text_encodings() -> None:
    assert _lines(parse_document("Total: €5".encode("utf-16"), mime_type="text/plain")[0])[0]["text"] == "Total: €5"
    blocks, notes = parse_document("Café 5".encode("cp1252"), mime_type="text/plain")
    assert _lines(blocks)[0]["text"] == "Café 5" and "Windows-1252" in notes[0]


def test_csv_semicolon_delimiter_is_detected() -> None:
    blocks, _ = parse_document(b"Item;Amount\nWidget;12,50\n", mime_type="text/csv")
    assert {b["ref"]: b["text"] for b in _lines(blocks)}["row 2 col 2"] == "12,50"


# ------------------------------------------------------------ email attachments


def _eml(*attachments: tuple[bytes, str, str, str]) -> bytes:
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = "a@example.com", "b@example.com", "Invoice"
    m.set_content("see attached")
    for data, maintype, subtype, filename in attachments:
        m.add_attachment(data, maintype=maintype, subtype=subtype, filename=filename)
    return m.as_bytes()


def test_unparseable_attachments_are_noted_not_silently_dropped() -> None:
    png = (FIX / "e2e_invoice_a.png").read_bytes()
    scanned = (FIX / "e2e_invoice_a_scanned.pdf").read_bytes()
    data = _eml((png, "image", "png", "scan.png"), (scanned, "application", "pdf", "scan.pdf"),
                (b"MZ\x90\x00", "application", "octet-stream", "tool.exe"))
    blocks, notes = parse_document(data, mime_type="message/rfc822")
    assert any(b["text"] == "see attached" for b in blocks)
    joined = " | ".join(notes)
    assert "scan.png: not parsed (png image needs OCR" in joined
    assert "scan.pdf: not parsed (PDF has no text layer" in joined
    assert "tool.exe: not parsed" in joined


def test_attachment_filename_cannot_traverse_paths() -> None:
    docx = (FIX / "e2e_invoice_a.docx").read_bytes()
    data = _eml((docx, "application", "octet-stream", "..\\..\\secret\\inv.docx"))
    blocks, _ = parse_document(data, mime_type="message/rfc822")
    refs = {b["ref"] for b in _lines(blocks)}
    assert any(r.startswith("attachment inv.docx") for r in refs)
    assert not any(".." in r for r in refs)


def _forward(inner: EmailMessage | bytes, level: int) -> EmailMessage:
    m = EmailMessage()
    m["From"], m["Subject"] = "a@example.com", f"fwd {level}"
    m.set_content(f"fwd body {level}")
    if isinstance(inner, bytes):  # base64-encoded message/rfc822, as some clients send
        m.add_attachment(inner, maintype="message", subtype="rfc822")
    else:
        m.add_attachment(inner)
    return m


def test_forwarded_email_is_parsed_and_recursion_is_bounded() -> None:
    msg: EmailMessage = EmailMessage()
    msg["From"], msg["Subject"] = "a@example.com", "original"
    msg.set_content("Invoice #: INV-9")
    for level in range(4):  # 4 levels of message/rfc822 nesting
        msg = _forward(msg, level)
    blocks, notes = parse_document(msg.as_bytes(), mime_type="message/rfc822")
    texts = [b["text"] for b in _lines(blocks)]
    assert "fwd body 3" in texts and "fwd body 2" in texts and "fwd body 1" in texts
    assert "Invoice #: INV-9" not in texts  # beyond MAX_DEPTH
    assert any(f"nested deeper than {nf.MAX_DEPTH} levels" in n for n in notes)


def test_base64_encoded_forwarded_email_is_decoded() -> None:
    inner = _eml()
    blocks, notes = parse_document(_forward(inner, 0).as_bytes(), mime_type="message/rfc822")
    assert "see attached" in [b["text"] for b in _lines(blocks)] and notes == []


def test_attachment_count_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(nf, "MAX_ATTACHMENTS", 2)
    data = _eml(*[(b"line", "text", "plain", f"n{i}.txt") for i in range(3)])
    _, notes = parse_document(data, mime_type="message/rfc822")
    assert any("n2.txt: more than 2 attachments" in n for n in notes)


def test_msg_image_attachment_is_noted() -> None:
    spec = importlib.util.spec_from_file_location("mof", FIX.parents[1] / "scripts" / "make_office_fixtures.py")
    mof = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mof)
    tree = {"__properties_version1.0": b"\0" * 32,
            "__substg1.0_0037001F": "Scan".encode("utf-16-le"),
            "__attach_version1.0_#00000000": {
                "__properties_version1.0": b"\0" * 8,
                "__substg1.0_37010102": (FIX / "e2e_invoice_a.png").read_bytes(),
                "__substg1.0_3707001F": "scan.png".encode("utf-16-le")}}
    blocks, notes = parse_document(mof.write_cfb(tree), mime_type=MIME_BY_EXT[".msg"])
    assert [b["text"] for b in _lines(blocks)] == ["Subject: Scan"]
    assert any("scan.png: not parsed" in n for n in notes)


# ------------------------------------------------------------ parse stage (sync branch)


def _payload(ext: str) -> dict:
    return {"tenant_id": "t-alpha", "document_id": "d1", "kind": "invoice", "async_parse": False,
            "source_uri": f"s3://ingest/uploads/t-alpha/x{ext}", "mime_type": MIME_BY_EXT[ext]}


@pytest.fixture(autouse=False)
def tenant() -> object:
    from praj.data.tenancy import reset_current_tenant, set_current_tenant

    token = set_current_tenant("t-alpha")  # the dispatcher does this in production
    yield
    reset_current_tenant(token)


@pytest.mark.usefixtures("tenant")
def test_sync_parse_stage_parses_native_formats_into_the_checkpoint() -> None:
    store = InMemoryCheckpointStore()
    seen: list[str] = []

    def reader(uri: str) -> bytes:
        seen.append(uri)
        return (FIX / "e2e_invoice_a.xlsx").read_bytes()

    out = parse_stage._handler(_payload(".xlsx"), {"checkpoint_store": store, "source_reader": reader})
    assert seen == ["s3://ingest/uploads/t-alpha/x.xlsx"]
    (ckpt,) = store._data.values()
    assert all(t == {"prajai:tenant": "t-alpha"} for t in store.tags.values())
    assert ckpt["parser"] == "native" and ckpt["parse_notes"] == []
    assert any(b.get("ref") == "Invoice!D15" and b["text"] == "536.25" for b in ckpt["blocks"])
    assert out["stage_result"]["status"] == "ok"


def test_sync_parse_stage_raises_parse_failed_for_review() -> None:
    with pytest.raises(ParseFailed):
        parse_stage._handler(_payload(".docx"), {"checkpoint_store": InMemoryCheckpointStore(),
                                                  "source_reader": lambda _: b"not a docx"})


@pytest.mark.usefixtures("tenant")
def test_sync_parse_stage_still_accepts_precomputed_blocks() -> None:
    store = InMemoryCheckpointStore()
    blk = [{"id": "b1", "page": 1, "bbox": [0, 0, 0, 0], "text": "INVOICE", "kind": "LINE"}]
    parse_stage._handler(_payload(".pdf"), {"checkpoint_store": store, "blocks": blk, "parser_name": "pypdf",
                                            "source_reader": lambda _: pytest.fail("must not read")})
    (ckpt,) = store._data.values()
    assert ckpt["blocks"] == blk and ckpt["parser"] == "pypdf"


class _S3:
    def __init__(self, size: int) -> None:
        self.size, self.calls = size, []

    def get_object(self, **kw: str) -> dict:
        self.calls.append(kw)
        return {"ContentLength": self.size, "Body": io.BytesIO(b"x" * min(self.size, 10))}


def test_read_source_uses_the_given_tenant_client_and_caps_size() -> None:
    s3 = _S3(10)
    assert parse_stage.read_source(s3, "s3://ingest/uploads/t-alpha/a.csv") == b"x" * 10
    assert s3.calls == [{"Bucket": "ingest", "Key": "uploads/t-alpha/a.csv"}]
    with pytest.raises(ParseFailed, match="larger than"):
        parse_stage.read_source(_S3(nf.MAX_SOURCE_BYTES + 1), "s3://ingest/uploads/t-alpha/a.csv")


# ------------------------------------------------------------ existing PDF path


def test_digital_pdf_still_parses_natively_and_scanned_pdf_needs_ocr() -> None:
    blocks, _ = parse_document((FIX / "e2e_invoice_a.pdf").read_bytes(), mime_type="application/pdf")
    assert any("536.25" in _money(b["text"]) for b in _lines(blocks))
    with pytest.raises(ParseFailed, match="no text layer"):
        parse_document((FIX / "e2e_invoice_a_scanned.pdf").read_bytes(), mime_type="application/pdf")
