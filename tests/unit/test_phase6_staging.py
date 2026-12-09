"""Phase 6 staging E2E follow-up (2026-12-09): replay of the real payslip_b
checkpoints in tests/fixtures/staging/phase6_payslip_b.

Root cause: the payslip's payment_method was a free_text field, so the
whole cited sentence "Paid by BACS to account [BANK_ACCOUNT_NUMBER], sort
code [BANK_ACCOUNT_NUMBER]" verified as its value and was never narrowed.
It is now an enum over printed payment methods; free narrowing cites the
word run naming the one method on the line, and anything else blocks.
"""
from __future__ import annotations

import json

import pytest

from praj.engines.normalize import normalize
from praj.engines.recovery import RecoveryContext, _schema_remap, run_ladder
from praj.engines.schema_mapping import finalize, result_from_checkpoint
from praj.engines.verifier import is_blocking, verify
from praj.observability import CostLedger
from praj.schemas import get_registry
from tests.unit.doc_oracle import ROOT, cx, pack

STAGED = ROOT / "tests" / "fixtures" / "staging" / "phase6_payslip_b"
FIX = ROOT / "tests" / "fixtures" / "phase6"


def _staged():
    blocks = json.loads((STAGED / "parse.json").read_text(encoding="utf-8-sig"))["blocks"]
    schema = get_registry().resolve("t-alpha", "payslip")
    res = finalize(result_from_checkpoint(json.loads(
        (STAGED / "extract.json").read_text(encoding="utf-8-sig"))), schema, blocks)
    return blocks, schema, res


def _ctx(schema, blocks):
    return RecoveryContext("t-alpha", "d", schema, list(blocks), extractor=None,  # type: ignore[arg-type]
                           ledger=CostLedger(document_id="d", tenant_id="t-alpha"),
                           spend_cap_cents=0)


def test_staging_payslip_b_payment_method_is_the_printed_method_word():
    blocks, schema, res = _staged()
    assert res.pointers["payment_method"].block_ids == ("b43",)  # the whole sentence
    out = run_ladder(_ctx(schema, blocks), res, verify(res, blocks, schema))
    assert out.passed and not out.needs_human
    assert out.result.pointers["payment_method"].block_ids == ("b43.w3",)
    assert out.result.values["payment_method"] == "BACS"
    # the masked account sentence stays only in the model's own additional field
    assert out.result.field_classes["payment_method_detail"] == "additional"
    truth = json.loads((FIX / "payslip_b.expected.json").read_text(encoding="utf-8"))
    s = cx.compare(truth, pack(out.result), actual_kind="payslip", tenant="t-alpha")["summary"]
    assert s["ok"] == s["fields_expected"] == 34


def _sentence(line: str):
    """payslip_b with its payment line replaced by ``line``."""
    words = line.split()
    blocks, schema, res = _staged()
    kids = [f"b43.w{i}" for i in range(1, len(words) + 1)]
    out = [dict(b) for b in blocks if not b["id"].startswith("b43.w")]
    for b in out:
        if b["id"] == "b43":
            b.update(text=" ".join(words), children=kids)
    out += [{"id": k, "page": 1, "kind": "WORD", "text": w} for k, w in zip(kids, words)]
    res = finalize(res, schema, out)
    return out, schema, _schema_remap(_ctx(schema, out), res) or res


@pytest.mark.parametrize(("words", "want", "cited"), [
    ("Paid by BACS to account 12345678", "BACS", 1),
    ("Paid by ACH to account ending 6789", "ACH", 1),
    ("Net pay paid by direct deposit to your account", "Direct Deposit", 2),
])
def test_a_payment_method_inside_a_sentence_is_narrowed_to_its_words(words, want, cited):
    blocks, schema, out = _sentence(words)
    assert out.normalized["payment_method"] == want
    assert len(out.pointers["payment_method"].block_ids) == cited
    assert not any(c.field_name == "payment_method" and not c.passed
                   for c in verify(out, blocks, schema))


@pytest.mark.parametrize("words", [
    "Paid by BACS or Cheque",  # two methods: ambiguous
    "Paid by carrier pigeon",  # no known method
])
def test_an_ambiguous_or_unknown_payment_method_blocks(words):
    blocks, schema, out = _sentence(words)
    assert out.pointers["payment_method"].block_ids == ("b43",)
    assert any(c.field_name == "payment_method" and is_blocking(c, schema)
               for c in verify(out, blocks, schema))


def test_a_labelled_payment_method_needs_no_narrowing():
    spec = get_registry().resolve("t-alpha", "payslip").fields["payment_method"]
    n = normalize(spec.kind, "Payment Method: Direct Deposit", labels=spec.neighbour_labels,
                  allowed=spec.allowed_values)
    assert n.ok and n.value == "Direct Deposit"
