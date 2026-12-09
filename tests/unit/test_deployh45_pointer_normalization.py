"""Structural pointer normalization before strict validation.

Staging (2026-12-06, after the currency prompt change): 5/5 runs failed with
``ValidationFailed: currency: single-block pointer must have join=None`` --
one field's harmless join value rejected the whole document on every attempt.
Unambiguous slips are repaired; ambiguous ones drop only that field; unknown
block ids still fail the response (grounding is not weakened).
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from praj.engines.bedrock_extractor import BedrockExtractor, _normalize_pointer
from praj.engines.parsing import PdfPlumberProvider
from praj.engines.verifier import is_blocking, verify
from praj.errors import ValidationFailed
from praj.schemas import SchemaRegistry
from praj.schemas.registry import _install_defaults

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


class _Fake:
    def __init__(self, resp: dict[str, Any]):
        self.resp, self.calls = resp, 0

    def converse(self, **kwargs):
        self.calls += 1
        return {"output": {"message": {"content": [{"text": json.dumps(self.resp)}]}},
                "usage": {"inputTokens": 1, "outputTokens": 1}}


def _schema(kind="invoice"):
    reg = SchemaRegistry()
    _install_defaults(reg)
    return reg.resolve("t1", kind)


@pytest.fixture(scope="module")
def blocks():
    return PdfPlumberProvider().parse((FIXTURES / "e2e_invoice_a.pdf").read_bytes(), mime_type="application/pdf")


def _id(blocks, text, kind="WORD"):
    return next(b["id"] for b in blocks if b.get("text") == text and b.get("kind") == kind)


def _base(blocks):
    return {
        "invoice_number": {"block_ids": [_id(blocks, "INV-E2E-001")], "join": None},
        "invoice_date": {"block_ids": [_id(blocks, "2026-12-01")], "join": None},
        "vendor_name": {"block_ids": [_id(blocks, "Acme Widgets LLC", "LINE")], "join": None},
        "total_amount": {"block_ids": [_id(blocks, "$536.25")], "join": None},
    }


def _extract(blocks, pointers, kind="invoice", additional=None):
    fake = _Fake({"pointers": pointers, "additional": additional or {}})
    return BedrockExtractor(client=fake, schema=_schema(kind)).extract(blocks, kind=kind), fake


# ---------- the staging failure ------------------------------------------------


@pytest.mark.parametrize("join", ["concat_none", "concat_whitespace", "sum", "pick_first", "CONCAT_NONE", "bogus"])
def test_single_block_pointer_with_any_join_is_normalized_not_fatal(blocks, join):
    usd = _id(blocks, "$15.00")
    result, fake = _extract(blocks, _base(blocks) | {"currency": {"block_ids": [usd], "join": join}})
    assert fake.calls == 1
    assert result.pointers["currency"].join is None
    assert result.values["currency"] == "$15.00"          # verbatim literal, evidence kept
    assert result.normalized["currency"] is None           # still not a currency (previous fix intact)
    assert result.values["total_amount"] == "$536.25"


# ---------- unit: every structural case ------------------------------------------


@pytest.mark.parametrize(
    "entry,expected",
    [
        ({"block_ids": ["b1"], "join": None}, ({"block_ids": ["b1"], "join": None}, "")),
        ({"block_ids": ["b1"]}, ({"block_ids": ["b1"], "join": None}, "")),                 # join missing
        ({"block_ids": " b1 ", "join": "null"}, ({"block_ids": ["b1"], "join": None}, "")),  # bare id + "null"
        ({"block_ids": ["b1", "b2"], "join": " Concat_Whitespace "},
         ({"block_ids": ["b1", "b2"], "join": "concat_whitespace"}, "")),
        ({"block_ids": ["b1", "b2"], "join": None}, (None, "ambiguous_join")),   # would keep only b1
        ({"block_ids": ["b1", "b2"], "join": "none"}, (None, "ambiguous_join")),
        ({"block_ids": ["b1", "b2"], "join": "merge"}, (None, "ambiguous_join")),
        ({"block_ids": ["b1"], "join": 3}, (None, "invalid_join")),
        ({"block_ids": ["b1"], "join": ["sum"]}, (None, "invalid_join")),
        ({"block_ids": [], "join": None}, (None, "uncited")),
        ({"block_ids": None}, (None, "uncited")),
        ({"join": "sum"}, (None, "uncited")),
        ({"block_ids": ["b1", ""], "join": "concat_whitespace"}, (None, "uncited")),
        ({"block_ids": [{"id": "b1"}]}, (None, "uncited")),
        ([], (None, "malformed")),
        ("b1", (None, "malformed")),
    ],
)
def test_normalize_pointer_cases(entry, expected):
    assert _normalize_pointer(entry) == expected


# ---------- per-field rejection, recovery routing, grounding -------------------


def test_ambiguous_optional_field_is_dropped_alone(blocks):
    addr = [_id(blocks, "123 Main St", "LINE"), _id(blocks, "Springfield, IL 62701", "LINE")]
    result, fake = _extract(blocks, _base(blocks), additional={
        "vendor_address": {"block_ids": addr, "join": None},        # ambiguous -> dropped
        "tax_rate": {"block_ids": [_id(blocks, "(7.25%):")], "join": "sum"},  # single -> repaired
    })
    assert fake.calls == 1
    assert "vendor_address" not in result.values               # never truncated to "123 Main St"
    assert result.values["tax_rate"] == "(7.25%):"
    assert result.values["invoice_number"] == "INV-E2E-001"


def test_valid_multi_block_join_is_preserved(blocks):
    addr = [_id(blocks, "123 Main St", "LINE"), _id(blocks, "Springfield, IL 62701", "LINE")]
    result, _ = _extract(blocks, _base(blocks) | {"vendor_address": {"block_ids": addr, "join": "concat_whitespace"}})
    assert result.values["vendor_address"] == "123 Main St Springfield, IL 62701"


def test_malformed_required_field_routes_to_review_not_document_failure(blocks):
    p = _base(blocks) | {"total_amount": {"block_ids": [_id(blocks, "$536.25"), _id(blocks, "$500.00")], "join": None}}
    result, fake = _extract(blocks, p)
    assert fake.calls == 1 and "total_amount" not in result.values
    schema = _schema()
    blocking = {(c.field_name, c.check) for c in verify(result, blocks, schema) if is_blocking(c, schema)}
    assert ("total_amount", "evidence_present") in blocking   # -> EvidenceMismatch -> recovery / review


def test_unknown_block_id_still_fails_whole_response(blocks):
    with pytest.raises(ValidationFailed):
        _extract(blocks, _base(blocks) | {"currency": {"block_ids": ["NOT-A-BLOCK"], "join": "concat_none"}})


def test_previous_label_fix_is_intact_with_repaired_join(blocks):
    bill = _id(blocks, "Bill To: Beta Corp", "LINE")
    result, _ = _extract(blocks, _base(blocks) | {"customer_name": {"block_ids": [bill], "join": "concat_whitespace"}})
    assert result.values["customer_name"] == "Bill To: Beta Corp"
    assert result.normalized["customer_name"] == "Beta Corp"


@pytest.mark.parametrize("kind,field", [("receipt", "merchant_name"), ("purchase_order", "buyer_name")])
def test_generic_across_kinds(blocks, kind, field):
    acme = _id(blocks, "Acme Widgets LLC", "LINE")
    result, fake = _extract(blocks, {field: {"block_ids": acme, "join": "pick_first"}}, kind=kind)
    assert fake.calls == 1 and result.values[field] == "Acme Widgets LLC"
