"""Phase 0 (document-type expansion) -- shared, schema-driven foundations.

Every capability is additive and defaulted: the invoice schema, its rules
and its verification results are unchanged (guarded below and by the
regression suites and staging replays).
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from praj.engines.extraction import Pointer, StubExtractor
from praj.engines.normalize import normalize
from praj.engines.recovery import RecoveryContext, run_ladder
from praj.engines.schema_mapping import (
    ADDITIONAL,
    LINE_ITEM,
    classify,
    finalize,
    parse_table_key,
    render_prompt,
    spec_for,
)
from praj.engines.verifier import is_blocking, rules_not_evaluated, verify
from praj.observability import CostLedger
from praj.schemas import ConsistencyRule, FieldSpec, KindSchema, SchemaRegistry, get_registry
from praj.schemas.registry import SchemaExtension

ROOT = Path(__file__).resolve().parents[2]


def _f(name, kind, *, required=False, tier="relaxed", **kw):
    return FieldSpec(name=name, tier=tier, kind=kind, required=required, **kw)


def _schema(rules=(), **kw) -> KindSchema:
    """A neutral test kind with two tables -- not a real document type."""
    return KindSchema(
        kind="sales_summary", version=1, pii_structural=False, category="pos",
        fields={
            "gross_sales": _f("gross_sales", "money"),
            "discounts": _f("discounts", "money"),
            "net_sales": _f("net_sales", "money"),
            "transaction_count": _f("transaction_count", "count"),
        },
        line_item_columns={
            "quantity": _f("quantity", "number"),
            "unit_price": _f("unit_price", "money"),
            "amount": _f("amount", "money"),
        },
        tables={"payments": {
            "method": _f("method", "enum", allowed_values=("Cash", "Card", "Voucher"),
                         aliases=("tender",)),
            "amount": _f("amount", "money", aliases=("total",)),
        }},
        consistency_rules=tuple(rules),
        **kw,
    )


def _lines(*texts: str) -> list[dict]:
    return [{"id": f"L{i}", "page": 1, "bbox": [0, 0, 0, 0], "text": t, "kind": "LINE"}
            for i, t in enumerate(texts, start=1)]


def _final(schema, blocks, cites: dict[str, str]):
    ptrs = {k: Pointer((v,), None) for k, v in cites.items()}
    return finalize(StubExtractor(pointers=ptrs).extract(blocks, kind=schema.kind), schema, blocks)


# ---------- invoice untouched ------------------------------------------------


def test_invoice_schema_identity_and_rules_are_unchanged():
    inv = get_registry().resolve("t-any", "invoice")
    assert inv.schema_id == "invoice:v1" and inv.category == "accounting"
    assert inv.tables == {}
    assert [(r.target, r.operands, r.op, r.scope, r.severity) for r in inv.consistency_rules] == [
        ("subtotal", ("line_items.amount",), "sum", "document", "advisory"),
        ("total_amount", ("subtotal", "tax_amount"), "sum", "document", "advisory"),
    ]
    assert all(not s.allowed_values for s in (*inv.fields.values(), *inv.line_item_columns.values()))


def test_invoice_arithmetic_messages_unchanged():
    inv = get_registry().resolve("t-any", "invoice")
    blocks = _lines("10.00", "2.00", "13.00")
    res = _final(inv, blocks, {"subtotal": "L1", "tax_amount": "L2", "total_amount": "L3"})
    arith = [c for c in verify(res, blocks, inv) if c.check == "arithmetic_consistency"]
    assert [(c.field_name, c.passed, c.reason, c.severity) for c in arith] == [
        ("total_amount", False, "total_amount != sum(subtotal, tax_amount)", "advisory"),
    ]
    assert not any(is_blocking(c, inv) for c in arith)
    assert rules_not_evaluated(res, blocks, inv) == ["subtotal"]  # no line items cited


# ---------- named tables ---------------------------------------------------


def test_declared_table_keys_map_classify_and_resolve_specs():
    s = _schema()
    assert parse_table_key("payments[1].amount", s) == ("payments", 1, "amount")
    assert parse_table_key("Line Items[0].Qty", s) == ("line_items", 0, "qty")
    assert parse_table_key("refunds[0].amount", s) is None  # undeclared table
    assert classify("payments[0].method", s) == LINE_ITEM
    assert classify("refunds[0].amount", s) == ADDITIONAL
    assert spec_for("payments[0].method", s).kind == "enum"
    blocks = _lines("Card", "$40.00", "Store 12")
    res = _final(s, blocks, {"payments[0].tender": "L1", "payments[0].total": "L2",
                             "refunds[0].amount": "L3"})
    assert set(res.pointers) == {"payments[0].method", "payments[0].amount", "refunds_0_amount"}
    assert res.field_classes["refunds_0_amount"] == ADDITIONAL  # captured, not discarded
    prompt = render_prompt(blocks, s)
    assert 'Table payments: one entry per row, keys "payments[<row index from 0>].<column>"' in prompt
    assert "method (enum, one of: Cash / Card / Voucher)" in prompt


def test_invalid_table_cell_blocks_and_allowed_values_canonicalize():
    s = _schema()
    blocks = _lines("CARD", "Crypto", "$5.00")
    res = _final(s, blocks, {"payments[0].method": "L1", "payments[1].method": "L2",
                             "payments[1].amount": "L3"})
    assert res.normalized["payments[0].method"] == "Card"
    bad = [c for c in verify(res, blocks, s) if is_blocking(c, s)]
    assert [(c.field_name, c.check, c.reason) for c in bad] == [
        ("payments[1].method", "value_format", "enum: not_an_allowed_value"),
    ]


def test_tenant_extension_adds_table_columns_only_for_that_tenant():
    reg = SchemaRegistry()
    reg.register("__default__", _schema())
    reg.register_extension("t-a", SchemaExtension(kind="sales_summary", version=2, tables={
        "payments": {"card_type": _f("card_type", "free_text")},
        "drawers": {"float": _f("float", "money")},
    }))
    a, b = reg.resolve("t-a", "sales_summary"), reg.resolve("t-b", "sales_summary")
    assert set(a.tables["payments"]) == {"method", "amount", "card_type"} and "drawers" in a.tables
    assert set(b.tables["payments"]) == {"method", "amount"} and "drawers" not in b.tables


# ---------- arithmetic engine ----------------------------------------------


def test_signed_document_rule_passes_and_blocking_mismatch_blocks():
    s = _schema([ConsistencyRule("net_sales", ("gross_sales", "-discounts"), severity="blocking")])
    cites = {"gross_sales": "L1", "discounts": "L2", "net_sales": "L3"}
    good_blocks = _lines("1,000.00", "50.00", "950.00")
    checks = verify(_final(s, good_blocks, cites), good_blocks, s)
    assert [c.passed for c in checks if c.check == "arithmetic_consistency"] == [True]
    wrong_blocks = _lines("1,000.00", "50.00", "1,050.00")
    fails = [c for c in verify(_final(s, wrong_blocks, cites), wrong_blocks, s) if is_blocking(c, s)]
    assert [(c.field_name, c.reason) for c in fails] == [
        ("net_sales", "net_sales != sum(gross_sales, -discounts)")]


def test_absent_operand_is_not_evaluated_and_unusable_operand_fails():
    s = _schema([ConsistencyRule("net_sales", ("gross_sales", "-discounts"), severity="blocking")])
    blocks = _lines("1,000.00", "950.00", "n/a")
    absent = _final(s, blocks, {"gross_sales": "L1", "net_sales": "L2"})
    assert not [c for c in verify(absent, blocks, s) if c.check == "arithmetic_consistency"]
    assert rules_not_evaluated(absent, blocks, s) == ["net_sales"]
    unusable = _final(s, blocks, {"gross_sales": "L1", "net_sales": "L2", "discounts": "L3"})
    arith = [c for c in verify(unusable, blocks, s) if c.check == "arithmetic_consistency"]
    assert [(c.passed, c.reason) for c in arith] == [(False, "unverifiable: -discounts has no valid amount")]
    assert is_blocking(arith[0], s)


def test_row_rule_product_checks_every_row_and_skips_incomplete_rows():
    rule = ConsistencyRule("amount", ("quantity", "unit_price"), op="product", scope="row",
                           severity="blocking")
    s = _schema([rule])
    blocks = _lines("2", "$3.00", "$6.00", "4", "$2.50", "$9.00", "$1.00")
    res = _final(s, blocks, {
        "line_items[0].quantity": "L1", "line_items[0].unit_price": "L2", "line_items[0].amount": "L3",
        "line_items[1].quantity": "L4", "line_items[1].unit_price": "L5", "line_items[1].amount": "L6",
        "line_items[2].amount": "L7",  # no quantity / price: not evaluated, not passed
    })
    arith = {c.field_name: (c.passed, c.reason) for c in verify(res, blocks, s)
             if c.check == "arithmetic_consistency"}
    assert arith == {
        "line_items[0].amount": (True, ""),
        "line_items[1].amount": (False, "amount != product(quantity, unit_price)"),
    }
    assert rules_not_evaluated(res, blocks, s) == ["line_items[2].amount"]


def test_table_column_sum_over_named_table():
    s = _schema([ConsistencyRule("net_sales", ("payments.amount",))])
    blocks = _lines("$30.00", "$20.00", "$50.00")
    res = _final(s, blocks, {"payments[0].amount": "L1", "payments[1].amount": "L2", "net_sales": "L3"})
    assert [(c.passed, c.severity) for c in verify(res, blocks, s)
            if c.check == "arithmetic_consistency"] == [(True, "advisory")]


# ---------- normalizers ----------------------------------------------------


@pytest.mark.parametrize(("kind", "text", "ok", "value"), [
    ("percent", "7.25%", True, "7.25"), ("percent", "7.25 %", True, "7.25"),
    ("percent", "12 percent", True, "12"), ("percent", "abc%", False, None),
    ("count", "1,204", True, "1204"), ("count", "3", True, "3"),
    ("count", "2.5", False, None), ("count", "-4", False, None), ("count", "ten", False, None),
])
def test_percent_and_count(kind, text, ok, value):
    n = normalize(kind, text)
    assert (n.ok, n.value) == (ok, value)


def test_existing_kinds_ignore_empty_allowed_values():
    assert normalize("money", "$1,234.50").value == "1234.50"
    assert normalize("date", "2026-12-01", allowed=()).value == "2026-12-01"


# ---------- recovery on a named table ---------------------------------------


class _NoModel:
    def extract(self, *a, **k):
        raise AssertionError("model must not be called")


def test_schema_remap_narrows_a_named_table_row_to_its_header_cell():
    from praj.engines.native_formats import parse_document

    text = "Tender | Total\nCard | $40.00\nCash | $10.00\n"
    blocks = parse_document(text.encode(), mime_type="text/plain", filename="x.txt")[0]
    row = next(b for b in blocks if b.get("cells") and b["text"].startswith("Card"))
    s = _schema()
    res = _final(s, blocks, {"payments[0].amount": row["id"], "payments[0].method": row["id"]})
    out = run_ladder(RecoveryContext("t", "d", s, blocks, _NoModel(),
                                     CostLedger("d", "t", attempt_no=1), 100),
                     res, verify(res, blocks, s))
    assert out.passed and out.strategy == "schema_remap"
    assert out.result.normalized["payments[0].amount"] == "40.00"
    assert out.result.normalized["payments[0].method"] == "Card"


# ---------- evidence meta ----------------------------------------------------


def test_export_meta_reports_kind_category_and_validation(session):
    from praj.data.models import Document
    from praj.data.repositories import DocumentRepo
    from praj.workflow.stage_dispatcher import dispatch, register_stage
    from praj.workflow.stages import export_evidence
    from praj.workflow.stages._checkpoint import InMemoryCheckpointStore, checkpoint_uri

    register_stage("export_evidence", export_evidence._handler)
    DocumentRepo(session).add(Document(id="d-1", tenant_id="t1", file_hash="h", source_uri="s",
                                       mime_type="application/pdf", schema_version=1,
                                       kind="invoice", status="done"))
    store = InMemoryCheckpointStore()
    store.put(checkpoint_uri("b", "t1", "d-1", "recover"),
              {"values": {"invoice_number": "INV-1"}, "strategy": "schema_remap",
               "pointers": {"invoice_number": {"block_ids": ["b1"], "join": None}},
               "schema_id": "invoice:v1"}, tenant_id="t1")
    store.put(checkpoint_uri("b", "t1", "d-1", "verify"),
              {"checks": [{"field": "total_amount", "check": "arithmetic_consistency",
                           "passed": False, "severity": "advisory"},
                          {"field": "invoice_number", "check": "evidence_present",
                           "passed": True, "severity": "blocking"}],
               "not_evaluated": ["subtotal"]}, tenant_id="t1")
    dispatch("export_evidence", {"document_id": "d-1", "tenant_id": "t1", "schema_version": 1,
                                 "kind": "invoice", "attempt_no": 1},
             deps={"session": session, "checkpoint_store": store, "ingest_bucket": "b"})
    meta = store.get(checkpoint_uri("b", "t1", "d-1", "export_evidence"))["meta"]
    assert meta == {
        "kind": "invoice", "schema_id": "invoice:v1", "category": "accounting",
        "validation": {"status": "recovered", "recovery_strategy": "schema_remap",
                       "advisory_failures": [{"field": "total_amount",
                                              "check": "arithmetic_consistency"}],
                       "rules_not_evaluated": ["subtotal"]},
    }


# ---------- compare script --------------------------------------------------


def test_compare_extraction_scores_named_tables(monkeypatch):
    spec = importlib.util.spec_from_file_location("cx", ROOT / "scripts" / "compare_extraction.py")
    cx = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cx)
    reg = SchemaRegistry()
    reg.register("__default__", _schema())
    monkeypatch.setattr(cx, "get_registry", lambda: reg)
    expected = {"kind": "sales_summary", "fields": {"transaction_count": "12"},
                "tables": {"payments": [{"method": "Card", "amount": "40.00"}]}}
    ptr = {"block_ids": ["L1"], "join": None}
    pack = {"values": {"transaction_count": "12", "payments[0].method": "CARD",
                       "payments[0].amount": "$40.00"},
            "normalized": {"transaction_count": "12", "payments[0].method": "Card",
                           "payments[0].amount": "40.00"},
            "pointers": {"transaction_count": ptr, "payments[0].method": ptr, "payments[0].amount": ptr}}
    r = cx.compare(expected, pack, actual_kind="sales_summary", tenant="__default__")
    assert r["passed"] and r["summary"]["ok"] == 3
    assert r["summary"]["tables"] == {"payments": {"expected": 1, "extracted": 1}}
