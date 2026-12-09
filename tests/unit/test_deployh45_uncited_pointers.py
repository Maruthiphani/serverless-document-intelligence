"""Uncited model pointers are treated as absent, not fatal.

Staging regression (2026-12-06): Bedrock returned ``currency`` with
``block_ids: null`` for e2e_invoice_a.pdf (the document shows only "$"), and
strict validation rejected the whole extraction on both attempts. An uncited
field is not on the document: drop it, never invent a value, and let the
verifier route a missing REQUIRED field to review.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from praj.engines.bedrock_extractor import BedrockExtractor
from praj.engines.parsing import PdfPlumberProvider
from praj.engines.verifier import is_blocking, verify
from praj.errors import ValidationFailed
from praj.schemas import SchemaRegistry
from praj.schemas.registry import _install_defaults

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


class _FakeBedrock:
    def __init__(self, *responses: dict[str, Any]):
        self.responses = list(responses)
        self.calls = 0

    def converse(self, **kwargs):
        resp = self.responses[min(self.calls, len(self.responses) - 1)]
        self.calls += 1
        return {
            "output": {"message": {"content": [{"text": json.dumps(resp)}]}},
            "usage": {"inputTokens": 1, "outputTokens": 1},
        }


def _schema(kind):
    reg = SchemaRegistry()
    _install_defaults(reg)
    return reg.resolve("t1", kind)


def _blocks():
    return PdfPlumberProvider().parse((FIXTURES / "e2e_invoice_a.pdf").read_bytes(), mime_type="application/pdf")


def _id(blocks, text, kind="WORD"):
    return next(b["id"] for b in blocks if b.get("text") == text and b.get("kind") == kind)


def _valid_invoice_pointers(blocks):
    return {
        "invoice_number": {"block_ids": [_id(blocks, "INV-E2E-001")], "join": None},
        "invoice_date": {"block_ids": [_id(blocks, "2026-12-01")], "join": None},
        "vendor_name": {"block_ids": [_id(blocks, "Acme Widgets LLC", "LINE")], "join": None},
        "total_amount": {"block_ids": [_id(blocks, "$536.25")], "join": None},
    }


def _run(response, kind="invoice", blocks=None):
    blocks = blocks or _blocks()
    fake = _FakeBedrock(response)
    result = BedrockExtractor(client=fake, schema=_schema(kind)).extract(blocks, kind=kind)
    return result, fake, blocks


@pytest.mark.parametrize(
    "uncited",
    [
        {"block_ids": None, "join": None},       # the staging failure
        {"join": None},                          # block_ids key missing
        {"block_ids": [], "join": None},         # empty list
        {"block_ids": [None], "join": None},     # null id inside the list
        {"block_ids": ["  "], "join": None},     # blank id
        {"block_ids": 7, "join": None},          # not a list / string
        {"block_ids": [7], "join": None},        # non-string id
        None,                                    # whole entry null
        "L1",                                    # entry is not an object
    ],
)
def test_uncited_optional_field_is_dropped_and_extraction_succeeds_first_try(uncited):
    blocks = _blocks()
    pointers = _valid_invoice_pointers(blocks) | {"currency": uncited}
    result, fake, _ = _run({"pointers": pointers, "additional": {"note": uncited}}, blocks=blocks)
    assert fake.calls == 1  # no wasted retry
    assert "currency" not in result.pointers and "currency" not in result.values
    assert "note" not in result.pointers
    assert result.values["total_amount"] == "$536.25"
    assert result.normalized["total_amount"] == "536.25"


def test_partially_null_multi_block_citation_drops_whole_field_not_part_of_it():
    blocks = _blocks()
    pointers = _valid_invoice_pointers(blocks) | {
        "vendor_address": {"block_ids": [_id(blocks, "123 Main St", "LINE"), None], "join": "concat_whitespace"},
    }
    result, _, _ = _run({"pointers": pointers}, blocks=blocks)
    assert "vendor_address" not in result.values  # never a truncated "123 Main St"


def test_valid_citations_are_untouched():
    blocks = _blocks()
    result, _, _ = _run({"pointers": _valid_invoice_pointers(blocks)}, blocks=blocks)
    assert set(_valid_invoice_pointers(blocks)) <= set(result.pointers)
    assert result.values["vendor_name"] == "Acme Widgets LLC"


def test_uncited_required_field_is_absent_and_blocks_for_review():
    blocks = _blocks()
    pointers = _valid_invoice_pointers(blocks) | {"total_amount": {"block_ids": None, "join": None}}
    result, _, _ = _run({"pointers": pointers}, blocks=blocks)
    assert "total_amount" not in result.values  # not fabricated
    schema = _schema("invoice")
    blocking = {(c.field_name, c.check) for c in verify(result, blocks, schema) if is_blocking(c, schema)}
    assert ("total_amount", "evidence_present") in blocking  # -> EvidenceMismatch -> review


def test_null_pointers_and_additional_objects_mean_nothing_extracted():
    result, _, blocks = _run({"pointers": None, "additional": None})
    assert result.values == {}
    schema = _schema("invoice")
    assert any(is_blocking(c, schema) for c in verify(result, blocks, schema))


@pytest.mark.parametrize("kind,field", [("receipt", "merchant_name"), ("purchase_order", "buyer_name")])
def test_generic_across_document_kinds(kind, field):
    blocks = _blocks()
    acme = _id(blocks, "Acme Widgets LLC", "LINE")
    resp = {"pointers": {field: {"block_ids": [acme], "join": None}, "currency": {"block_ids": None}}}
    result, fake, _ = _run(resp, kind=kind, blocks=blocks)
    assert fake.calls == 1
    assert result.values[field] == "Acme Widgets LLC"
    assert "currency" not in result.values


def test_hallucinated_block_ids_still_fail_validation():
    blocks = _blocks()
    pointers = _valid_invoice_pointers(blocks) | {"subtotal": {"block_ids": ["NOT-A-BLOCK"], "join": None}}
    with pytest.raises(ValidationFailed):
        _run({"pointers": pointers}, blocks=blocks)
