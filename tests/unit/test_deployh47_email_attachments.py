"""Follow-up 3: .eml / .msg invoices delivered as attachments.

Staging (52aafc6): e2e_invoice_a.eml (doc 59932d9c...) and .msg (doc
16645761...) went to human review. Both cited the right attachment lines,
but (1) vendor_name failed header-entity evidence with ``not_first_page``:
the attachment's letterhead is on its own first page, which is page 2 of
the email (page 1 is the envelope); this kept the document failing so the
ladder discarded schema_remap's date/money narrowing. (2) .eml only: the
attached PDF is read as plain text, its item rows had no cells, and the
model cited whole rows for quantity / unit_price / amount.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from praj.engines.extraction import ExtractionResult, Pointer, StubExtractor
from praj.engines.native_formats import MIME_BY_EXT, parse_document
from praj.engines.recovery import RecoveryContext, run_ladder
from praj.engines.schema_mapping import finalize, result_from_checkpoint
from praj.engines.verifier import is_blocking, verify
from praj.observability import CostLedger
from praj.schemas import get_registry

FIX = Path(__file__).resolve().parents[1] / "fixtures"
SCHEMA = get_registry().resolve("t-alpha", "invoice")


def _parse(name: str) -> list[dict]:
    p = FIX / name
    return parse_document(p.read_bytes(), mime_type=MIME_BY_EXT[p.suffix], filename=p.name)[0]


class _NoModel:
    def extract(self, *a: object, **k: object) -> ExtractionResult:
        raise AssertionError("the model must not be called for a deterministic fix")


def _ladder(blocks, result):
    ctx = RecoveryContext(tenant_id="t-alpha", document_id="d", schema=SCHEMA, blocks=blocks,
                          extractor=_NoModel(), ledger=CostLedger("d", "t-alpha", attempt_no=1),
                          spend_cap_cents=1000)
    return run_ladder(ctx, result, verify(result, blocks, SCHEMA))


def _staging(ext: str):
    chk = json.loads((FIX / "staging" / f"deployh47_{ext[1:]}" / "extract.json").read_text(encoding="utf-8"))
    return _parse(f"e2e_invoice_a{ext}"), result_from_checkpoint(chk)


# ---------- staging replays -------------------------------------------------


@pytest.mark.parametrize("ext", [".eml", ".msg"])
def test_staging_email_extraction_recovers_to_ground_truth(ext: str) -> None:
    blocks, res = _staging(ext)
    checks = verify(res, blocks, SCHEMA)
    vendor = {c.check: (c.passed, c.reason) for c in checks if c.field_name == "vendor_name"}
    assert vendor["header_entity"] == (True, "unique_header_entity")  # was not_first_page
    out = _ladder(blocks, res)  # _NoModel: only the free schema_remap may fix it
    assert out.passed and out.strategy == "schema_remap"
    assert not [c for c in out.checks if is_blocking(c, SCHEMA)]
    expected = json.loads((FIX / "e2e_invoice_a.expected.json").read_text(encoding="utf-8-sig"))
    for f in ("invoice_number", "invoice_date", "due_date", "subtotal", "tax_amount", "total_amount"):
        assert out.result.normalized[f] == expected["fields"][f], f
    for i, row in enumerate(expected["line_items"]):
        for col, want in row.items():
            assert out.result.normalized[f"line_items[{i}].{col}"] == want
    arith = {c.field_name: c.passed for c in verify(out.result, blocks, SCHEMA)
             if c.check == "arithmetic_consistency"}
    assert arith == {"subtotal": True, "total_amount": True}


# ---------- header entity per document part -------------------------------


def test_attachment_blocks_carry_their_part_and_envelope_blocks_do_not() -> None:
    blocks = _parse("e2e_invoice_a.eml")
    assert not any("part" in b for b in blocks if b["page"] == 1)
    assert {b.get("part") for b in blocks if b["page"] == 2 and b["kind"] in ("LINE", "CELL")} == {
        "attachment e2e_invoice_a.pdf"
    }


def _lines(*rows: tuple[int, str, str | None]) -> list[dict]:
    out = []
    for n, (page, text, part) in enumerate(rows, start=1):
        b = {"id": f"L{n}", "page": page, "bbox": [0, 0, 0, 0], "text": text, "kind": "LINE"}
        if part:
            b["part"] = part
        out.append(b)
    return out


def _vendor_check(blocks, line_id: str) -> tuple[bool, str]:
    res = finalize(StubExtractor(pointers={"vendor_name": Pointer((line_id,), None)})
                   .extract(blocks, kind="invoice"), SCHEMA, blocks)
    hit = [c for c in verify(res, blocks, SCHEMA)
           if c.field_name == "vendor_name" and c.check in ("header_entity", "label_proximity")]
    return hit[0].passed, hit[0].reason


ATT = "attachment inv.pdf"


def test_letterhead_on_an_attachments_first_page_is_a_header_entity() -> None:
    blocks = _lines((1, "Subject: invoice attached", None), (1, "Regards", None),
                    (2, "Initech Ltd", ATT), (2, "Invoice #: 7", ATT), (2, "Total: $5.00", ATT))
    assert _vendor_check(blocks, "L3") == (True, "unique_header_entity")


def test_attachment_page_two_is_still_not_a_first_page() -> None:
    blocks = _lines((1, "Subject: x", None), (2, "Invoice #: 7", ATT), (2, "Total: $5.00", ATT),
                    (3, "Initech Ltd", ATT), (3, "Total: $5.00", ATT))
    ok, why = _vendor_check(blocks, "L4")
    assert not ok and "not_first_page" in why


def test_without_part_tags_page_two_is_still_rejected() -> None:
    """Textract / PDF / legacy blocks have no ``part``: unchanged behaviour."""
    blocks = _lines((1, "Cover letter", None), (2, "Initech Ltd", None), (2, "Total: $5.00", None))
    ok, why = _vendor_check(blocks, "L2")
    assert not ok and "not_first_page" in why


def test_ambiguous_attachment_header_still_goes_to_review() -> None:
    blocks = _lines((1, "Subject: x", None), (2, "Initech Ltd", ATT), (2, "Globex Ltd", ATT),
                    (2, "Total: $5.00", ATT))
    ok, why = _vendor_check(blocks, "L2")
    assert not ok and "ambiguous" in why


# ---------- PDF (attachment) table cells ----------------------------------


@pytest.mark.parametrize("inv", ["a", "b"])
def test_pdf_item_rows_get_header_named_cells_and_lines_are_unchanged(inv: str) -> None:
    from praj.engines.parsing import PdfPlumberProvider

    data = (FIX / f"e2e_invoice_{inv}.pdf").read_bytes()
    blocks = parse_document(data, mime_type="application/pdf", filename="x.pdf")[0]
    plain = [b["text"] for b in PdfPlumberProvider().parse(data, mime_type="application/pdf") if b["kind"] == "LINE"]
    assert [b["text"] for b in blocks if b["kind"] == "LINE"] == plain  # same lines, same order
    expected = json.loads((FIX / f"e2e_invoice_{inv}.expected.json").read_text(encoding="utf-8-sig"))
    cells = [b for b in blocks if b["kind"] == "CELL" and b.get("column")]
    for row in expected["line_items"]:
        desc = next(c for c in cells if c["text"] == row["description"])
        siblings = {c["column"]: c["text"] for c in cells if c["parent"] == desc["parent"]}
        assert siblings["Qty"] == row["quantity"]
        assert siblings["Amount"].lstrip("$") == row["amount"]
    # Left/right header text merged by the layout (letterhead + "Invoice #") never gets cells.
    letterhead = next(b for b in blocks if b["kind"] == "LINE" and b["text"] == expected["fields"]["vendor_name"])
    assert "cells" not in letterhead


def test_pdf_layout_failure_keeps_lines_and_notes_it(monkeypatch: pytest.MonkeyPatch) -> None:
    import pypdf

    real = pypdf.PageObject.extract_text

    def flaky(self, *a, **k):
        if k.get("extraction_mode") == "layout":
            raise RuntimeError("layout boom")
        return real(self, *a, **k)

    monkeypatch.setattr(pypdf.PageObject, "extract_text", flaky)
    blocks, notes = parse_document((FIX / "e2e_invoice_a.pdf").read_bytes(),
                                   mime_type="application/pdf", filename="x.pdf")
    assert not any(b["kind"] == "CELL" for b in blocks)
    assert any("table layout not read" in n for n in notes)
    assert any(b["text"].startswith("Widget Model A") for b in blocks)


def test_two_column_gap_text_is_not_a_table() -> None:
    """Space-gap tables need >= 3 columns: label / value pairs stay plain lines."""
    from praj.engines.native_formats import _GAP, _table_at

    pairs = ["Subtotal:      $5.00", "Tax:           $1.00", "Total:         $6.00"]
    assert _table_at(pairs, 0, delims=(_GAP,), min_cells=3) is None
    rows = ["Item      Qty    Amount", "Widget    2      $6.00", "Gadget    1      $4.50"]
    found = _table_at(rows, 0, delims=(_GAP,), min_cells=3)
    assert found is not None and [c for _, c in found[0]][1] == ["Widget", "2", "$6.00"]


def test_plain_text_files_do_not_use_space_gap_tables() -> None:
    """Space alignment is only trusted from PDF layout text, not from .txt."""
    text = "Item      Qty    Amount\nWidget    2      $6.00\nGadget    1      $4.50\n"
    blocks = parse_document(text.encode(), mime_type="text/plain", filename="x.txt")[0]
    assert not any(b["kind"] == "CELL" for b in blocks)
