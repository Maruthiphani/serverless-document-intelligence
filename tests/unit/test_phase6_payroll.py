"""Phase 6 (payroll): employee payslip and payroll summary report.

tests/fixtures/phase6 (scripts/make_phase6_fixtures.py): a US earnings
statement with current / YTD columns (PDF), a UK payslip whose total
deductions include PAYE and NI, with a full NI number and bank details (DOCX),
a Canadian pay stub with a full SIN (TXT), a two-page payroll register (PDF),
a UK payroll summary with an NI-number column (XLSX) and a weekly register
with masked SSNs and full deposit accounts (CSV).

Payroll kinds are PII kinds, so every fixture is run on PII-MASKED blocks,
as production runs them. See tests/unit/doc_oracle.py for the method.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from praj.engines.extraction import Pointer, copy_value
from praj.engines.native_formats import MIME_BY_EXT, parse_document
from praj.engines.verifier import is_blocking, rules_not_evaluated, verify
from praj.schemas import get_registry
from praj.security import mask, mask_blocks
from tests.unit.doc_oracle import ROOT, arith, cx, pack, run

FIX = ROOT / "tests" / "fixtures" / "phase6"
DOCS = sorted(p for p in FIX.iterdir() if p.suffix != ".json")
KINDS = {"payslip", "payroll_summary"}
# Rules whose inputs the document does not print (never a pass, never a failure).
NOT_PRINTED = {
    "payslip_a.pdf": ["earnings[2].amount", "earnings[3].amount", "earnings[4].amount",
                      "total_withholdings", "net_pay"],
    "payslip_b.docx": ["earnings[0].amount", "earnings[2].amount", "total_taxes",
                       "total_deductions", "ytd_gross", "ytd_taxes", "ytd_deductions", "ytd_net",
                       "ytd_employer_contributions"],
    "payslip_c.txt": ["total_withholdings", "net_pay", "ytd_employer_contributions"],
}
# Printed in full in the fixtures: masking must remove every one of them.
RAW_IDS = {
    "payslip_a.pdf": ["84-2917765", "2917765"],
    "payslip_b.docx": ["QQ 12 34 56 C", "41234567", "20-45-77"],
    "payslip_c.txt": ["046 454 286", "046", "454 286"],
    "payroll_summary_b.xlsx": [f"QQ{123456 + 7 * i}{'ABCD'[i % 4]}" for i in range(9)],
    "payroll_summary_c.csv": [f"{40871234 + 977 * i}" for i in (1, 3, 5)],
}


def _blocking(res, blocks, schema) -> set[tuple[str, str]]:
    return {(c.field_name, c.check) for c in verify(res, blocks, schema) if is_blocking(c, schema)}


def _retext(res, blocks: list[dict], name: str, text: str) -> list[dict]:
    (bid,) = res.pointers[name].block_ids
    blocks = [{**b, "text": text} if b["id"] == bid else b for b in blocks]
    res.values[name] = copy_value(res.pointers[name], {b["id"]: b for b in blocks})
    res.normalized.pop(name, None)
    return blocks


def _cite(res, blocks, name: str, other: str) -> None:
    res.pointers[name] = res.pointers[other]
    res.values[name] = copy_value(res.pointers[name], {b["id"]: b for b in blocks})
    res.normalized.pop(name, None)


@pytest.mark.parametrize("path", DOCS, ids=lambda p: p.name)
def test_masked_document_extracts_verifies_and_reconciles(path: Path):
    truth, schema, blocks, res = run(path, masked=True)
    report = cx.compare(truth, pack(res), actual_kind=truth["kind"], tenant="t-oracle")
    assert report["passed"], [r for r in report["fields"] if r["status"] != "OK"]
    for table, rows in truth["tables"].items():
        assert report["summary"]["tables"][table]["extracted"] == len(rows)
    assert _blocking(res, blocks, schema) == set()
    checks = arith(res, blocks, schema)
    assert checks and all(c.passed for c in checks.values()), \
        [(k, c.reason) for k, c in checks.items() if not c.passed]
    assert rules_not_evaluated(res, blocks, schema) == NOT_PRINTED.get(path.name, [])
    # every extracted value keeps its evidence pointer
    assert set(res.values) <= set(res.pointers)


def test_every_payroll_kind_has_fixtures_in_several_formats():
    kinds = {json.loads(p.read_text(encoding="utf-8"))["kind"] for p in FIX.glob("*.expected.json")}
    assert kinds == KINDS
    assert {p.suffix for p in DOCS} == {".pdf", ".docx", ".txt", ".xlsx", ".csv"}


def test_payroll_kinds_are_classifier_candidates_and_pii_kinds():
    from praj.config import get_settings
    from praj.engines.doc_classifier import candidate_kinds
    assert KINDS <= set(candidate_kinds(get_registry(), "t-oracle"))
    assert KINDS <= set(get_settings().pii_default_on_kinds)
    assert all(get_registry().resolve("t", k).pii_structural for k in KINDS)


# ---------- PII ----------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(RAW_IDS))
def test_full_identifiers_never_survive_masking(name: str):
    path = FIX / name
    blocks, _ = parse_document(path.read_bytes(), mime_type=MIME_BY_EXT[path.suffix],
                               filename=path.name)
    raw = " | ".join(b["text"] for b in blocks)
    assert all(i in raw for i in RAW_IDS[name])  # the fixture really prints them
    masked = mask_blocks(blocks)
    for b in masked:
        assert not any(i in b["text"] for i in RAW_IDS[name]), b
    _, _, _, res = run(path, masked=True)
    assert not any(i in str(v) for v in res.values.values() for i in RAW_IDS[name])


def test_identifiers_printed_masked_are_kept_as_printed():
    _, _, _, res = run(FIX / "payslip_a.pdf", masked=True)
    assert (res.normalized["employee_tax_id"], res.normalized["payment_account"]) == (
        "XXX-XX-4821", "****6612")
    _, _, _, res = run(FIX / "payroll_summary_c.csv", masked=True)
    assert res.normalized["employees[0].employee_tax_id"] == "XXX-XX-3071"


@pytest.mark.parametrize(("text", "masked"), [
    ("SSN: 123-45-6789", "SSN: [SSN]"),
    ("Social Security No: 123456789", "Social Security No: [TAX_ID]"),
    ("NI Number: QQ 12 34 56 C  Tax Code: 1257L", "NI Number: [TAX_ID]  Tax Code: 1257L"),
    ("Employer EIN 12-3456789", "Employer EIN [TAX_ID]"),
    ("SIN: 046 454 286", "SIN: [TAX_ID]"),
    ("SSN 123.45.6789", "SSN [TAX_ID]"),
    ("PAN: ABCDE1234F", "PAN: [TAX_ID]"),
    ("Account No: 41234567", "Account No: [BANK_ACCOUNT_NUMBER]"),
    ("Routing Number: 021000021", "Routing Number: [BANK_ACCOUNT_NUMBER]"),
    ("Sort Code: 20-45-77", "Sort Code: [BANK_ACCOUNT_NUMBER]"),
    # kept: already masked, amounts on tax lines, labels without a value
    ("SSN: XXX-XX-4821", "SSN: XXX-XX-4821"),
    ("Account: ****6612", "Account: ****6612"),
    ("Account No: XXXXXX4417", "Account No: XXXXXX4417"),
    ("Social Security 309.85 5,521.81", "Social Security 309.85 5,521.81"),
    ("Employee NI 1142.30", "Employee NI 1142.30"),
    ("Account Name: Kavya Traders", "Account Name: Kavya Traders"),
    ("Frying Pan 28cm", "Frying Pan 28cm"),
])
def test_labelled_identifiers_are_masked(text: str, masked: str):
    assert mask(text) == masked


def test_a_value_split_over_words_or_cells_is_masked_piece_by_piece():
    line = {"id": "l", "kind": "LINE", "text": "Card 4111 1111 1111 1111",
            "children": ["w1", "w2", "w3", "w4", "w5"]}
    words = [{"id": f"w{i}", "kind": "WORD", "text": t, "parent": "l"}
             for i, t in enumerate(["Card", "4111", "1111", "1111", "1111"], start=1)]
    assert [b["text"] for b in mask_blocks([line, *words])][1:] == [
        "Card", *["[CREDIT_DEBIT_NUMBER]"] * 4]
    row = [{"id": "a", "kind": "LINE", "text": "NI Number", "row": 3, "col": 1, "page": 1},
           {"id": "b", "kind": "LINE", "text": "QQ123456C", "row": 3, "col": 2, "page": 1}]
    assert [b["text"] for b in mask_blocks(row)] == ["NI Number", "[TAX_ID]"]
    cell = {"id": "c", "kind": "LINE", "text": "QQ123456C", "row": 9, "col": 3, "page": 1,
            "column": "NI Number"}
    assert mask_blocks([cell])[0]["text"] == "[TAX_ID]"
    # a stock row the card pattern over-matches on its line keeps its cells
    stock = {"id": "s", "kind": "LINE", "text": "ROLL 191 106 6 43 3 263 21.90",
             "children": ["s1", "s2"]}
    cells = [{"id": "s1", "kind": "CELL", "text": "191", "parent": "s"},
             {"id": "s2", "kind": "CELL", "text": "106", "parent": "s"}]
    assert [b["text"] for b in mask_blocks([stock, *cells])][1:] == ["191", "106"]


# ---------- payslip -------------------------------------------------------------------


def test_earnings_must_reconcile_with_gross_pay():
    _, schema, blocks, res = run(FIX / "payslip_a.pdf", masked=True)
    blocks = _retext(res, blocks, "earnings[1].amount", "434.63")  # overtime misread
    assert _blocking(res, blocks, schema) == {
        ("earnings[1].amount", "arithmetic_consistency"),
        ("gross_pay", "arithmetic_consistency")}


def test_net_pay_must_be_gross_less_taxes_and_deductions():
    _, schema, blocks, res = run(FIX / "payslip_c.txt", masked=True)
    blocks = _retext(res, blocks, "net_pay", "2,500.00")
    assert _blocking(res, blocks, schema) == {("net_pay", "arithmetic_consistency")}


def test_employer_contribution_cited_as_a_deduction_blocks():
    _, schema, blocks, res = run(FIX / "payslip_a.pdf", masked=True)
    _cite(res, blocks, "deductions[3].amount", "employer_contributions[0].amount")
    assert ("net_pay", "arithmetic_consistency") in _blocking(res, blocks, schema)
    assert ("total_deductions", "arithmetic_consistency") in _blocking(res, blocks, schema)


def test_ytd_figure_cited_as_current_amount_blocks():
    _, schema, blocks, res = run(FIX / "payslip_a.pdf", masked=True)
    _cite(res, blocks, "taxes[0].amount", "taxes[0].ytd_amount")
    found = _blocking(res, blocks, schema)
    assert ("taxes[0].amount", "column_identity") in found
    assert ("total_taxes", "arithmetic_consistency") in found


def test_current_total_cited_from_the_ytd_column_blocks():
    _, schema, blocks, res = run(FIX / "payslip_c.txt", masked=True)
    _cite(res, blocks, "gross_pay", "ytd_gross")
    assert ("gross_pay", "arithmetic_consistency") in _blocking(res, blocks, schema)


def test_missing_tax_lines_are_not_assumed_zero():
    _, schema, blocks, res = run(FIX / "payslip_a.pdf", masked=True)
    for name in [n for n in res.pointers if n.startswith("taxes[") and n.endswith("].amount")]:
        res.pointers.pop(name)
    skipped = rules_not_evaluated(res, blocks, schema)
    assert {"net_pay", "total_taxes"} <= set(skipped)
    assert not any(c.passed for c in verify(res, blocks, schema)
                   if c.field_name == "net_pay" and c.check == "arithmetic_consistency")


def test_uk_total_deductions_including_tax_reconciles_net_pay():
    _, schema, blocks, res = run(FIX / "payslip_b.docx", masked=True)
    assert arith(res, blocks, schema)["total_withholdings"].passed
    blocks = _retext(res, blocks, "total_withholdings", "1,267.67")  # PAYE left out
    assert _blocking(res, blocks, schema) == {
        ("total_withholdings", "arithmetic_consistency"), ("net_pay", "arithmetic_consistency")}


def test_ytd_net_must_follow_from_ytd_gross():
    _, schema, blocks, res = run(FIX / "payslip_c.txt", masked=True)
    blocks = _retext(res, blocks, "ytd_net", "60,000.00")
    assert _blocking(res, blocks, schema) == {("ytd_net", "arithmetic_consistency")}


# ---------- payroll summary ------------------------------------------------------------


def test_employee_rows_span_both_register_pages():
    truth, _, blocks, res = run(FIX / "payroll_summary_a.pdf", masked=True)
    by_id = {b["id"]: b for b in blocks}
    pages = {by_id[res.pointers[f"employees[{i}].net_pay"].block_ids[0]]["page"]
             for i in range(len(truth["tables"]["employees"]))}
    assert pages == {1, 2}


def test_employee_net_pay_must_follow_from_their_row():
    _, schema, blocks, res = run(FIX / "payroll_summary_a.pdf", masked=True)
    blocks = _retext(res, blocks, "employees[40].net_pay", "1,000.00")
    assert _blocking(res, blocks, schema) == {
        ("employees[40].net_pay", "arithmetic_consistency"),
        ("total_net", "arithmetic_consistency")}


def test_summary_totals_must_match_employee_rows():
    _, schema, blocks, res = run(FIX / "payroll_summary_b.xlsx", masked=True)
    res.pointers.pop("employees[4].gross_pay")
    res.pointers.pop("employees[4].net_pay")  # a whole employee row missed
    found = _blocking(res, blocks, schema)
    assert {("total_gross", "arithmetic_consistency"), ("total_net", "arithmetic_consistency"),
            ("employee_count", "arithmetic_consistency")} <= found


def test_employer_cost_keeps_contributions_separate_from_deductions():
    _, schema, blocks, res = run(FIX / "payroll_summary_c.csv", masked=True)
    assert arith(res, blocks, schema)["total_employer_cost"].passed
    # employer taxes treated as employee deductions
    _cite(res, blocks, "total_deductions", "total_employer_contributions")
    found = _blocking(res, blocks, schema)
    assert ("total_deductions", "arithmetic_consistency") in found
    assert ("total_net", "arithmetic_consistency") in found


def test_register_rows_cited_as_whole_lines_recover_for_free():
    from praj.engines.recovery import RecoveryContext, run_ladder
    from praj.observability import CostLedger
    truth, schema, blocks, res = run(FIX / "payroll_summary_a.pdf", masked=True)
    by_id = {b["id"]: b for b in blocks}
    for name in [n for n in res.pointers if n.startswith("employees[")
                 and n.endswith(("gross_pay", "taxes", "net_pay"))]:
        line = by_id[res.pointers[name].block_ids[0]]["parent"]
        res.pointers[name] = Pointer((line,), None)
        res.values[name] = by_id[line]["text"]
        res.normalized.pop(name, None)
    assert _blocking(res, blocks, schema)
    ctx = RecoveryContext("t-oracle", "doc", schema, blocks, extractor=None,
                          ledger=CostLedger(document_id="doc", tenant_id="t-oracle"),
                          spend_cap_cents=100)
    out = run_ladder(ctx, res, verify(res, blocks, schema))
    assert (out.passed, out.strategy) == (True, "schema_remap")
    report = cx.compare(truth, pack(out.result), actual_kind=truth["kind"], tenant="t-oracle")
    assert report["passed"], [r for r in report["fields"] if r["status"] != "OK"]
