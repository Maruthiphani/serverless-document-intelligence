"""Phase 3 staging E2E follow-up (2026-12-07): replays of the real staging
checkpoints in tests/fixtures/staging/phase3_*.

Root causes established from those checkpoints:

1. Long-table chunking split Textract output by representation. Textract
   lists blocks by type (all LINEs, all WORDs, TABLE / CELLs, KEY_VALUE_SETs)
   and its WORDs name no ``parent``, so every word was a unit, short
   statements were chunked, and each part held another copy of the table:
   bank_statement_d 6 rows -> 17, bank_statement_a 34 -> 101,
   card_statement_a 11 -> 28.
2. A labelled line holding a date range ("Statement Period: X to Y") cited
   for both period fields could not be narrowed (two valid dates).
3. Free narrowing ran only before the paid ladder; a re-extraction cited
   whole lines again and replaced it.
4. Relaxed fields never reach recovery, so whole-line dates
   ("Statement Date: 2026-11-28") were persisted with the label.
5. Duplicated / missing rows: no check on row evidence, and the card
   statement's rows-reconcile rule was advisory -- card_statement_a reached
   ``done`` with 28 rows.

Retest (2026-12-08, bank_statement_a_retest, 30 of 34 rows): the part
boundary fell 4 rows into the page-2 table, and the model's part-1 reply
read only the page-1 table, so those 4 rows were never extracted. A table
that fits in one part now starts a new part instead of straddling two.
"""
from __future__ import annotations

import json
import re

import pytest

from praj.engines.bedrock_extractor import BedrockExtractor, _table_chunks, _units
from praj.engines.extraction import ExtractionResult, Pointer
from praj.engines.normalize import normalize
from praj.engines.recovery import _column_names, _norm_header, narrow_free
from praj.engines.schema_mapping import finalize, result_from_checkpoint
from praj.engines.verifier import is_blocking, verify
from praj.schemas import get_registry
from tests.unit.doc_oracle import ROOT, cx, pack, run

STAGING = ROOT / "tests" / "fixtures" / "staging"
FIX = ROOT / "tests" / "fixtures" / "phase3"
KIND = {"bank_statement_a": "bank_statement", "bank_statement_b": "bank_statement",
        "bank_statement_d": "bank_statement", "card_statement_a": "credit_card_statement",
        "bank_statement_a_retest": "bank_statement"}


def _staged(name: str):
    base = STAGING / f"phase3_{name}"
    blocks = json.loads((base / "parse.json").read_text(encoding="utf-8-sig"))["blocks"]
    schema = get_registry().resolve("t-alpha", KIND[name])
    res = finalize(result_from_checkpoint(json.loads(
        (base / "extract.json").read_text(encoding="utf-8-sig"))), schema, blocks)
    truth = json.loads((FIX / f"{name.removesuffix('_retest')}.expected.json").read_text(
        encoding="utf-8"))
    return blocks, schema, res, truth


def _blocking(res, blocks, schema) -> set[tuple[str, str]]:
    return {(c.field_name, c.check) for c in verify(res, blocks, schema) if is_blocking(c, schema)}


def _report(truth, res, schema):
    return cx.compare(truth, pack(res), actual_kind=schema.kind, tenant="t-alpha")


def _bad(report) -> list:
    return [(r["field"], r["status"]) for r in report["fields"] if r["status"] != "OK"]


# ---------- an oracle on the real Textract parse -------------------------------


def _oracle(blocks, schema, truth) -> dict[str, Pointer]:
    """Where a careful reader cites each expected value on the Textract page:
    transaction cells by their table's printed column headings, header
    fields by the word (or words) printing them."""
    by_id = {b["id"]: b for b in blocks}
    pointers: dict[str, Pointer] = {}
    cols = schema.table_columns("transactions")
    names = {c: _column_names(c, spec) for c, spec in cols.items()}
    row_i = 0
    row_tables: list[str] = []
    for t in [b for b in blocks if b["kind"] == "TABLE"]:
        cells = [b for b in blocks if b["kind"] == "CELL" and b["table_id"] == t["id"]]
        head = {c["col"]: next((k for k, n in names.items() if _norm_header(c["text"]) in n), None)
                for c in cells if c["row"] == 1}
        if sum(v is not None for v in head.values()) < 3:
            continue  # a summary box, not the transactions table
        row_tables.append(t["id"])
        for r in range(2, max(c["row"] for c in cells) + 1):
            want = truth["tables"]["transactions"][row_i]
            for c in cells:
                col = head.get(c["col"])
                if c["row"] == r and col in want:
                    spec = cols[col]
                    got = normalize(spec.kind, c["text"], dr_cr=spec.dr_cr)
                    assert cx.same(spec.kind, want[col], got.value if got.ok else c["text"]), (
                        row_i, col, c["text"])
                    pointers[f"transactions[{row_i}].{col}"] = Pointer(block_ids=(c["id"],), join=None)
            row_i += 1
    assert row_i == len(truth["tables"]["transactions"])
    # only what the prompt shows: a LINE / CELL, or a LINE's listed words
    # (listed when it has several words and a digit -- render_blocks)
    cell_words = {w for b in blocks if b["kind"] == "CELL" for w in b.get("children") or ()}
    txn = set(row_tables)

    def header_block(b) -> bool:  # not a transaction cell, not a table's duplicate LINE
        if b["kind"] == "CELL":
            return b["table_id"] not in txn
        return b["kind"] == "LINE" and not set(b.get("children") or ["-"]) <= cell_words

    for field, value in truth["fields"].items():
        exact = next((b for b in blocks if header_block(b) and b["text"] == value), None)
        if exact:
            pointers[field] = Pointer(block_ids=(exact["id"],), join=None)
            continue
        tokens = value.split()
        for ln in (b for b in blocks if b["kind"] == "LINE"):
            kids = [by_id[k] for k in ln.get("children") or ()]
            texts = [k["text"] for k in kids]
            hit = next((i for i in range(len(texts)) if texts[i:i + len(tokens)] == tokens), None)
            if hit is None:
                continue
            if len(kids) > 1 and any(ch.isdigit() for ch in ln["text"]):
                pointers[field] = Pointer(
                    block_ids=tuple(k["id"] for k in kids[hit:hit + len(tokens)]),
                    join="concat_whitespace" if len(tokens) > 1 else None)
            else:
                pointers[field] = Pointer(block_ids=(ln["id"],), join=None)  # as the model does
            break
    return pointers


class _OracleBedrock:
    """Answers each prompt with the oracle's pointers for the blocks it shows,
    numbering table rows from 0 per prompt (as the model does)."""

    def __init__(self, pointers: dict[str, Pointer]):
        self.pointers, self.calls = pointers, []

    def converse(self, **kw):
        prompt = kw["messages"][0]["content"][0]["text"]
        self.calls.append(kw["inferenceConfig"]["maxTokens"])
        out, rows = {}, {}
        for name, ptr in self.pointers.items():
            if not all(f"{bid} |" in prompt or f"{bid}=" in prompt for bid in ptr.block_ids):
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


class _FirstTableBedrock(_OracleBedrock):
    """The staging retest's model: each reply reads table rows from the
    first table the part shows and stops there."""

    def __init__(self, pointers, blocks):
        super().__init__(pointers)
        self.by_id = {b["id"]: b for b in blocks}

    def converse(self, **kw):
        resp = super().converse(**kw)
        body = json.loads(resp["output"]["message"]["content"][0]["text"])
        tables = {n: self.by_id[p["block_ids"][0]].get("table_id")
                  for n, p in body["pointers"].items() if "[" in n}
        first = tables.get(min(tables, key=lambda n: int(n.split("[")[1].split("]")[0])),
                           None) if tables else None
        body["pointers"] = {n: p for n, p in body["pointers"].items()
                            if n not in tables or tables[n] == first}
        resp["output"]["message"]["content"][0]["text"] = json.dumps(body)
        return resp


def _extract(name: str, model=_OracleBedrock):
    blocks, schema, _, truth = _staged(name)
    pointers = _oracle(blocks, schema, truth)
    fake = model(pointers) if model is _OracleBedrock else model(pointers, blocks)
    res = BedrockExtractor(client=fake, schema=schema).extract(blocks, kind=schema.kind)
    return blocks, schema, narrow_free(finalize(res, schema, blocks), schema, blocks), truth, fake


# ---------- 1. chunking: one printed row = one unit ------------------------------


@pytest.mark.parametrize(("name", "calls"), [
    ("bank_statement_d", [4096]),          # 6 rows: one call (was 6 parts)
    ("card_statement_a", [4096]),          # 11 rows: one call (was 9 parts)
    ("bank_statement_a", [8192, 8192]),    # 34 rows over 2 pages: 2 parts (was 20)
    ("bank_statement_a_retest", [8192, 8192]),
])
def test_staging_textract_parse_is_read_once_per_row(name, calls):
    blocks, schema, res, truth, fake = _extract(name)
    assert fake.calls == calls
    report = _report(truth, res, schema)
    assert report["passed"], _bad(report)
    assert report["summary"]["tables"]["transactions"]["extracted"] == len(
        truth["tables"]["transactions"])
    assert _blocking(res, blocks, schema) == set()


def test_textract_units_are_printed_rows_and_parts_never_repeat_a_row():
    blocks, schema, _, _ = _staged("bank_statement_a")
    cells = [b for b in blocks if b["kind"] == "CELL"]
    units = _units(blocks)
    rows = [{(b["table_id"], b["row"]) for b in u if b["kind"] == "CELL"} for u in units]
    assert all(len(r) <= 1 for r in rows)  # a unit never spans two table rows
    assert len({next(iter(r)) for r in rows if r}) == len({(c["table_id"], c["row"]) for c in cells})
    table_words = {w for c in cells for w in c.get("children") or ()}
    assert not [b for u in units for b in u if b["kind"] == "LINE"
                and b.get("children") and set(b["children"]) <= table_words]  # duplicates gone
    seen: set = set()
    for context, part in _table_chunks(blocks, schema):
        part_rows = {(b["table_id"], b["row"]) for b in part if b["kind"] == "CELL"}
        assert not part_rows & seen
        seen |= part_rows
        continued = {b["table_id"] for b in part if b["kind"] == "CELL"}
        heads = {b["table_id"] for b in (*context, *part) if b["kind"] == "CELL" and b["row"] == 1}
        assert continued <= heads  # every part sees its tables' column headings


@pytest.mark.parametrize("name", ["bank_statement_a", "bank_statement_a_retest"])
def test_a_table_that_fits_in_one_part_is_not_split(name):
    blocks, schema, _, _ = _staged(name)
    chunks = _table_chunks(blocks, schema)
    size = schema.table_chunk_units
    rows: dict[str, set] = {}
    for b in blocks:
        if b["kind"] == "CELL":
            rows.setdefault(b["table_id"], set()).add(b["row"])
    for tid, table_rows in rows.items():
        holding = [k for k, (_, part) in enumerate(chunks)
                   if any(b["kind"] == "CELL" and b["table_id"] == tid for b in part)]
        if len(table_rows) <= size:
            assert len(holding) == 1, tid
    assert all(len(_units(part)) <= size for _, part in chunks)


def test_retest_staging_extraction_missing_page_2_rows_is_blocked():
    blocks, schema, res, _ = _staged("bank_statement_a_retest")
    assert len({k.split("]")[0] for k in res.pointers if k.startswith("transactions[")}) == 30
    assert _blocking(res, blocks, schema) == {
        ("total_credits", "arithmetic_consistency"), ("total_debits", "arithmetic_consistency"),
        ("closing_balance", "arithmetic_consistency"),
        ("transactions[20].balance", "arithmetic_consistency")}


@pytest.mark.parametrize("name", ["bank_statement_a", "bank_statement_a_retest"])
def test_a_model_reading_one_table_per_part_still_gets_every_row(name):
    blocks, schema, res, truth, _ = _extract(name, _FirstTableBedrock)
    report = _report(truth, res, schema)
    assert report["passed"], _bad(report)
    assert report["summary"]["tables"]["transactions"]["extracted"] == 34
    assert _blocking(res, blocks, schema) == set()


def test_native_long_statement_keeps_every_block_in_exactly_one_part():
    _, schema, blocks, _ = run(FIX / "bank_statement_long.xlsx")
    chunks = _table_chunks(blocks, schema)
    assert len(chunks) > 1
    ids = [b["id"] for _, part in chunks for b in part]
    assert len(ids) == len(set(ids))


# ---------- 2-4. narrowing: shared date-range line, relaxed dates ------------------


def test_staging_period_line_narrows_to_start_and_end():
    blocks, schema, res, truth = _staged("bank_statement_b")
    assert res.values["period_start"] == res.values["period_end"] == (
        "Statement Period: 01-Nov-2026 to 30-Nov-2026")
    out = narrow_free(res, schema, blocks)
    assert (out.normalized["period_start"], out.normalized["period_end"]) == (
        "2026-11-01", "2026-11-30")
    # statement_date's own label is not on that line: it takes no part, and
    # (Phase 4) as an optional field citing no evidence for itself is withdrawn
    assert res.values["statement_date"] == res.values["period_start"]
    assert "statement_date" not in out.pointers
    report = _report(truth, out, schema)
    assert report["passed"], _bad(report)


def test_period_line_with_an_unexpected_number_of_dates_is_left_alone():
    blocks, schema, res, _ = _staged("bank_statement_b")
    line = res.pointers["period_start"].block_ids[0]
    blocks = [{**b, "text": "02-Nov-2026"} if b.get("parent") == line and b["text"] == "to" else b
              for b in blocks]  # three dates on the line: no guess
    res.values.clear()
    out = narrow_free(finalize(res, schema, blocks), schema, blocks)
    assert out.values["period_start"].startswith("Statement Period")


@pytest.mark.parametrize(("name", "fields"), [
    ("card_statement_a", {"statement_date": "2026-11-28", "payment_due_date": "2026-12-23"}),
    ("bank_statement_d", {"statement_date": "2026-11-30"}),
    ("bank_statement_a", {"statement_date": "2026-12-01", "period_start": "2026-11-01",
                          "period_end": "2026-11-30"}),
])
def test_staging_whole_line_dates_are_narrowed_after_extraction(name, fields):
    blocks, schema, res, _ = _staged(name)
    out = narrow_free(res, schema, blocks)
    assert {f: out.normalized.get(f) for f in fields} == fields


def test_reextraction_in_the_ladder_is_narrowed_too():
    from praj.engines.recovery import RecoveryContext, _run_and_verify
    from praj.observability import CostLedger
    blocks, schema, res, _ = _staged("card_statement_a")

    class _Again:
        def extract(self, _blocks, kind):  # the model's same whole-line answer
            return res

    ctx = RecoveryContext("t-alpha", "doc", schema, blocks, extractor=_Again(),
                          ledger=CostLedger(document_id="doc", tenant_id="t-alpha"),
                          spend_cap_cents=1000)
    out, _ = _run_and_verify(ctx)
    assert out.normalized["statement_date"] == "2026-11-28"


# ---------- 5. duplicated / missing rows cannot reach done -------------------------


@pytest.mark.parametrize("name", ["card_statement_a", "bank_statement_d", "bank_statement_a"])
def test_staging_duplicated_rows_block(name):
    blocks, schema, res, _ = _staged(name)
    checks = _blocking(narrow_free(res, schema, blocks), blocks, schema)
    assert any(c == "row_duplicate" for _, c in checks)


def test_staging_card_statement_no_longer_passes_verification():
    """Before: only relaxed / advisory failures, so 28 rows for 11 reached done."""
    blocks, schema, res, _ = _staged("card_statement_a")
    assert ("new_balance", "arithmetic_consistency") in _blocking(res, blocks, schema)


def _drop_row(res, schema, blocks, i: int):
    pointers = {}
    for n, p in res.pointers.items():
        m = re.match(r"transactions\[(\d+)\]\.(\w+)", n)
        if m is None:
            pointers[n] = p
        elif int(m[1]) != i:
            pointers[f"transactions[{int(m[1]) - (int(m[1]) > i)}].{m[2]}"] = p
    return finalize(ExtractionResult(pointers=pointers, values={}), schema, blocks)


def test_card_rows_missing_a_purchase_block():
    blocks, schema, res, _, _ = _extract("card_statement_a")
    res = _drop_row(res, schema, blocks, 3)  # Skyline Airways 318.60 not read
    assert ("new_balance", "arithmetic_consistency") in _blocking(res, blocks, schema)


def test_card_fee_and_interest_listed_only_in_the_summary_still_reconcile():
    blocks, schema, res, _, _ = _extract("card_statement_a")
    for i in (10, 9):  # an issuer printing fee and interest only in the summary
        res = _drop_row(res, schema, blocks, i)
    assert _blocking(res, blocks, schema) == set()


def test_a_transaction_printed_twice_is_two_rows():
    """Legitimate repeats cite different printed words: no row_duplicate."""
    _, schema, blocks, res = run(FIX / "bank_statement_c.csv")
    by_id = {b["id"]: b for b in blocks}
    a, b = "transactions[1]", "transactions[3]"  # both "Card Takings"
    src = by_id[res.pointers[f"{a}.credit"].block_ids[0]]["text"]
    dst = res.pointers[f"{b}.credit"].block_ids[0]
    blocks = [{**x, "text": src} if x["id"] == dst else x for x in blocks]
    res.values.clear()
    res = finalize(res, schema, blocks)
    assert not [c for c in verify(res, blocks, schema) if c.check == "row_duplicate"]
    res.pointers[f"{b}.credit"] = res.pointers[f"{a}.credit"]  # the same words twice
    res = finalize(res, schema, blocks)
    assert (f"{b}.credit", "row_duplicate") in _blocking(res, blocks, schema)
