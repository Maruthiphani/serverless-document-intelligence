"""Phase 5 (inventory and operations): inventory report, delivery note,
expense report.

tests/fixtures/phase5 (scripts/make_phase5_fixtures.py): a two-page stock
movement report with returns, negative adjustments and mixed units (PDF), a
stock valuation with decimal kilograms (XLSX), a delivery note with
back-orders (DOCX), a packing slip with rejected goods (TXT), a US expense
report with a refund, company-card items and an advance (CSV) and a UK
expense claim with VAT (PDF). See tests/unit/doc_oracle.py for the method.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from praj.engines.extraction import Pointer, copy_value
from praj.engines.normalize import canonical_unit, normalize
from praj.engines.verifier import is_blocking, rules_not_evaluated, verify
from praj.schemas import get_registry
from tests.unit.doc_oracle import ROOT, arith, cx, pack, run

FIX = ROOT / "tests" / "fixtures" / "phase5"
DOCS = sorted(p for p in FIX.iterdir() if p.suffix != ".json")
KINDS = {"inventory_report", "delivery_note", "expense_report"}


def _rows(n: int, col: str) -> list[str]:
    return [f"items[{i}].{col}" for i in range(n)]


# Rules whose inputs the document does not print (never a pass, never a failure).
NOT_PRINTED = {
    "inventory_report_b.xlsx": _rows(10, "closing_qty"),  # on hand only, no movements
    "delivery_note_a.docx": _rows(7, "accepted_qty"),  # nothing received yet
    "delivery_note_b.txt": [*_rows(7, "ordered_qty"), "total_quantity"],
    "expense_report_b.pdf": ["non_reimbursable_total"],
}


def _blocking(res, blocks, schema) -> set[tuple[str, str]]:
    return {(c.field_name, c.check) for c in verify(res, blocks, schema) if is_blocking(c, schema)}


def _retext(res, blocks: list[dict], name: str, text: str) -> list[dict]:
    (bid,) = res.pointers[name].block_ids
    blocks = [{**b, "text": text} if b["id"] == bid else b for b in blocks]
    res.values[name] = copy_value(res.pointers[name], {b["id"]: b for b in blocks})
    res.normalized.pop(name, None)
    return blocks


@pytest.mark.parametrize("path", DOCS, ids=lambda p: p.name)
def test_document_extracts_verifies_and_reconciles(path: Path):
    truth, schema, blocks, res = run(path)
    report = cx.compare(truth, pack(res), actual_kind=truth["kind"], tenant="t-oracle")
    assert report["passed"], [r for r in report["fields"] if r["status"] != "OK"]
    for table, rows in truth["tables"].items():
        assert report["summary"]["tables"][table]["extracted"] == len(rows)
    assert _blocking(res, blocks, schema) == set()
    checks = arith(res, blocks, schema)
    assert checks and all(c.passed for c in checks.values()), \
        [(k, c.reason) for k, c in checks.items() if not c.passed]
    assert rules_not_evaluated(res, blocks, schema) == NOT_PRINTED.get(path.name, [])


def test_every_operations_kind_has_a_fixture_in_several_formats():
    kinds = {json.loads(p.read_text(encoding="utf-8"))["kind"] for p in FIX.glob("*.expected.json")}
    assert kinds == KINDS
    assert {p.suffix for p in DOCS} == {".pdf", ".xlsx", ".docx", ".csv", ".txt"}


def test_operations_kinds_are_classifier_candidates():
    from praj.engines.doc_classifier import candidate_kinds
    assert KINDS <= set(candidate_kinds(get_registry(), "t-oracle"))


# ---------- quantities and units -------------------------------------------------


@pytest.mark.parametrize(("text", "value", "unit"), [
    ("120", "120", None), ("1,250", "1250", None), ("12.5", "12.5", None),
    ("(5)", "-5", None), ("-5", "-5", None), ("+3", "3", None), ("(0)", "0", None),
    ("45.5 kg", "45.5", "kg"), ("24 Each", "24", "ea"), ("3 boxes", "3", "box"),
    ("(2) KGS", "-2", "kg"), ("1.5L", "1.5", "l"), ("x 4", "4", None),
])
def test_quantity_is_signed_and_keeps_its_unit(text: str, value: str, unit: str | None):
    norm = normalize("quantity", text)
    assert (norm.ok, norm.value, norm.unit) == (True, value, unit)


@pytest.mark.parametrize("text", ["", "ten", "EA", "(-5)", "5-", "12 kg 3"])
def test_unreadable_quantity_is_rejected(text: str):
    assert not normalize("quantity", text).ok


def test_unit_spellings_share_one_name_and_are_never_converted():
    assert {canonical_unit(u) for u in ("EA", "each", "Pcs", "units")} == {"ea"}
    assert canonical_unit("Kilograms") == canonical_unit("KG") == "kg"
    assert canonical_unit("tray") == "tray"  # unknown units compare as printed
    assert canonical_unit("box") != canonical_unit("case")


# ---------- inventory report -------------------------------------------------------


def _cell(res, truth_rows: list[dict], col: str, pred) -> str:
    i = next(i for i, r in enumerate(truth_rows) if col in r and pred(r[col]))
    return f"items[{i}].{col}"


def test_multi_page_stock_table_is_read_from_both_pages():
    truth, _, blocks, res = run(FIX / "inventory_report_a.pdf")
    by_id = {b["id"]: b for b in blocks}
    pages = {by_id[res.pointers[f"items[{i}].closing_qty"].block_ids[0]]["page"]
             for i in range(len(truth["tables"]["items"]))}
    assert pages == {1, 2}


def test_negative_adjustment_in_parentheses_reduces_stock():
    truth, schema, blocks, res = run(FIX / "inventory_report_a.pdf")
    name = _cell(res, truth["tables"]["items"], "adjustment_qty", lambda v: v.startswith("("))
    assert res.normalized[name].startswith("-")
    row = name.split(".")[0]
    assert arith(res, blocks, schema)  # the row reconciles with the reduction ...
    blocks = _retext(res, blocks, name, res.values[name].strip("()"))  # ... read as an increase
    assert (f"{row}.closing_qty", "arithmetic_consistency") in _blocking(res, blocks, schema)


def test_customer_returns_are_added_back_to_stock():
    truth, schema, blocks, res = run(FIX / "inventory_report_a.pdf")
    name = _cell(res, truth["tables"]["items"], "returned_qty", lambda v: True)
    row = name.split(".")[0]
    res.pointers.pop(name)  # a return missed by the extraction
    assert (f"{row}.closing_qty", "arithmetic_consistency") in _blocking(res, blocks, schema)


def test_closing_stock_that_does_not_follow_from_the_movements_blocks():
    _, schema, blocks, res = run(FIX / "inventory_report_a.pdf")
    blocks = _retext(res, blocks, "items[3].closing_qty",
                     str(int(res.normalized["items[3].closing_qty"]) + 10))
    assert _blocking(res, blocks, schema) == {
        ("items[3].closing_qty", "arithmetic_consistency"),
        ("items[3].inventory_value", "arithmetic_consistency")}


def test_inventory_value_must_be_quantity_times_unit_cost():
    _, schema, blocks, res = run(FIX / "inventory_report_b.xlsx")
    blocks = _retext(res, blocks, "items[2].inventory_value", "765.74")
    assert _blocking(res, blocks, schema) == {
        ("items[2].inventory_value", "arithmetic_consistency"),
        ("total_inventory_value", "arithmetic_consistency")}


def test_decimal_kilogram_quantities_are_kept_exact():
    _, _, _, res = run(FIX / "inventory_report_b.xlsx")
    assert res.normalized["items[1].closing_qty"] == "380.25"
    assert res.normalized["items[1].unit"] == "kg"


def test_report_title_is_not_taken_for_the_company():
    _, schema, blocks, res = run(FIX / "inventory_report_a.pdf")
    title = next(b for b in blocks if b["kind"] == "LINE" and b["text"] == "Stock Movement Report")
    res.pointers["company_name"] = Pointer((title["id"],), None)
    res.values["company_name"] = title["text"]
    res.normalized.pop("company_name", None)
    assert "company_name" in {f for f, _ in _blocking(res, blocks, schema)}


def test_stock_rows_cited_as_whole_lines_recover_for_free():
    from praj.engines.recovery import RecoveryContext, run_ladder
    from praj.observability import CostLedger
    truth, schema, blocks, res = run(FIX / "inventory_report_a.pdf")
    by_id = {b["id"]: b for b in blocks}
    for name in [n for n in res.pointers if n.startswith("items[") and n.endswith("_qty")]:
        line = by_id[res.pointers[name].block_ids[0]]["parent"]  # the cell's row
        res.pointers[name] = Pointer((line,), None)
        res.values[name] = by_id[line]["text"]
        res.normalized.pop(name, None)
    assert "cell_granularity" in {c for _, c in _blocking(res, blocks, schema)}
    ctx = RecoveryContext("t-oracle", "doc", schema, blocks, extractor=None,
                          ledger=CostLedger(document_id="doc", tenant_id="t-oracle"),
                          spend_cap_cents=100)
    out = run_ladder(ctx, res, verify(res, blocks, schema))
    assert (out.passed, out.strategy) == (True, "schema_remap")
    report = cx.compare(truth, pack(out.result), actual_kind=truth["kind"], tenant="t-oracle")
    assert report["passed"], [r for r in report["fields"] if r["status"] != "OK"]


# ---------- delivery note ----------------------------------------------------------


def test_delivered_plus_backordered_must_equal_ordered():
    _, schema, blocks, res = run(FIX / "delivery_note_a.docx")
    blocks = _retext(res, blocks, "items[1].backordered_qty", "120")
    assert _blocking(res, blocks, schema) == {("items[1].ordered_qty", "arithmetic_consistency")}


def test_total_quantity_must_match_the_delivered_lines():
    _, schema, blocks, res = run(FIX / "delivery_note_a.docx")
    blocks = _retext(res, blocks, "items[3].delivered_qty", "63")  # 36 misread
    assert _blocking(res, blocks, schema) == {
        ("items[3].ordered_qty", "arithmetic_consistency"),
        ("total_quantity", "arithmetic_consistency")}


def test_accepted_is_delivered_less_rejected():
    _, schema, blocks, res = run(FIX / "delivery_note_b.txt")
    assert arith(res, blocks, schema)["items[0].accepted_qty"].passed  # 24.5 - 1.5 = 23
    blocks = _retext(res, blocks, "items[0].accepted_qty", "24.5")  # rejection ignored
    assert _blocking(res, blocks, schema) == {("items[0].accepted_qty", "arithmetic_consistency")}


def test_quantities_in_different_units_are_never_added():
    _, schema, blocks, res = run(FIX / "delivery_note_b.txt")
    # a delivered quantity printed in boxes on a kilogram row
    blocks = _retext(res, blocks, "items[0].delivered_qty", "24.5 box")
    (check,) = [c for c in verify(res, blocks, schema)
                if c.field_name == "items[0].accepted_qty" and c.check == "arithmetic_consistency"]
    assert not check.passed and "different units" in check.reason
    assert is_blocking(check, schema)


def test_a_total_over_mixed_units_is_not_evaluated():
    _, schema, blocks, res = run(FIX / "delivery_note_b.txt")
    # a printed total over kg, box, bunch, each and tray rows has nothing to reconcile
    res.pointers["total_quantity"] = res.pointers["total_packages"]
    res.values["total_quantity"] = res.values["total_packages"]
    assert "total_quantity" in rules_not_evaluated(res, blocks, schema)
    assert ("total_quantity", "arithmetic_consistency") not in _blocking(res, blocks, schema)


# ---------- expense report ---------------------------------------------------------


def test_refund_line_is_negative_and_reduces_the_claim():
    _, schema, blocks, res = run(FIX / "expense_report_b.pdf")
    assert res.normalized["expenses[5].total"] == "-21.60"
    blocks = _retext(res, blocks, "expenses[5].total", "21.60")  # refund read as a charge
    assert ("expenses[5].total", "arithmetic_consistency") in _blocking(res, blocks, schema)
    assert ("total_expenses", "arithmetic_consistency") in _blocking(res, blocks, schema)


def test_expense_line_total_must_be_amount_plus_tax():
    _, schema, blocks, res = run(FIX / "expense_report_a.csv")
    blocks = _retext(res, blocks, "expenses[2].tax", "75.60")
    assert ("expenses[2].total", "arithmetic_consistency") in _blocking(res, blocks, schema)
    assert ("tax_total", "arithmetic_consistency") in _blocking(res, blocks, schema)


def test_company_paid_items_are_not_reimbursed():
    _, schema, blocks, res = run(FIX / "expense_report_a.csv")
    assert arith(res, blocks, schema)["non_reimbursable_total"].passed
    # an employee-paid line marked as company paid changes the non-reimbursable total
    blocks = _retext(res, blocks, "expenses[2].reimbursable", "No")
    assert ("non_reimbursable_total", "arithmetic_consistency") in _blocking(res, blocks, schema)


def test_amount_due_must_deduct_the_advance():
    _, schema, blocks, res = run(FIX / "expense_report_a.csv")
    res.pointers.pop("advance_amount")  # the advance line missed
    assert _blocking(res, blocks, schema) == {("amount_due", "arithmetic_consistency")}


def test_reimbursement_that_does_not_follow_blocks():
    _, schema, blocks, res = run(FIX / "expense_report_b.pdf")
    blocks = _retext(res, blocks, "amount_due", "264.15")
    assert _blocking(res, blocks, schema) == {("amount_due", "arithmetic_consistency")}
