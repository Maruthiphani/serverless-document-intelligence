"""Phase 3 prerequisite: B3 ``allowed_joins`` enforcement.

A field's ``allowed_joins`` names the joins its evidence may use. Printed
totals on reports and statements allow only ``concat_none``: a total cited
as ``join="sum"`` of other cells is a value the model computed, and checking
it against the same cells would pass by construction. The verifier now
refuses such evidence, both as a field check and inside every arithmetic rule
that uses it. Fields that declare no joins keep accepting any join.
"""
from __future__ import annotations

from dataclasses import replace

from praj.engines.extraction import Pointer
from praj.engines.schema_mapping import render_prompt
from praj.engines.verifier import is_blocking, verify
from praj.schemas import get_registry
from tests.unit.doc_oracle import ROOT, arith, run

POS = ROOT / "tests" / "fixtures" / "phase2"
PHASE1 = ROOT / "tests" / "fixtures" / "phase1"


def _cite_sum(res, blocks, field: str, cells: list[str]) -> None:
    """Re-cite ``field`` as join="sum" over the blocks of ``cells``."""
    ids = tuple(b for c in cells for b in res.pointers[c].block_ids)
    res.pointers[field] = Pointer(ids, "sum")
    from praj.engines.extraction import copy_value
    res.values[field] = copy_value(res.pointers[field], {b["id"]: b for b in blocks})
    res.normalized.pop(field, None)


def _payment_cells(res) -> list[str]:
    return sorted(n for n in res.pointers if n.startswith("payments[") and n.endswith(".amount"))


def test_strict_printed_total_cited_as_sum_blocks():
    _, schema, blocks, res = run(POS / "pos_refunds_a.pdf")
    rows = sorted(n for n in res.pointers if n.startswith("refunds[") and n.endswith(".amount"))
    _cite_sum(res, blocks, "total_refunds", rows)
    assert res.values["total_refunds"] == "186.45"  # the computed sum equals the printed total
    checks = verify(res, blocks, schema)
    blocking = [(c.field_name, c.check) for c in checks if is_blocking(c, schema)]
    assert ("total_refunds", "join_rule") in blocking
    # and the reconciliation it would have satisfied by construction refuses to verify
    rule = arith(res, blocks, schema)["total_refunds"]
    assert not rule.passed and rule.reason.startswith("unverifiable")


def test_relaxed_total_cited_as_sum_cannot_satisfy_a_blocking_rule():
    _, schema, blocks, res = run(POS / "pos_zreport_a.txt")
    _cite_sum(res, blocks, "total_collected", _payment_cells(res))
    checks = verify(res, blocks, schema)
    join = next(c for c in checks if c.field_name == "total_collected" and c.check == "join_rule")
    assert not join.passed and not is_blocking(join, schema)  # relaxed field: recorded
    blocking = [(c.field_name, c.check, c.reason) for c in checks if is_blocking(c, schema)]
    assert blocking == [("total_collected", "arithmetic_consistency",
                         "unverifiable: total_collected cites a join its field does not allow")]


def test_table_cell_with_a_disallowed_join_blocks():
    _, schema, blocks, res = run(POS / "pos_zreport_a.txt")
    cells = _payment_cells(res)
    _cite_sum(res, blocks, cells[0], cells[:2])
    assert (cells[0], "join_rule") in [
        (c.field_name, c.check) for c in verify(res, blocks, schema) if is_blocking(c, schema)]


def test_allowed_multi_block_join_still_verifies():
    """concat_none over a split printed figure ("2,522" + ".99") is allowed."""
    _, schema, blocks, res = run(POS / "pos_zreport_a.txt")
    ptr = res.pointers["total_collected"]
    blocks = [*blocks, {"id": "x1", "kind": "WORD", "page": 1, "text": "2,522", "parent": "zz"},
              {"id": "x2", "kind": "WORD", "page": 1, "text": ".99", "parent": "zz"}]
    res.pointers["total_collected"] = Pointer(("x1", "x2"), "concat_none")
    res.values["total_collected"] = "2,522.99"
    res.normalized.pop("total_collected", None)
    assert ptr.block_ids != ("x1", "x2")
    checks = verify(res, blocks, schema)
    assert not [c for c in checks if c.field_name == "total_collected" and not c.passed]


def test_invoice_family_money_fields_keep_allowing_sum():
    """Existing kinds declare ("concat_none", "sum") on amounts: unchanged."""
    _, schema, blocks, res = run(PHASE1 / "receipt_grocery.txt")
    items = sorted(n for n in res.pointers if n.startswith("line_items[") and n.endswith(".amount"))
    _cite_sum(res, blocks, "subtotal", items)
    assert not [c for c in verify(res, blocks, schema)
                if c.field_name == "subtotal" and c.check == "join_rule"]


def test_fields_declaring_no_joins_accept_any_join():
    _, schema, blocks, res = run(POS / "pos_zreport_a.txt")
    free = replace(schema, fields={**schema.fields, "total_collected": replace(
        schema.fields["total_collected"], allowed_joins=())})
    _cite_sum(res, blocks, "total_collected", _payment_cells(res))
    assert not [c for c in verify(res, blocks, free) if c.check == "join_rule"]


def test_prompt_tells_the_model_to_cite_printed_totals():
    reg = get_registry()
    pos = render_prompt([], reg.resolve("t", "pos_sales_report"))
    assert "- net_sales (money, REQUIRED)" in pos and "never join=sum" in pos
    for kind in ("invoice", "receipt", "purchase_order", "credit_note", "debit_note",
                 "quotation"):
        assert "never join=sum" not in render_prompt([], reg.resolve("t", kind))
