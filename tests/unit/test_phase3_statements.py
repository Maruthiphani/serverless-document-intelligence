"""Phase 3 (doc-type expansion): bank and credit card statements.

tests/fixtures/phase3 (scripts/make_phase3_fixtures.py): a two-page bank
statement (PDF), an Indian current-account statement with Cr / Dr balances
and an overdraft (TXT), a 130-row account export (XLSX, read in parts), a
card statement with CR-marked payments (PDF) and a card activity export
(CSV). See tests/unit/doc_oracle.py for the method.
"""
from __future__ import annotations

import json
import math
import re
from pathlib import Path

import pytest

from praj.engines.bedrock_extractor import BedrockExtractor, _table_chunks, _units
from praj.engines.extraction import Pointer, copy_value
from praj.engines.normalize import normalize
from praj.engines.verifier import is_blocking, rules_not_evaluated, verify
from praj.schemas import get_registry
from tests.unit.doc_oracle import ROOT, arith, cx, pack, run

FIX = ROOT / "tests" / "fixtures" / "phase3"
DOCS = sorted(p for p in FIX.iterdir() if p.suffix != ".json")
KINDS = {"bank_statement", "credit_card_statement"}
# Rules whose inputs the document does not print (never a pass, never a failure).
NOT_PRINTED = {
    "bank_statement_long.xlsx": ["closing_balance", "total_credits", "total_debits"],
    "card_statement_b.csv": ["available_credit"],
}


def _blocking(res, blocks, schema) -> set[tuple[str, str]]:
    return {(c.field_name, c.check) for c in verify(res, blocks, schema) if is_blocking(c, schema)}


def _retext(res, blocks: list[dict], name: str, text: str) -> list[dict]:
    """The document as if ``name``'s (single) cited block printed ``text``."""
    (bid,) = res.pointers[name].block_ids
    blocks = [{**b, "text": text} if b["id"] == bid else b for b in blocks]
    res.values[name] = copy_value(res.pointers[name], {b["id"]: b for b in blocks})
    res.normalized.pop(name, None)
    return blocks


def _drop_row(res, table: str, i: int) -> None:
    for name in [n for n in res.pointers if n.startswith(f"{table}[{i}].")]:
        res.pointers.pop(name)
        res.values.pop(name, None)
        res.normalized.pop(name, None)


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


def test_every_statement_kind_has_fixtures_in_several_formats():
    kinds = {json.loads(p.read_text(encoding="utf-8"))["kind"] for p in FIX.glob("*.expected.json")}
    assert kinds == KINDS
    assert {p.suffix for p in DOCS} == {".pdf", ".txt", ".xlsx", ".csv"}


def test_every_balance_is_checked_against_the_one_before():
    _, schema, blocks, res = run(FIX / "bank_statement_a.pdf")
    running = [k for k in arith(res, blocks, schema) if k.startswith("transactions[")]
    assert len(running) == 34  # every row, the first against the opening balance


# ---------- bank statements: balances --------------------------------------


def test_closing_balance_that_does_not_reconcile_blocks():
    _, schema, blocks, res = run(FIX / "bank_statement_b.txt")
    blocks = _retext(res, blocks, "closing_balance", "60,040.75")
    assert _blocking(res, blocks, schema) == {("closing_balance", "arithmetic_consistency")}
    assert sum(not c.passed for c in arith(res, blocks, schema).values()) == 2  # totals and rows


def test_a_wrong_running_balance_blocks_that_row_and_the_next():
    _, schema, blocks, res = run(FIX / "bank_statement_b.txt")
    blocks = _retext(res, blocks, "transactions[3].balance", "2,690.00 Dr")
    assert _blocking(res, blocks, schema) == {
        ("transactions[3].balance", "arithmetic_consistency"),
        ("transactions[4].balance", "arithmetic_consistency")}


def test_dr_cr_markers_sign_the_balance():
    _, schema, blocks, res = run(FIX / "bank_statement_b.txt")
    assert res.normalized["transactions[3].balance"] == "-2960.00"  # "2,960.00 Dr": overdrawn
    assert res.normalized["opening_balance"] == "45210.00"  # "45,210.00 Cr"
    blocks = _retext(res, blocks, "transactions[3].balance", "2,960.00 Cr")
    assert ("transactions[3].balance", "arithmetic_consistency") in _blocking(res, blocks, schema)


def test_markers_are_amounts_only_on_fields_that_declare_them():
    assert not normalize("money", "1,234.00 Cr").ok  # invoice-family money: unchanged
    assert normalize("money", "1,234.00 Cr", dr_cr="credit_positive").value == "1234.00"
    assert normalize("money", "1,234.00 CR", dr_cr="debit_positive").value == "-1234.00"
    assert normalize("money", "1,234.00 DR", dr_cr="debit_positive").value == "1234.00"
    assert not normalize("money", "CR", dr_cr="credit_positive").ok


def test_a_debit_read_as_a_credit_blocks():
    _, schema, blocks, res = run(FIX / "bank_statement_a.pdf")
    debit = next(n for n in sorted(res.pointers) if re.fullmatch(r"transactions\[\d+\]\.debit", n))
    credit = debit.replace(".debit", ".credit")
    res.pointers[credit] = res.pointers.pop(debit)
    res.values[credit] = res.values.pop(debit)
    res.normalized[credit] = res.normalized.pop(debit)
    assert {f for f, _ in _blocking(res, blocks, schema)} >= {
        "total_credits", "total_debits", "closing_balance", debit.replace(".debit", ".balance")}


def test_a_missing_row_blocks_the_long_statement():
    _, schema, blocks, res = run(FIX / "bank_statement_long.xlsx")
    _drop_row(res, "transactions", 64)
    assert _blocking(res, blocks, schema) == {
        ("closing_balance", "arithmetic_consistency"),
        ("transactions[65].balance", "arithmetic_consistency")}


def test_closing_without_printed_totals_is_checked_from_the_rows_only():
    _, schema, blocks, res = run(FIX / "bank_statement_long.xlsx")
    checks = arith(res, blocks, schema)
    assert "closing_balance" in checks and "closing_balance#2" not in checks
    assert checks["closing_balance"].passed


def test_a_balance_cited_as_a_sum_is_refused():
    _, schema, blocks, res = run(FIX / "bank_statement_a.pdf")
    debits = sorted(n for n in res.pointers if n.endswith(".debit"))
    res.pointers["total_debits"] = Pointer(
        tuple(b for n in debits for b in res.pointers[n].block_ids), "sum")
    res.values["total_debits"] = copy_value(res.pointers["total_debits"],
                                            {b["id"]: b for b in blocks})
    res.normalized.pop("total_debits")
    join = [c for c in verify(res, blocks, schema)
            if c.field_name == "total_debits" and c.check == "join_rule"]
    assert join and not join[0].passed  # recorded (relaxed tier: advisory) ...
    rule = arith(res, blocks, schema)["total_debits"]  # ... and the reconciliation refuses it
    assert (rule.passed, rule.severity) == (False, "blocking")
    assert rule.reason.startswith("unverifiable")


# ---------- card statements --------------------------------------------------


def test_cr_marked_payment_reduces_the_card_balance():
    _, schema, blocks, res = run(FIX / "card_statement_a.pdf")
    pay = next(n for n, v in res.values.items() if str(v).endswith(" CR"))
    assert res.normalized[pay] == "-1000.00"
    blocks = _retext(res, blocks, pay, "1,000.00")  # marker lost: read as a purchase
    rows = arith(res, blocks, schema)["new_balance#2"]
    # Phase 3 staging: the rows rule blocks (fees / interest may be summary-only)
    assert not rows.passed and rows.severity == "blocking"


def test_new_balance_that_does_not_reconcile_blocks():
    _, schema, blocks, res = run(FIX / "card_statement_a.pdf")
    blocks = _retext(res, blocks, "new_balance", "1,063.19")
    assert _blocking(res, blocks, schema) == {("new_balance", "arithmetic_consistency")}


def test_card_summary_without_any_component_is_not_evaluated():
    _, schema, blocks, res = run(FIX / "card_statement_b.csv")
    for name in ("payments_credits", "purchases_total", "fees_total"):
        res.pointers.pop(name)
    assert "new_balance" in rules_not_evaluated(res, blocks, schema)
    assert _blocking(res, blocks, schema) == set()


# ---------- long tables: read in parts ---------------------------------------


class _OracleBedrock:
    """Answers each part with the oracle's pointers for the blocks that part
    shows, numbering table rows from 0 per part -- including rows of the
    repeated opening context, as a model might."""

    def __init__(self, pointers: dict[str, Pointer], schema):
        self.pointers, self.schema, self.calls = pointers, schema, []

    def converse(self, **kw):
        prompt = kw["messages"][0]["content"][0]["text"]
        self.calls.append(kw["inferenceConfig"]["maxTokens"])
        shown = set(re.findall(r"\bb\d+\b", prompt))
        out, rows = {}, {}
        for name, ptr in self.pointers.items():
            if not set(ptr.block_ids) <= shown:
                continue
            m = re.fullmatch(r"(\w+)\[(\d+)\]\.(\w+)", name)
            if m is None:
                out[name] = ptr
            else:
                rows.setdefault(int(m[2]), {})[m[3]] = (m[1], ptr)
        for local, i in enumerate(sorted(rows)):
            for col, (table, ptr) in rows[i].items():
                out[f"{table}[{local}].{col}"] = ptr
        body = {"pointers": {n: {"block_ids": list(p.block_ids), "join": p.join}
                             for n, p in out.items()}}
        return {"output": {"message": {"content": [{"text": json.dumps(body)}]}},
                "usage": {"inputTokens": 10, "outputTokens": 5}}


def test_long_statement_is_read_in_parts_and_reassembled():
    truth, schema, blocks, oracle_res = run(FIX / "bank_statement_long.xlsx")
    fake = _OracleBedrock(oracle_res.pointers, schema)
    res = BedrockExtractor(client=fake, schema=schema).extract(blocks, kind=schema.kind)
    parts = math.ceil(len(_units(blocks)) / schema.table_chunk_units)
    assert parts > 1 and fake.calls == [8192] * parts
    assert res.pointers == oracle_res.pointers  # every row once, in order
    assert (res.input_tokens, res.output_tokens) == (10 * parts, 5 * parts)
    report = cx.compare(truth, pack(res), actual_kind=truth["kind"], tenant="t-oracle")
    assert report["passed"] and report["summary"]["tables"]["transactions"]["extracted"] == 130
    assert _blocking(res, blocks, schema) == set()


def test_short_documents_and_other_kinds_keep_one_call():
    _, schema, blocks, oracle_res = run(FIX / "bank_statement_b.txt")
    assert _table_chunks(blocks, schema) == []
    fake = _OracleBedrock(oracle_res.pointers, schema)
    BedrockExtractor(client=fake, schema=schema).extract(blocks, kind=schema.kind)
    assert fake.calls == [4096]
    _, _, long_blocks, _ = run(FIX / "bank_statement_long.xlsx")
    assert _table_chunks(long_blocks, get_registry().resolve("t", "invoice")) == []
    assert all(get_registry().resolve("t", k).table_chunk_units == 0 for k in (
        "invoice", "receipt", "purchase_order", "credit_note", "debit_note", "quotation"))


def test_statement_kinds_are_classifier_candidates():
    from praj.engines.doc_classifier import candidate_kinds
    assert KINDS <= set(candidate_kinds(get_registry(), "t-oracle"))
