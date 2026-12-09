"""Delimited-text tables, cell-level line-item
evidence, blocking line-item validation, honest arithmetic.

Staging (52aafc6): e2e_invoice_a.txt passed the pipeline with 12/21 wrong
fields -- Bedrock cited the whole pipe-separated row for description,
quantity, unit_price and amount; the numeric values normalized to null,
the line-item checks were advisory, and the subtotal = sum(line amounts)
rule was skipped silently.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from praj.engines.extraction import ExtractionResult, Pointer, StubExtractor
from praj.engines.native_formats import parse_document
from praj.engines.recovery import RecoveryContext, run_ladder
from praj.engines.schema_mapping import finalize, render_prompt, result_from_checkpoint
from praj.engines.verifier import is_blocking, verify
from praj.observability import CostLedger
from praj.schemas import get_registry

FIX = Path(__file__).resolve().parents[1] / "fixtures"
SCHEMA = get_registry().resolve("t-alpha", "invoice")


def _txt(text: str) -> list[dict]:
    return parse_document(text.encode(), mime_type="text/plain", filename="x.txt")[0]


def _cells(blocks: list[dict]) -> list[dict]:
    return [b for b in blocks if b["kind"] == "CELL"]


def _blocking(checks) -> set[tuple[str, str]]:
    return {(c.field_name, c.check) for c in checks if is_blocking(c, SCHEMA)}


def _ladder(blocks, result, extractor=None):
    ctx = RecoveryContext(
        tenant_id="t-alpha", document_id="d", schema=SCHEMA, blocks=blocks,
        extractor=extractor or _NoModel(), ledger=CostLedger("d", "t-alpha", attempt_no=1),
        spend_cap_cents=1000,
    )
    return run_ladder(ctx, result, verify(result, blocks, SCHEMA))


class _NoModel:
    def extract(self, *a: object, **k: object) -> ExtractionResult:
        raise AssertionError("the model must not be called for a deterministic fix")


def _result(blocks, pointers: dict[str, tuple[str, ...]]) -> ExtractionResult:
    stub = StubExtractor(pointers={k: Pointer(v, None) for k, v in pointers.items()})
    return finalize(stub.extract(blocks, kind="invoice"), SCHEMA, blocks)


# ---------- table detection ------------------------------------------------

TABLE = "Item | Qty | Price | Amount\nWidget | 2 | $3.00 | $6.00\nGadget | 1 | $4.50 | $4.50\n"


def test_pipe_table_rows_keep_source_text_and_get_cells_with_provenance() -> None:
    blocks = _txt("Invoice\n" + TABLE)
    rows = [b for b in blocks if b.get("cells")]
    assert [r["text"] for r in rows] == TABLE.strip().splitlines()  # verbatim source rows
    cells = {b["id"]: b for b in _cells(blocks)}
    first = [cells[c] for c in rows[1]["cells"]]
    assert [c["text"] for c in first] == ["Widget", "2", "$3.00", "$6.00"]
    assert [c["column"] for c in first] == ["Item", "Qty", "Price", "Amount"]
    assert first[2]["ref"] == "line 3 col 3" and first[2]["row"] == 2 and first[2]["col"] == 3
    assert all(c["parent"] == rows[1]["id"] and c["table_id"] == "t1" for c in first)
    assert "column" not in cells[rows[0]["cells"][0]]  # header cells name no column
    assert next(b["text"] for b in blocks if b["kind"] == "LINE") == "Invoice"


def test_tab_and_framed_markdown_tables_are_detected() -> None:
    tab = _txt("a\tb\tc\n1\t2\t3\n")
    assert [c["text"] for c in _cells(tab)] == ["a", "b", "c", "1", "2", "3"]
    md = _txt("| Item | Amount |\n|------|-------:|\n| Fee | $5.00 |\n")
    cells = _cells(md)
    assert [c["text"] for c in cells] == ["Item", "Amount", "Fee", "$5.00"]
    assert cells[-1]["column"] == "Amount" and cells[-1]["row"] == 2
    assert any(b["text"].startswith("|---") for b in md)  # separator kept as source text


@pytest.mark.parametrize("text", [
    "Total | $5.00\n",                              # a single delimited line
    "a | b | c\n1 | 2\nx | y | z | w\n",            # rows of different widths
    "a | b\n1\t2\n",                                # different delimiters
    "Terms: net 30 | ship by air\n\nNote | fragile\n",  # broken by a blank line
])
def test_ambiguous_delimited_text_is_not_turned_into_a_table(text: str) -> None:
    blocks = _txt(text)
    assert _cells(blocks) == []
    assert not any(b.get("cells") for b in blocks)
    assert [b["text"] for b in blocks if b["kind"] == "LINE"] == [" ".join(ln.split()) for ln in text.splitlines() if ln]


def test_plain_text_email_body_tables_get_cells() -> None:
    eml = ("From: a@x.example\nSubject: s\nContent-Type: text/plain\n\n" + TABLE).encode()
    blocks = parse_document(eml, mime_type="message/rfc822", filename="m.eml")[0]
    cells = _cells(blocks)
    assert len(cells) == 12 and cells[5]["ref"] == "body line 2 col 2" and cells[5]["column"] == "Qty"


def test_prompt_shows_cell_columns_and_asks_for_cells_not_rows() -> None:
    prompt = render_prompt(_txt(TABLE), SCHEMA)
    assert "cell t=t1 r2 c2 (Qty) | 2" in prompt
    assert "table row: cite its cells" in prompt
    assert "never a whole row" in prompt


# ---------- verification ---------------------------------------------------


def test_whole_row_citation_blocks_and_is_narrowed_by_column_header() -> None:
    blocks = _txt(TABLE + "Total: $10.50\n")
    row = next(b for b in blocks if b["text"].startswith("Widget"))
    total = next(b["id"] for b in blocks if b["kind"] == "WORD" and b["text"] == "$10.50")
    res = _result(blocks, {f"line_items[0].{c}": (row["id"],) for c in
                           ("description", "quantity", "unit_price", "amount")} | {"total_amount": (total,)})
    blocking = _blocking(verify(res, blocks, SCHEMA))
    assert ("line_items[0].quantity", "cell_granularity") in blocking
    assert ("line_items[0].description", "cell_granularity") in blocking  # free text too

    out = _ladder(blocks, res)  # header fields (number/date/vendor) are absent: only line items matter here
    assert not [c for c in out.checks if c.field_name.startswith("line_items") and is_blocking(c, SCHEMA)]
    by = {k: out.result.normalized[k] for k in out.result.pointers if k.startswith("line_items")}
    assert by == {"line_items[0].description": "Widget", "line_items[0].quantity": "2",
                  "line_items[0].unit_price": "3.00", "line_items[0].amount": "6.00"}
    assert out.result.pointers["line_items[0].unit_price"].block_ids == (f"{row['id']}.c3",)


def test_row_citation_without_a_unique_matching_header_goes_to_review() -> None:
    """No header row (numbers in every row) -> no column names -> no guess."""
    blocks = _txt("Widget | 2 | $3.00 | $6.00\nGadget | 1 | $4.50 | $4.50\n")
    row = next(b for b in blocks if b.get("cells"))
    res = _result(blocks, {"line_items[0].amount": (row["id"],)})
    same_again = StubExtractor(pointers={"line_items[0].amount": Pointer((row["id"],), None)})
    out = _ladder(blocks, res, extractor=same_again)
    assert not out.passed and out.needs_human


def test_invalid_numeric_line_item_blocks_and_ends_in_review() -> None:
    blocks = _txt("Item | Qty | Amount\nWidget | two | $6.00\n")
    qty = next(b["id"] for b in _cells(blocks) if b["text"] == "two")
    res = _result(blocks, {"line_items[0].quantity": (qty,)})
    assert ("line_items[0].quantity", "value_format") in _blocking(verify(res, blocks, SCHEMA))
    out = _ladder(blocks, res, extractor=StubExtractor(pointers={"line_items[0].quantity": Pointer((qty,), None)}))
    assert out.needs_human and not out.passed


def test_malformed_line_item_pointer_blocks() -> None:
    blocks = _txt(TABLE)
    res = ExtractionResult(pointers={"line_items[0].amount": Pointer(("nope",), None)}, values={})
    assert ("line_items[0].amount", "evidence_present") in _blocking(verify(res, blocks, SCHEMA))


def test_absent_optional_line_item_columns_are_not_required() -> None:
    blocks = _txt(TABLE)
    cells = {(c["row"], c["col"]): c["id"] for c in _cells(blocks)}
    res = _result(blocks, {"line_items[0].description": (cells[2, 1],),
                           "line_items[0].amount": (cells[2, 4],)})
    checks = verify(res, blocks, SCHEMA)
    assert not any(c.field_name.startswith("line_items") and not c.passed for c in checks)
    assert not any(c.field_name == "line_items[0].quantity" for c in checks)


def test_cited_but_invalid_arithmetic_operand_is_recorded_as_failed_not_passed() -> None:
    blocks = _txt("Item | Amount\nWidget | n/a\nSubtotal: $6.00\n")
    na = next(b["id"] for b in _cells(blocks) if b["text"] == "n/a")
    sub = next(b["id"] for b in blocks if b["kind"] == "WORD" and b["text"] == "$6.00")
    checks = verify(_result(blocks, {"line_items[0].amount": (na,), "subtotal": (sub,)}), blocks, SCHEMA)
    arith = [c for c in checks if c.check == "arithmetic_consistency" and c.field_name == "subtotal"]
    assert len(arith) == 1 and not arith[0].passed and arith[0].reason.startswith("unverifiable")
    assert arith[0].severity == "advisory"  # the invalid line item itself is what blocks
    assert ("line_items[0].amount", "value_format") in _blocking(checks)


# ---------- staging replay -------------------------------------------------


def _staging_txt():
    blocks = parse_document((FIX / "e2e_invoice_a.txt").read_bytes(), mime_type="text/plain",
                            filename="e2e_invoice_a.txt")[0]
    chk = json.loads((FIX / "staging" / "deployh47_txt" / "extract.json").read_text(encoding="utf-8"))
    return blocks, result_from_checkpoint(chk)


def test_staging_txt_extraction_now_blocks_then_recovers_every_line_item() -> None:
    blocks, res = _staging_txt()
    assert res.pointers["line_items[0].quantity"].block_ids == ("b10",)  # the staging citation
    checks = verify(res, blocks, SCHEMA)
    assert {f for f, _ in _blocking(checks)} == {
        f"line_items[{i}].{c}" for i in range(3) for c in ("description", "quantity", "unit_price", "amount")
    } | {"currency"}  # Phase 4: a whole row cited as the currency blocks too (then withdrawn)
    out = _ladder(blocks, res)
    assert out.passed
    expected = json.loads((FIX / "e2e_invoice_a.expected.json").read_text(encoding="utf-8-sig"))
    for i, row in enumerate(expected["line_items"]):
        for col, want in row.items():
            assert out.result.normalized[f"line_items[{i}].{col}"] == want
    arith = {c.field_name: c.passed for c in verify(out.result, blocks, SCHEMA)
             if c.check == "arithmetic_consistency"}
    assert arith == {"subtotal": True, "total_amount": True}


def test_staging_txt_without_cells_goes_to_review_instead_of_silent_success() -> None:
    """Old parse (no CELL blocks) + the same row citations: line items now
    block, nothing deterministic can fix them, and a model that cites the
    row again ends in human review -- never a successful export."""
    blocks, res = _staging_txt()
    old = [dict(b) for b in blocks if b["kind"] != "CELL"]
    for b in old:
        b.pop("cells", None)
    assert any(is_blocking(c, SCHEMA) for c in verify(res, old, SCHEMA))
    again = StubExtractor(pointers=dict(res.pointers))
    out = _ladder(old, res, extractor=again)
    assert out.needs_human and not out.passed
