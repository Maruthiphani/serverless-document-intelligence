"""Phase 5 staging E2E follow-up (2026-12-08): replays of the real staging
checkpoints in tests/fixtures/staging/phase5_*.

Root causes established from those checkpoints:

1. delivery_note_a (50/51, done): the model left out row 3's printed
   backordered quantity "24"; the row rule ordered = delivered + backordered
   was skipped as "not evaluated", so nothing blocked.
2. delivery_note_b / expense_report_b (review): cells printed as a lone dash
   (Rejected "-", VAT "-") were not readable amounts; the date was cited as
   its whole labelled line "Dispatch Date: 03 Dec 2026" (three value words,
   no single-word narrowing). expense_report_b's employer is the unlabelled
   letterhead, failing label_proximity.
3. inventory_report_a (FAILED): part 1 (23 rows x 11 columns citing Textract
   UUIDs) needed more than the 8192 output tokens; the reply was cut off and
   both attempts repeated the same truncation.
"""
from __future__ import annotations

import json
import uuid
from itertools import pairwise

import pytest

from praj.engines import bedrock_extractor as be
from praj.engines.bedrock_extractor import BedrockExtractor, _chunk_plan, _out_tokens, _part
from praj.engines.extraction import ExtractionResult, Pointer
from praj.engines.normalize import normalize
from praj.engines.recovery import _column_names, _norm_header, narrow_free
from praj.engines.schema_mapping import finalize, result_from_checkpoint
from praj.engines.verifier import is_blocking, rules_not_evaluated, verify
from praj.errors import ValidationFailed
from praj.schemas import get_registry
from tests.unit.doc_oracle import ROOT, cx, oracle, pack
from tests.unit.test_phase3_staging import _OracleBedrock

STAGING = ROOT / "tests" / "fixtures" / "staging"
FIX = ROOT / "tests" / "fixtures" / "phase5"


def _staged(name: str, kind: str):
    base = STAGING / f"phase5_{name}"
    blocks = json.loads((base / "parse.json").read_text(encoding="utf-8-sig"))["blocks"]
    schema = get_registry().resolve("t-alpha", kind)
    res = None
    if (base / "extract.json").exists():
        res = finalize(result_from_checkpoint(json.loads(
            (base / "extract.json").read_text(encoding="utf-8-sig"))), schema, blocks)
    truth = json.loads((FIX / f"{name}.expected.json").read_text(encoding="utf-8"))
    return blocks, schema, res, truth


def _blocking(res, blocks, schema) -> set[tuple[str, str]]:
    return {(c.field_name, c.check) for c in verify(res, blocks, schema) if is_blocking(c, schema)}


def _accuracy(truth, res, schema) -> dict:
    return cx.compare(truth, pack(res), actual_kind=schema.kind, tenant="t-alpha")["summary"]


# ---------- 1. a printed cell the model left out ----------------------------------


def test_a_left_out_printed_quantity_blocks_and_is_recovered_from_its_cell():
    blocks, schema, res, truth = _staged("delivery_note_a", "delivery_note")
    assert "items[3].backordered_qty" not in res.pointers
    failed = [c for c in verify(res, blocks, schema) if is_blocking(c, schema)]
    assert [(c.field_name, c.reason) for c in failed] == [
        ("items[3].ordered_qty", "unverifiable: backordered_qty is printed but was not extracted")]
    out = narrow_free(res, schema, blocks)
    assert out.normalized["items[3].backordered_qty"] == "24"  # the printed cell, not 0
    assert out.pointers["items[3].backordered_qty"].block_ids == ("b41",)
    assert _blocking(out, blocks, schema) == set()
    assert "items[3].ordered_qty" not in rules_not_evaluated(out, blocks, schema)
    assert _accuracy(truth, out, schema)["ok"] == 51


def test_a_blank_cell_left_out_stays_absent_never_zero():
    blocks, schema, res, _ = _staged("delivery_note_a", "delivery_note")
    blanked = [{**b, "text": ""} if b["id"] == "b41" else b for b in blocks]
    assert _blocking(res, blanked, schema) == set()
    assert "items[3].ordered_qty" in rules_not_evaluated(res, blanked, schema)
    assert "items[3].backordered_qty" not in narrow_free(res, schema, blanked).pointers


def test_a_cell_another_field_already_cites_is_not_a_gap():
    blocks, schema, res, _ = _staged("delivery_note_a", "delivery_note")
    res = finalize(ExtractionResult(
        pointers={**res.pointers, "remarks": Pointer(block_ids=("b41",), join=None)},
        values={}), schema, blocks)
    assert _blocking(res, blocks, schema) == set()
    assert "items[3].backordered_qty" not in narrow_free(res, schema, blocks).pointers


# ---------- 2. printed nil, labelled multi-word dates, letterheads ---------------------


@pytest.mark.parametrize("text", ["-", "–", "—", "−"])
@pytest.mark.parametrize("kind", ["money", "quantity", "number", "count"])
def test_a_lone_dash_is_the_documents_own_nil(kind, text):
    assert normalize(kind, text).value == "0"


@pytest.mark.parametrize("text", ["", "--", "- 5", "n/a"])
def test_anything_else_is_not_a_nil(text):
    assert normalize("money", text).value != "0"


def test_dash_cells_and_a_labelled_date_line_verify_after_free_narrowing():
    blocks, schema, res, truth = _staged("delivery_note_b", "delivery_note")
    assert res.normalized["items[1].rejected_qty"] == "0"
    assert _blocking(res, blocks, schema) == {("delivery_date", "value_format")}
    out = narrow_free(res, schema, blocks)
    assert out.pointers["delivery_date"] == Pointer(("b4.w3", "b4.w4", "b4.w5"),
                                                    "concat_whitespace")
    assert out.normalized["delivery_date"] == "2026-12-03"
    assert _blocking(out, blocks, schema) == set()
    assert _accuracy(truth, out, schema)["ok"] == 44


def test_vat_dashes_and_the_letterhead_employer_verify():
    blocks, schema, res, truth = _staged("expense_report_b", "expense_report")
    checks = verify(res, blocks, schema)
    assert {c.check for c in checks if c.field_name == "company_name"} == {
        "evidence_present", "header_entity"}
    assert all(c.passed for c in checks)
    assert _accuracy(truth, res, schema)["ok"] == 46


def test_a_dash_does_not_hide_wrong_arithmetic():
    blocks, schema, res, _ = _staged("expense_report_b", "expense_report")
    cell = res.pointers["expenses[1].tax"].block_ids[0]
    blocks = [{**b, "text": "-"} if b["id"] == cell else b for b in blocks]
    res = finalize(res, schema, blocks)
    assert ("expenses[1].total", "arithmetic_consistency") in _blocking(res, blocks, schema)


def test_mixed_units_still_block_a_row_with_a_dash():
    blocks, schema, res, _ = _staged("delivery_note_b", "delivery_note")
    cell = res.pointers["items[0].rejected_qty"].block_ids[0]
    blocks = [{**b, "text": "1.5 box"} if b["id"] == cell else b for b in blocks]
    res = finalize(res, schema, blocks)
    assert ("items[0].accepted_qty", "arithmetic_consistency") in _blocking(res, blocks, schema)


# ---------- 3. output truncation: output-aware parts, halving, no repair ----------------


def _grid_oracle(blocks, schema, table: str) -> dict[str, Pointer]:
    """Each Textract table's data cells, by its heading row's column names."""
    cols = schema.table_columns(table)
    names = {c: _column_names(c, spec) for c, spec in cols.items()}
    out: dict[str, Pointer] = {}
    i = 0
    for t in [b for b in blocks if b["kind"] == "TABLE"]:
        cells = [b for b in blocks if b["kind"] == "CELL" and b["table_id"] == t["id"]]
        head = {c["col"]: next((k for k, n in names.items() if _norm_header(c["text"]) in n), None)
                for c in cells if c["row"] == 1}
        for r in range(2, max(c["row"] for c in cells) + 1):
            row = {head[c["col"]]: c["id"] for c in cells
                   if c["row"] == r and head.get(c["col"]) and c["text"].strip()}
            if "sku" in row:
                out.update({f"{table}[{i}].{col}": Pointer((bid,), None) for col, bid in row.items()})
                i += 1
    return out


class _CutOffBedrock(_OracleBedrock):
    """The oracle's reply, cut off like Bedrock's when it is longer than
    maxTokens. Calibrated on the staging failure: cut at 17692 characters
    (~2.16 a token at 8192) on line 612, ~87 characters per pointer citing a
    36-character Textract id -- so a pointer costs len(id) + 51 characters."""

    cut = 0

    def converse(self, **kw):
        resp = super().converse(**kw)
        text = resp["output"]["message"]["content"][0]["text"]
        room = int(kw["inferenceConfig"]["maxTokens"] * 2.16)
        body = json.loads(text)
        size = sum(len(b) + 51 for group in body.values() for pj in group.values()
                   for b in pj["block_ids"])
        if size > room:
            self.cut += 1
            resp["output"]["message"]["content"][0]["text"] = text[:room]
            resp["stopReason"] = "max_tokens"
        return resp


def _rows(pointers: dict[str, Pointer], table: str) -> list[tuple]:
    by_row: dict[int, dict] = {}
    for n, p in pointers.items():
        if n.startswith(f"{table}["):
            i = int(n[len(table) + 1:n.index("]")])
            by_row.setdefault(i, {})[n.split(".", 1)[1]] = p.block_ids
    return [tuple(sorted(r.items())) for _, r in sorted(by_row.items())]


def _fits(blocks, schema) -> list[tuple[int, int]]:
    units, head, first_row, ranges = _chunk_plan(blocks, schema)
    assert ranges[0][0] == 0 and ranges[-1][1] == len(units)
    assert all(b == a2 for (_, b), (a2, _) in pairwise(ranges))
    for a, b in ranges:
        assert _out_tokens(_part(units, a, b, head, first_row)[1]) <= be._CHUNK_MAX_TOKENS * 3 // 4
    return ranges


def test_inventory_parts_fit_the_output_room_and_read_every_row_once_in_order():
    blocks, schema, _, truth = _staged("inventory_report_a", "inventory_report")
    want = _grid_oracle(blocks, schema, "items")
    assert len(_rows(want, "items")) == len(truth["tables"]["items"]) == 34
    _fits(blocks, schema)
    fake = _CutOffBedrock(want)
    res = BedrockExtractor(client=fake, schema=schema).extract(blocks, kind=schema.kind)
    assert fake.cut == 0
    assert _rows(res.pointers, "items") == _rows(want, "items")  # none lost, none twice


def test_a_part_cut_off_at_max_tokens_is_read_again_as_two_halves(monkeypatch):
    blocks, schema, _, _ = _staged("inventory_report_a", "inventory_report")
    want = _grid_oracle(blocks, schema, "items")
    monkeypatch.setattr(be, "_out_tokens", lambda _b: 0)  # the staging run's 2 parts
    fake = _CutOffBedrock(want)
    res = BedrockExtractor(client=fake, schema=schema).extract(blocks, kind=schema.kind)
    assert fake.cut >= 1  # part 1 cut off as on staging, then halved
    assert _rows(res.pointers, "items") == _rows(want, "items")


def test_a_reply_still_cut_off_after_the_last_split_fails_without_partial_rows(monkeypatch):
    blocks, schema, _, _ = _staged("inventory_report_a", "inventory_report")
    monkeypatch.setattr(be, "_out_tokens", lambda _b: 0)
    monkeypatch.setattr(be, "_CHUNK_MAX_TOKENS", 50)
    fake = _CutOffBedrock(_grid_oracle(blocks, schema, "items"))
    with pytest.raises(ValidationFailed) as err:
        BedrockExtractor(client=fake, schema=schema).extract(blocks, kind=schema.kind)
    assert err.value.code == "output_truncated"
    assert len(fake.calls) <= 1 + 2 + 4 + 8  # bounded: _MAX_SPLITS halvings


def test_a_cut_off_reply_is_not_retried_unchanged():
    class _Cut:
        calls = 0

        def converse(self, **_kw):
            _Cut.calls += 1
            return {"output": {"message": {"content": [{"text": '{"pointers": {"a": '}]}},
                    "stopReason": "max_tokens", "usage": {"outputTokens": 4096}}

    ex = BedrockExtractor(client=_Cut())
    with pytest.raises(ValidationFailed) as err:
        ex._converse("prompt", 4096, set())
    assert err.value.code == "output_truncated" and _Cut.calls == 1
    assert ex.output_tokens == 4096


def test_a_long_payroll_register_with_textract_ids_is_planned_within_the_output_room():
    """Phase 6: the same risk for a 46-employee register read by Textract
    (UUID block ids): every part fits, every employee row is read once."""
    from praj.engines.native_formats import MIME_BY_EXT, parse_document
    path = ROOT / "tests" / "fixtures" / "phase6" / "payroll_summary_a.pdf"
    blocks, _ = parse_document(path.read_bytes(), mime_type=MIME_BY_EXT[".pdf"],
                               filename=path.name)
    schema = get_registry().resolve("t-alpha", "payroll_summary")
    truth = json.loads(path.with_name("payroll_summary_a.expected.json").read_text(
        encoding="utf-8"))
    ids = {b["id"]: str(uuid.uuid5(uuid.NAMESPACE_OID, b["id"])) for b in blocks}

    def swap(v):
        return ids.get(v, v)

    want = {n: Pointer(tuple(ids[x] for x in p.block_ids), p.join)
            for n, p in oracle(blocks, truth, schema).items()}
    blocks = [{**b, "id": ids[b["id"]], **{k: swap(b[k]) for k in ("parent",) if k in b},
               **{k: [swap(c) for c in b[k]] for k in ("children", "cells") if k in b}}
              for b in blocks]
    assert len(_fits(blocks, schema)) > 1
    fake = _CutOffBedrock(want)
    res = BedrockExtractor(client=fake, schema=schema).extract(blocks, kind=schema.kind)
    assert fake.cut == 0
    assert len(_rows(want, "employees")) == 46
    assert _rows(res.pointers, "employees") == _rows(want, "employees")


# ---------- inventory_report_a retest (b8fb937 on staging): review ----------
# Extraction completed (5 output-sized parts, 34 rows) but the document went
# to review: period_start / period_end both cited the whole line "Period: 01
# Nov 2026 to 30 Nov 2026" (three-word dates, so the one-word split found
# nothing), and the ladder's field_reread re-read page 1 only and replaced the
# whole result -- losing page 2's rows 22-33 and total_inventory_value.

RETEST = STAGING / "phase5_inventory_report_a_retest"


def _retest():
    blocks = json.loads((RETEST / "parse.json").read_text(encoding="utf-8-sig"))["blocks"]
    schema = get_registry().resolve("t-alpha", "inventory_report")
    res = finalize(result_from_checkpoint(json.loads(
        (RETEST / "extract.json").read_text(encoding="utf-8-sig"))), schema, blocks)
    truth = json.loads((FIX / "inventory_report_a.expected.json").read_text(encoding="utf-8"))
    return blocks, schema, res, truth


def test_retest_chunked_extraction_has_all_34_rows_once_in_order():
    res = _retest()[2]
    skus = [res.values.get(f"items[{i}].sku") for i in range(40)]
    assert None not in skus[:34] and skus[34:] == [None] * 6
    assert len(set(skus[:34])) == 34


def test_retest_period_dates_split_from_their_shared_line_into_word_runs():
    blocks, schema, res, truth = _retest()
    assert _blocking(res, blocks, schema) == {
        ("period_start", "value_format"), ("period_end", "value_format")}
    out = narrow_free(res, schema, blocks)
    words = dict(zip(("Period:", "01", "Nov", "2026", "to", "30", "Nov2", "20262"),
                     next(b for b in blocks if b.get("text") == "Period: 01 Nov 2026 to 30 Nov 2026")["children"]))
    assert out.pointers["period_start"].block_ids == (words["01"], words["Nov"], words["2026"])
    assert out.pointers["period_end"].block_ids == (words["30"], words["Nov2"], words["20262"])
    assert (out.normalized["period_start"], out.normalized["period_end"]) == ("2026-11-01", "2026-11-30")
    assert _blocking(out, blocks, schema) == set()
    s = _accuracy(truth, out, schema)
    assert s["ok"] == s["fields_expected"] == 334


def test_a_line_with_one_date_for_two_period_fields_is_left_to_review():
    blocks, schema, res, _ = _retest()
    blocks = [dict(b, text="Period: 01 Nov 2026", children=b["children"][:4])
              if b.get("text", "").startswith("Period: 01") else b for b in blocks]
    res = finalize(ExtractionResult(pointers=dict(res.pointers), values={}), schema, blocks)
    out = narrow_free(res, schema, blocks)
    assert out.pointers["period_start"] == out.pointers["period_end"] == res.pointers["period_end"]
    assert {f for f, _ in _blocking(out, blocks, schema)} == {"period_start", "period_end"}


def test_a_reread_of_some_pages_keeps_the_other_pages_evidence(monkeypatch):
    from praj.engines import recovery
    from praj.observability import CostLedger

    blocks, schema, res, _ = _retest()
    reread = result_from_checkpoint(json.loads((RETEST / "recover.json").read_text(encoding="utf-8-sig")))
    assert "total_inventory_value" not in reread.pointers  # the staging page-1 re-read

    class _Reread:
        def extract(self, _blocks, kind):
            return reread

    monkeypatch.setattr(recovery, "_schema_remap", lambda ctx, r: None)  # the pre-fix ladder
    ctx = recovery.RecoveryContext("t-alpha", "d", schema, list(blocks), extractor=_Reread(),
                                   ledger=CostLedger(document_id="d", tenant_id="t-alpha"),
                                   spend_cap_cents=10_000)
    out = recovery.run_ladder(ctx, res, verify(res, blocks, schema))
    assert "field_reread" in ctx.attempted
    assert out.result.pointers["total_inventory_value"] == res.pointers["total_inventory_value"]
    assert all(out.result.pointers[k] == p for k, p in res.pointers.items() if k.startswith("items["))
    assert out.needs_human and _blocking(out.result, blocks, schema) == {
        ("period_start", "value_format"), ("period_end", "value_format")}


# ---------- inventory_report_a retest 3 (648c38c on staging): review ----------
# Periods now verify; total_inventory_value blocked. Extraction cited it as
# join="sum" of seven page-1 inventory_value cells (48,734.49, printed
# nowhere): part 1 of the chunked read cannot see the page-2 total line, and
# header fields kept the first part's reading. field_reread then re-read
# page 1 only (the summed cells' page) and took a row's "0.00" cell -> review.

RETEST3 = STAGING / "phase5_inventory_report_a_retest3"


def _retest3():
    blocks = json.loads((RETEST3 / "parse.json").read_text(encoding="utf-8-sig"))["blocks"]
    schema = get_registry().resolve("t-alpha", "inventory_report")
    res = finalize(result_from_checkpoint(json.loads(
        (RETEST3 / "extract.json").read_text(encoding="utf-8-sig"))), schema, blocks)
    truth = json.loads((FIX / "inventory_report_a.expected.json").read_text(encoding="utf-8"))
    return blocks, schema, res, truth


def _total_line(blocks) -> str:
    """The printed total: the LINE right after the "Total inventory value" LINE."""
    lines = [b for b in blocks if b.get("kind") == "LINE"]
    return next(b["id"] for a, b in pairwise(lines) if a.get("text") == "Total inventory value")


def test_retest3_a_summed_total_is_replaced_by_the_printed_labelled_total():
    blocks, schema, res, truth = _retest3()
    assert res.pointers["total_inventory_value"].join == "sum"
    assert _blocking(res, blocks, schema) == {
        ("total_inventory_value", "join_rule"), ("total_inventory_value", "arithmetic_consistency")}
    skus = [res.values.get(f"items[{i}].sku") for i in range(35)]
    assert None not in skus[:34] and skus[34] is None and len(set(skus[:34])) == 34
    out = narrow_free(res, schema, blocks)
    assert out.pointers["total_inventory_value"] == Pointer((_total_line(blocks),), None)
    assert out.values["total_inventory_value"] == "286,104.55"
    assert _rows(out.pointers, "items") == _rows(res.pointers, "items")  # rows untouched
    assert _blocking(out, blocks, schema) == set()
    s = _accuracy(truth, out, schema)
    assert s["ok"] == s["fields_expected"] == 334


def test_two_different_labelled_totals_leave_the_sum_to_review():
    blocks, schema, res, _ = _retest3()
    extra = [{"id": "x-label", "page": 1, "kind": "LINE", "text": "Total value", "children": []},
             {"id": "x-value", "page": 1, "kind": "LINE", "text": "1,000.00", "children": []}]
    blocks = [*blocks, *extra]
    out = narrow_free(res, schema, blocks)
    assert out.pointers["total_inventory_value"].join == "sum"
    assert ("total_inventory_value", "join_rule") in _blocking(out, blocks, schema)


class _SummingBedrock(_OracleBedrock):
    """The staging model: a part that does not show the printed total answers
    total_inventory_value with a sum of the inventory_value cells it shows."""

    def converse(self, **kw):
        resp = super().converse(**kw)
        body = json.loads(resp["output"]["message"]["content"][0]["text"])
        ptrs = body["pointers"]
        if "total_inventory_value" not in ptrs:
            cells = [p["block_ids"][0] for n, p in ptrs.items() if n.endswith(".inventory_value")]
            ptrs["total_inventory_value"] = {"block_ids": cells, "join": "sum"}
        resp["output"]["message"]["content"][0]["text"] = json.dumps(body)
        return resp


def test_a_later_parts_printed_total_wins_over_an_earlier_parts_sum():
    blocks, schema, _, _ = _retest3()
    # the chunked prompts show the total as its table cell (the last part only)
    cell = next(b["id"] for b in blocks if b.get("kind") == "CELL" and b.get("text") == "286,104.55")
    want = {**_grid_oracle(blocks, schema, "items"), "total_inventory_value": Pointer((cell,), None)}
    assert len(_chunk_plan(blocks, schema)[3]) > 1
    res = BedrockExtractor(client=_SummingBedrock(want), schema=schema).extract(
        blocks, kind=schema.kind)
    assert res.pointers["total_inventory_value"] == Pointer((cell,), None)
    assert _rows(res.pointers, "items") == _rows(want, "items")
