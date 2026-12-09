"""Phase 4 (doc-type expansion): balance sheet, income statement, cash flow.

tests/fixtures/phase4 (scripts/make_phase4_fixtures.py): a US balance sheet
with comparatives and parenthesised contra accounts (PDF), a statement of
operations (XLSX), a UK cash flow statement (CSV) and a UK service-company
profit and loss account without a gross-profit line (TXT). See
tests/unit/doc_oracle.py for the method.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from praj.engines.extraction import copy_value
from praj.engines.verifier import is_blocking, rules_not_evaluated, verify
from praj.schemas import get_registry
from tests.unit.doc_oracle import ROOT, arith, cx, pack, run

FIX = ROOT / "tests" / "fixtures" / "phase4"
DOCS = sorted(p for p in FIX.iterdir() if p.suffix != ".json")
KINDS = {"balance_sheet", "income_statement", "cash_flow_statement"}
# Rules whose inputs the document does not print (never a pass, never a failure).
NOT_PRINTED = {"income_statement_b.txt": ["revenue", "gross_profit", "operating_income"],
               "income_statement_c.pdf": ["revenue"], "income_statement_d.txt": ["revenue"]}


def _blocking(res, blocks, schema) -> set[tuple[str, str]]:
    return {(c.field_name, c.check) for c in verify(res, blocks, schema) if is_blocking(c, schema)}


def _cite(res, blocks, name: str, other: str) -> None:
    """``name`` cited from the block that ``other`` cites."""
    res.pointers[name] = res.pointers[other]
    res.values[name] = copy_value(res.pointers[name], {b["id"]: b for b in blocks})
    res.normalized.pop(name, None)


def _retext(res, blocks: list[dict], name: str, text: str) -> list[dict]:
    (bid,) = res.pointers[name].block_ids
    blocks = [{**b, "text": text} if b["id"] == bid else b for b in blocks]
    res.values[name] = copy_value(res.pointers[name], {b["id"]: b for b in blocks})
    res.normalized.pop(name, None)
    return blocks


@pytest.mark.parametrize("path", DOCS, ids=lambda p: p.name)
def test_statement_extracts_verifies_and_reconciles(path: Path):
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


def test_every_financial_statement_kind_has_a_fixture():
    kinds = {json.loads(p.read_text(encoding="utf-8"))["kind"] for p in FIX.glob("*.expected.json")}
    assert kinds == KINDS
    assert {p.suffix for p in DOCS} == {".pdf", ".xlsx", ".csv", ".txt"}


# ---------- balance sheet ------------------------------------------------------


def test_parenthesised_contra_accounts_are_negative():
    _, _, _, res = run(FIX / "balance_sheet_a.pdf")
    acc = next(n for n, v in res.values.items()
               if n.startswith("non_current_assets[") and str(v).startswith("("))
    assert res.normalized[acc] == "-21650"


def test_assets_must_equal_liabilities_plus_equity():
    _, schema, blocks, res = run(FIX / "balance_sheet_a.pdf")
    blocks = _retext(res, blocks, "total_equity", "53,080")
    assert ("total_equity", "arithmetic_consistency") in _blocking(res, blocks, schema)
    assert ("total_assets", "arithmetic_consistency") in _blocking(res, blocks, schema)
    assert ("total_liabilities_and_equity", "arithmetic_consistency") in _blocking(
        res, blocks, schema)


def test_a_total_read_from_the_prior_year_column_blocks():
    _, schema, blocks, res = run(FIX / "balance_sheet_a.pdf")
    (bid,) = res.pointers["total_current_assets"].block_ids
    line = next(b for b in blocks if b["id"] == bid)["parent"]
    prior = [b["id"] for b in blocks if b.get("parent") == line][-1]  # the 2025 figure
    res.pointers["total_current_assets"] = res.pointers["total_current_assets"].__class__(
        (prior,), None)
    res.values["total_current_assets"] = copy_value(res.pointers["total_current_assets"],
                                                    {b["id"]: b for b in blocks})
    res.normalized.pop("total_current_assets")
    assert {f for f, _ in _blocking(res, blocks, schema)} == {
        "total_current_assets", "total_assets"}


def test_a_subtotal_read_as_a_section_line_blocks():
    _, schema, blocks, res = run(FIX / "balance_sheet_a.pdf")
    rows = sorted({int(n.split("[")[1].split("]")[0]) for n in res.pointers
                   if n.startswith("current_assets[")})
    extra = f"current_assets[{rows[-1] + 1}].amount"
    _cite(res, blocks, extra, "total_current_assets")  # "Total current assets" as a line
    assert _blocking(res, blocks, schema) == {("total_current_assets", "arithmetic_consistency")}


# ---------- income statement ---------------------------------------------------


def test_gross_profit_that_does_not_follow_from_revenue_blocks():
    _, schema, blocks, res = run(FIX / "income_statement_a.xlsx")
    blocks = _retext(res, blocks, "gross_profit", "73350")
    assert {f for f, _ in _blocking(res, blocks, schema)} == {"gross_profit", "operating_income"}


def test_net_income_must_follow_from_profit_before_tax():
    _, schema, blocks, res = run(FIX / "income_statement_b.txt")
    blocks = _retext(res, blocks, "net_income", "123,310")
    assert _blocking(res, blocks, schema) == {("net_income", "arithmetic_consistency")}


def test_service_company_without_gross_profit_is_still_reconciled():
    _, schema, blocks, res = run(FIX / "income_statement_b.txt")
    # the gross-profit chain is not evaluated; revenue - expenses is
    assert "operating_income" in rules_not_evaluated(res, blocks, schema)
    assert arith(res, blocks, schema)["operating_income"].passed
    blocks = _retext(res, blocks, "operating_income", "152,200")
    assert _blocking(res, blocks, schema) == {("operating_income", "arithmetic_consistency")}
    assert not arith(res, blocks, schema)["income_before_tax"].passed  # advisory


def test_expense_lines_must_add_up_to_total_expenses():
    _, schema, blocks, res = run(FIX / "income_statement_b.txt")
    staff = next(n for n, v in res.values.items() if str(v) == "251,400")
    blocks = _retext(res, blocks, staff, "215,400")
    assert ("total_operating_expenses", "arithmetic_consistency") in _blocking(
        res, blocks, schema)


# ---------- cash flow ------------------------------------------------------------


def test_cash_at_end_must_follow_from_the_net_change():
    _, schema, blocks, res = run(FIX / "cash_flow_a.csv")
    blocks = _retext(res, blocks, "cash_end", "8,460")
    assert _blocking(res, blocks, schema) == {("cash_end", "arithmetic_consistency")}


def test_an_outflow_read_without_its_parentheses_blocks():
    _, schema, blocks, res = run(FIX / "cash_flow_a.csv")
    capex = next(n for n, v in res.values.items() if str(v) == "(9,650)")
    blocks = _retext(res, blocks, capex, "9,650")
    assert _blocking(res, blocks, schema) == {("net_cash_investing", "arithmetic_consistency")}


def test_a_missing_activity_section_total_is_not_assumed_zero():
    _, schema, blocks, res = run(FIX / "cash_flow_a.csv")
    for name in [n for n in res.pointers if n == "net_cash_financing"]:
        res.pointers.pop(name)
    # optional in the formula, so the printed change no longer reconciles
    assert ("net_change_in_cash", "arithmetic_consistency") in _blocking(res, blocks, schema)


def test_financial_statement_kinds_are_classifier_candidates():
    from praj.engines.doc_classifier import candidate_kinds
    assert KINDS <= set(candidate_kinds(get_registry(), "t-oracle"))
