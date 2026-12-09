"""Phase 2 (doc-type expansion): point-of-sale reports on real fixtures.

tests/fixtures/phase2 (scripts/make_phase2_fixtures.py): a thermal Z report
(TXT), a retail daily sales summary (XLSX), a transaction journal (CSV) and a
refund report (PDF). See tests/unit/doc_oracle.py for the method.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from praj.engines.verifier import is_blocking, rules_not_evaluated, verify
from tests.unit.doc_oracle import ROOT, arith, cx, pack, run, tamper

FIX = ROOT / "tests" / "fixtures" / "phase2"
DOCS = sorted(p for p in FIX.iterdir() if p.suffix != ".json")
POS_KINDS = {"pos_sales_report", "pos_transaction_report", "pos_refund_report"}


def _blocking(res, blocks, schema) -> list[tuple[str, str]]:
    return [(c.field_name, c.check) for c in verify(res, blocks, schema) if is_blocking(c, schema)]


@pytest.mark.parametrize("path", DOCS, ids=lambda p: p.name)
def test_report_extracts_verifies_and_reconciles(path: Path):
    truth, schema, blocks, res = run(path)
    report = cx.compare(truth, pack(res), actual_kind=truth["kind"], tenant="t-oracle")
    assert report["passed"], [r for r in report["fields"] if r["status"] != "OK"]
    for table, rows in truth["tables"].items():
        assert report["summary"]["tables"][table]["extracted"] == len(rows)
    assert _blocking(res, blocks, schema) == []
    checks = arith(res, blocks, schema)
    assert checks and all(c.passed for c in checks.values()), \
        [(k, c.reason) for k, c in checks.items() if not c.passed]
    assert rules_not_evaluated(res, blocks, schema) == []
    assert len(checks) == len(schema.consistency_rules)  # every rule ran on these reports


def test_every_pos_kind_has_a_fixture():
    kinds = {json.loads(p.read_text(encoding="utf-8"))["kind"] for p in FIX.glob("*.expected.json")}
    assert kinds == POS_KINDS
    assert {p.suffix for p in DOCS} == {".txt", ".xlsx", ".csv", ".pdf"}


# ---------- sales summary -------------------------------------------------


def test_net_sales_that_does_not_reconcile_blocks(tmp_path):
    _, schema, blocks, res = run(tamper(FIX / "pos_zreport_a.txt", "2,336.10", "2,363.10",
                                        tmp_path))
    assert _blocking(res, blocks, schema) == [("net_sales", "arithmetic_consistency")]
    # the advisory tax-inclusive check also notices, without blocking
    assert not arith(res, blocks, schema)["total_collected#2"].passed


def test_payment_method_totals_must_add_up_to_total_collected(tmp_path):
    _, schema, blocks, res = run(tamper(FIX / "pos_zreport_a.txt", "1,845.64", "1,854.64",
                                        tmp_path))
    assert _blocking(res, blocks, schema) == [("total_collected", "arithmetic_consistency")]


def test_discounts_printed_positive_or_negative_both_deduct():
    for name in ("pos_zreport_a.txt", "pos_daily_sales_b.xlsx"):  # "-112.40" vs "640.00"
        _, schema, blocks, res = run(FIX / name)
        assert arith(res, blocks, schema)["net_sales"].passed


def test_total_collected_not_printed_is_not_evaluated():
    _, schema, blocks, res = run(FIX / "pos_zreport_a.txt")
    res.pointers.pop("total_collected")
    skipped = rules_not_evaluated(res, blocks, schema)
    assert skipped == ["total_collected", "total_collected"]
    assert _blocking(res, blocks, schema) == []


# ---------- transaction journal: filtered column sums ----------------------


def test_sales_and_refunds_are_split_by_transaction_type():
    _, schema, blocks, res = run(FIX / "pos_transactions_a.csv")
    checks = arith(res, blocks, schema)
    assert checks["total_sales"].passed and checks["total_refunds"].passed
    # a refund read as a sale (its type cites a "Sale" cell) breaks both totals
    res.pointers["transactions[3].type"] = res.pointers["transactions[4].type"]
    res.values["transactions[3].type"] = res.values["transactions[4].type"]
    res.normalized.pop("transactions[3].type", None)
    assert sorted(_blocking(res, blocks, schema)) == [
        ("total_refunds", "arithmetic_consistency"), ("total_sales", "arithmetic_consistency")]


def test_type_column_absent_means_type_rules_are_not_evaluated():
    _, schema, blocks, res = run(FIX / "pos_transactions_a.csv")
    for name in [n for n in res.pointers if n.endswith(".type")]:
        res.pointers.pop(name)
    skipped = rules_not_evaluated(res, blocks, schema)
    assert "total_sales" in skipped and "total_refunds" in skipped
    assert arith(res, blocks, schema)["net_total"].passed


def test_no_matching_rows_sum_to_zero_not_to_absent():
    _, schema, blocks, res = run(FIX / "pos_transactions_a.csv")
    for i in (3, 6):  # the two refund rows
        for col in ("time", "receipt_number", "type", "payment_method", "amount"):
            res.pointers.pop(f"transactions[{i}].{col}")
    refunds = arith(res, blocks, schema)["total_refunds"]
    assert (refunds.passed, refunds.severity) == (False, "blocking")  # 31.49 printed, 0 listed


# ---------- refund report: magnitude and row counts ------------------------


def test_refund_rows_must_add_up_to_total_refunded(tmp_path):
    _, schema, blocks, res = run(tamper(FIX / "pos_refunds_a.pdf", "89.96", "98.96", tmp_path))
    assert _blocking(res, blocks, schema) == [("total_refunds", "arithmetic_consistency")]


def test_refund_count_is_checked_against_the_listed_rows():
    _, schema, blocks, res = run(FIX / "pos_refunds_a.pdf")
    assert arith(res, blocks, schema)["refund_count"].passed
    for col in ("date", "receipt_number", "item", "reason", "amount"):
        res.pointers.pop(f"refunds[4].{col}")
    count = arith(res, blocks, schema)["refund_count"]
    assert (count.passed, count.severity) == (False, "advisory")
    assert ("total_refunds", "arithmetic_consistency") in _blocking(res, blocks, schema)


def test_pos_kinds_are_classifier_candidates():
    from praj.engines.doc_classifier import candidate_kinds
    from praj.schemas import get_registry
    assert POS_KINDS <= set(candidate_kinds(get_registry(), "t-oracle"))


# ---------- staging follow-up: real Bedrock output --------------------------
# tests/fixtures/staging/phase2_pos_zreport_a: parse + extract checkpoints of
# the Z report staging sent to review (E2E 2026-12-07, image 85152dc). The
# model cited every value as its whole LINE ("GROSS SALES 2,486.50",
# "Cash 18 412.35"); schema_remap narrowed all but the payment rows, whose
# "count" column recovery did not treat as numeric.

STAGED = ROOT / "tests" / "fixtures" / "staging" / "phase2_pos_zreport_a"


def _staged():
    from praj.engines.schema_mapping import finalize, result_from_checkpoint
    from praj.schemas import get_registry
    blocks = json.loads((STAGED / "parse.json").read_text(encoding="utf-8-sig"))["blocks"]
    schema = get_registry().resolve("t-alpha", "pos_sales_report")
    res = finalize(result_from_checkpoint(json.loads(
        (STAGED / "extract.json").read_text(encoding="utf-8-sig"))), schema, blocks)
    return blocks, schema, res


def _ladder(blocks, schema, res):
    from praj.engines.recovery import RecoveryContext, run_ladder
    from praj.observability import CostLedger
    ctx = RecoveryContext("t-alpha", "doc", schema, blocks, extractor=None,
                          ledger=CostLedger(document_id="doc", tenant_id="t-alpha"),
                          spend_cap_cents=100)
    return run_ladder(ctx, res, verify(res, blocks, schema))


def test_staging_zreport_whole_line_citations_recover_for_free():
    blocks, schema, res = _staged()
    failed = [c for c in verify(res, blocks, schema) if not c.passed]
    assert len(failed) == 22 and {c.check for c in failed} == {"value_format"}  # as on staging
    out = _ladder(blocks, schema, res)
    assert (out.passed, out.strategy) == (True, "schema_remap")  # no paid step, no review
    assert [c for c in out.checks if not c.passed] == []
    truth = json.loads((FIX / "pos_zreport_a.expected.json").read_text(encoding="utf-8"))
    report = cx.compare(truth, pack(out.result), actual_kind="pos_sales_report", tenant="t-alpha")
    assert report["passed"], [r for r in report["fields"] if r["status"] != "OK"]


def test_staging_zreport_payment_rows_split_into_method_count_amount():
    blocks, schema, res = _staged()
    out = _ladder(blocks, schema, res)
    assert [(out.result.values[f"payments[{i}].method"], out.result.values[f"payments[{i}].count"],
             out.result.values[f"payments[{i}].amount"]) for i in range(3)] == [
        ("Cash", "18", "412.35"), ("Card", "96", "1,845.64"), ("Mobile", "21", "265.00")]


def test_staging_zreport_payment_rows_that_do_not_add_up_still_block():
    from praj.engines.recovery import RecoveryContext, _schema_remap
    from praj.engines.schema_mapping import finalize
    from praj.observability import CostLedger
    blocks, schema, res = _staged()
    # "Card 96 1,845.64" printed as 1,854.64: the payment rows no longer sum
    # to TOTAL COLLECTED -- narrowing must not hide that
    blocks = [{**b, "text": b["text"].replace("1,845.64", "1,854.64")} for b in blocks]
    res.values.clear()
    res = finalize(res, schema, blocks)
    ctx = RecoveryContext("t-alpha", "doc", schema, blocks, extractor=None,
                          ledger=CostLedger(document_id="doc", tenant_id="t-alpha"),
                          spend_cap_cents=100)
    out = _schema_remap(ctx, res)
    assert out.values["payments[1].amount"] == "1,854.64"
    assert {(c.field_name, c.check) for c in verify(out, blocks, schema)
            if is_blocking(c, schema)} == {("total_collected", "arithmetic_consistency")}
