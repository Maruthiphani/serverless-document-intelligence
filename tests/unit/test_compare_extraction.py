"""scripts/compare_extraction.py -- the E2E ground-truth comparator."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("compare_extraction", ROOT / "scripts" / "compare_extraction.py")
cx = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cx)

EXPECTED = json.loads((ROOT / "tests" / "fixtures" / "e2e_invoice_a.expected.json").read_text("utf-8-sig"))


def _perfect_pack() -> dict:
    values = dict(EXPECTED["fields"])
    for i, row in enumerate(EXPECTED["line_items"]):
        for col, v in row.items():
            values[f"line_items[{i}].{col}"] = v
    return {"values": values, "pointers": {k: {"block_ids": ["b1"], "join": None} for k in values}}


def _status(report, field):
    return next(r["status"] for r in report["fields"] if r["field"] == field)


def test_perfect_extraction_passes_with_format_variation():
    pack = _perfect_pack()
    pack["values"]["total_amount"] = "$536.25"          # currency symbol
    pack["values"]["invoice_date"] = "Dec 1, 2026"      # textual date
    pack["values"]["vendor_name"] = "ACME  Widgets, LLC"  # case/space/punct
    pack["values"]["line_items[0].quantity"] = 10.0      # numeric type
    r = cx.compare(EXPECTED, pack, actual_kind="invoice", tenant="__default__")
    assert r["passed"], r["fields"]
    assert r["summary"]["line_items"] == {"expected": 3, "extracted": 3}


def test_missing_wrong_truncated_and_no_evidence_are_defects():
    pack = _perfect_pack()
    del pack["values"]["due_date"]
    pack["values"]["subtotal"] = "50.00"
    pack["values"]["total_amount"] = ".25"               # Truncation must not pass
    pack["pointers"]["customer_name"] = {"block_ids": [], "join": None}
    r = cx.compare(EXPECTED, pack, actual_kind="invoice", tenant="__default__")
    assert not r["passed"]
    assert _status(r, "due_date") == "MISSING"
    assert _status(r, "subtotal") == "WRONG"
    assert _status(r, "total_amount") == "WRONG"
    assert _status(r, "customer_name") == "NO_EVIDENCE"


def test_kind_mismatch_fails_and_extra_fields_are_informational():
    pack = _perfect_pack()
    pack["values"]["currency"] = "USD"
    r = cx.compare(EXPECTED, pack, actual_kind="receipt", tenant="__default__")
    assert not r["passed"] and not r["kind"]["ok"]
    assert r["extra"] == {"currency": {"value": "USD", "literal": "USD"}}
    r2 = cx.compare(EXPECTED, pack, actual_kind="invoice", tenant="__default__")
    assert r2["passed"]


def test_canonical_value_is_evaluated_and_rejections_reported():
    pack = _perfect_pack()
    pack["values"]["customer_name"] = "Bill To: Beta Corp"   # verbatim literal
    pack["values"]["currency"] = "$15.00"
    pack["pointers"]["currency"] = {"block_ids": ["b9"], "join": None}
    # earlier pack (no canonical values): the label-polluted literal is WRONG
    r = cx.compare(EXPECTED, pack, actual_kind="invoice", tenant="__default__")
    assert _status(r, "customer_name") == "WRONG"
    # pipeline canonical output present: evaluated on it, literal kept for traceability
    pack["normalized"] = {"customer_name": "Beta Corp", "currency": None}
    r = cx.compare(EXPECTED, pack, actual_kind="invoice", tenant="__default__")
    row = next(x for x in r["fields"] if x["field"] == "customer_name")
    assert (row["status"], row["extracted"], row["literal"]) == ("OK", "Beta Corp", "Bill To: Beta Corp")
    assert r["extra"]["currency"] == {"value": None, "literal": "$15.00"}
    assert r["summary"]["extra_rejected"] == 1
    # a wrong canonical value still fails -- the evaluator is not loosened
    pack["normalized"]["customer_name"] = "Bill To: Beta Corp"
    assert _status(cx.compare(EXPECTED, pack, actual_kind="invoice", tenant="__default__"), "customer_name") == "WRONG"
