"""Label/value separation and currency semantics.

Staging E2E (2026-12-06), e2e_invoice_a digital + scanned:
1. customer_name = "Bill To: Beta Corp" in 6/6 runs: label and value share one
   OCR line; render_blocks exposes word ids only for lines with digits, so the
   model cites the whole line and free_text normalization kept the label.
2. currency = "$15.00" in 2/6 runs: currency was an untyped "enum", so any
   literal -- even an amount -- was accepted.
The literal stays verbatim (grounding); only the normalized value changes.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from praj.engines.bedrock_extractor import BedrockExtractor
from praj.engines.normalize import normalize, normalize_currency, strip_label
from praj.engines.parsing import PdfPlumberProvider
from praj.engines.recovery import narrow_free
from praj.engines.schema_mapping import value_labels
from praj.engines.verifier import is_blocking, verify
from praj.schemas import SchemaRegistry
from praj.schemas.registry import _install_defaults

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def _registry():
    reg = SchemaRegistry()
    _install_defaults(reg)
    return reg


def _invoice():
    return _registry().resolve("t1", "invoice")


class _Fake:
    def __init__(self, resp: dict[str, Any]):
        self.resp = resp

    def converse(self, **kwargs):
        return {"output": {"message": {"content": [{"text": json.dumps(self.resp)}]}},
                "usage": {"inputTokens": 1, "outputTokens": 1}}


def _lines(*texts):
    return [{"id": f"L{i}", "page": 1, "text": t, "kind": "LINE", "bbox": [0, 0, 0, 0]}
            for i, t in enumerate(texts, start=1)]


def _ptr(bid):
    return {"block_ids": [bid], "join": None}


def _checks(result, blocks, schema, field):
    return {c.check: c.passed for c in verify(result, blocks, schema) if c.field_name == field}


# ---------- 1. label/value separation --------------------------------------


def test_staging_customer_name_line_normalizes_without_label_and_keeps_evidence():
    blocks = PdfPlumberProvider().parse((FIXTURES / "e2e_invoice_a.pdf").read_bytes(), mime_type="application/pdf")
    bill = next(b["id"] for b in blocks if b["text"] == "Bill To: Beta Corp" and b["kind"] == "LINE")
    schema = _invoice()
    result = BedrockExtractor(client=_Fake({"pointers": {"customer_name": _ptr(bill)}}), schema=schema).extract(
        blocks, kind="invoice")
    assert result.values["customer_name"] == "Bill To: Beta Corp"      # verbatim literal (evidence)
    assert result.pointers["customer_name"].block_ids == (bill,)         # traceability unchanged
    assert result.normalized["customer_name"] == "Beta Corp"             # canonical value
    checks = _checks(result, blocks, schema, "customer_name")
    assert checks.get("normalization", True) and checks["evidence_present"] and checks["label_proximity"]


@pytest.mark.parametrize(
    "field,literal,want",
    [
        ("customer_name", "Bill To: Beta Corp", "Beta Corp"),
        ("customer_name", "BILLED TO : Delta Industries", "Delta Industries"),
        ("customer_name", "Customer Name: Acme Retail", "Acme Retail"),   # field name as label
        ("customer_name", "Sold to：Kaito KK", "Kaito KK"),               # full-width colon
        ("customer_name", "Beta Corp", "Beta Corp"),                     # value-only block
        ("customer_name", "Customer Care Ltd", "Customer Care Ltd"),     # label word, no delimiter
        ("customer_name", "Ship To: Beta Corp", "Ship To: Beta Corp"),   # not this field's label
        ("invoice_number", "Invoice #: INV-E2E-001", "INV-E2E-001"),
        ("invoice_number", "Invoice # INV-7", "INV-7"),                  # punctuated label
        ("invoice_number", "Invoice No. 4471", "4471"),
        # money/date keep failing so recovery narrows the citation to the value word
        ("due_date", "Due Date: 2026-12-31", None),
        ("total_amount", "Total Due: $536.25", None),
        ("vendor_name", "Vendor:", "Vendor:"),                           # nothing after label
    ],
)
def test_label_separation_across_layouts(field, literal, want):
    spec = _invoice().fields[field]
    assert normalize(spec.kind, literal, labels=value_labels(spec)).value == want


def test_label_separation_is_generic_for_every_registered_kind():
    reg = _registry()
    for kind in reg.kinds("__default__"):
        schema = reg.resolve("t1", kind)
        for name, spec in schema.fields.items():
            if spec.kind not in ("free_text", "identifier"):
                continue
            for label in spec.neighbour_labels:
                lit = f"{label.title()}: Value-42 Ltd"
                got = normalize(spec.kind, lit, labels=value_labels(spec)).value
                assert got == "Value-42 Ltd", (kind, name, label, got)


def test_strip_label_without_labels_is_identity():
    assert strip_label("Bill To: Beta Corp", ()) == "Bill To: Beta Corp"
    assert normalize("free_text", "Bill To: Beta Corp").value == "Bill To: Beta Corp"


# ---------- 2. currency semantics -------------------------------------------


@pytest.mark.parametrize(
    "literal,value,reason",
    [
        ("USD", "USD", ""),
        ("Currency: EUR", None, "not_a_currency"),  # label handled by normalize(labels=...)
        ("€", "EUR", ""),
        ("US$", "USD", ""),
        ("USD ($)", "USD", ""),
        ("INR (₹)", "INR", ""),
        ("$15.00", None, "amount_not_currency"),    # the staging defect
        ("€15.00", None, "amount_not_currency"),
        ("$", None, "ambiguous_currency_symbol"),   # never guessed as USD
        ("¥", None, "ambiguous_currency_symbol"),
        ("Rs.", None, "ambiguous_currency_symbol"),
        ("USD / EUR", None, "conflicting_currencies"),
        ("all", None, "not_a_currency"),            # lower-case word, not ISO ALL
        ("Widget Model A", None, "not_a_currency"),
    ],
)
def test_normalize_currency(literal, value, reason):
    n = normalize_currency(literal)
    assert (n.value, n.reason) == (value, reason)


def test_currency_label_is_separated_before_validation():
    spec = _invoice().fields["currency"]
    assert spec.kind == "currency"
    assert normalize(spec.kind, "Currency: EUR", labels=value_labels(spec)).value == "EUR"
    assert normalize(spec.kind, "Currency Code: usd ", labels=value_labels(spec)).ok is False


def test_amount_cited_as_currency_is_rejected_traceable_and_withdrawn():
    blocks = _lines("INVOICE", "Acme Widgets LLC", "Widget Model A", "$15.00", "Total Due:", "$15.00")
    schema = _invoice()
    resp = {"pointers": {"vendor_name": _ptr("L2"), "currency": _ptr("L4")}}
    result = BedrockExtractor(client=_Fake(resp), schema=schema).extract(blocks, kind="invoice")
    assert result.values["currency"] == "$15.00"          # evidence of what was cited is kept
    assert result.normalized["currency"] is None           # canonical currency is NOT an amount
    cur = [c for c in verify(result, blocks, schema) if c.field_name == "currency"]
    fmt = next(c for c in cur if c.check == "value_format")
    assert not fmt.passed and fmt.reason == "currency: amount_not_currency"
    # Phase 4: a present, unreadable value blocks; nothing labels "$15.00" a
    # currency, so the free narrowing withdraws the optional field instead
    assert any(is_blocking(c, schema) for c in cur)
    out = narrow_free(result, schema, blocks)
    assert "currency" not in out.pointers
    assert not any(c.field_name == "currency" and is_blocking(c, schema)
                   for c in verify(out, blocks, schema))


def test_standalone_currency_code_is_accepted_end_to_end():
    blocks = _lines("INVOICE", "Acme Widgets LLC", "Currency: EUR", "Total:", "€1.200,50")
    schema = _invoice()
    resp = {"pointers": {"vendor_name": _ptr("L2"), "currency": _ptr("L3"), "total_amount": _ptr("L5")}}
    result = BedrockExtractor(client=_Fake(resp), schema=schema).extract(blocks, kind="invoice")
    assert result.normalized["currency"] == "EUR"
    assert result.normalized["total_amount"] == "1200.50"
    assert all(c.passed for c in verify(result, blocks, schema) if c.field_name == "currency")


def test_prompt_tells_the_model_what_currency_evidence_is():
    from praj.engines.schema_mapping import render_prompt
    prompt = render_prompt(_lines("x"), _invoice())
    assert "currency (currency, optional)" in prompt and "never an amount" in prompt
