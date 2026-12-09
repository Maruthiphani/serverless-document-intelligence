"""Shared fixes before the Phase 2-4 deploy (2026-12-07).

1. CSV / spreadsheet cells keep their column: row, column number and header
   title survive empty cells; Phase 2-4 prompts show them; a cell cited as a
   column its header contradicts fails ``column_identity``.
2. PII masking no longer runs a card / phone pattern across a date into the
   reference printed beside it -- dates survive, card / SSN / phone numbers
   (including a card printed right after a date) are still masked.
3. Dedupe works for every kind and schema version (lookup by the stored
   kind's current version, not the ingest default), including the
   evidence-export resume.
4. A signed tax line (charge or credit) is read under the statement's own
   sign convention.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import replace

import pytest

from praj.data.models import Document, Tenant
from praj.data.repositories import DocumentRepo
from praj.data.tenancy import set_current_tenant
from praj.engines.extraction import copy_value
from praj.engines.native_formats import MIME_BY_EXT, parse_document
from praj.engines.schema_mapping import render_blocks, render_prompt
from praj.engines.verifier import is_blocking, verify
from praj.schemas import get_registry
from praj.security import detect, mask, mask_blocks
from praj.workflow.stage_dispatcher import dispatch, register_stage
from praj.workflow.stages import arrival
from praj.workflow.stages._checkpoint import InMemoryCheckpointStore, checkpoint_uri
from tests.unit.doc_oracle import ROOT, arith, run, spans

P1, P2, P3, P4 = (ROOT / "tests" / "fixtures" / p for p in ("phase1", "phase2", "phase3", "phase4"))


@pytest.fixture(autouse=True)
def _arrival_stage():
    # other tests reset the dispatcher registry; register per test
    register_stage("arrival", arrival._handler)


def _parse(path):
    return parse_document(path.read_bytes(), mime_type=MIME_BY_EXT[path.suffix],
                          filename=path.name)[0]


def _blocking(res, blocks, schema) -> set[tuple[str, str]]:
    return {(c.field_name, c.check) for c in verify(res, blocks, schema) if is_blocking(c, schema)}


def _retext(res, blocks, name, text):
    (bid,) = res.pointers[name].block_ids
    blocks = [{**b, "text": text} if b["id"] == bid else b for b in blocks]
    res.values[name] = copy_value(res.pointers[name], {b["id"]: b for b in blocks})
    res.normalized.pop(name, None)
    return blocks


def _debit_as_credit(res) -> str:
    debit = next(n for n in sorted(res.pointers) if n.endswith(".debit"))
    credit = debit.replace(".debit", ".credit")
    res.pointers[credit] = res.pointers.pop(debit)
    res.values[credit] = res.values.pop(debit)
    res.normalized[credit] = res.normalized.pop(debit)
    return credit


# ---------- 1. CSV / spreadsheet column identity ------------------------------


def test_debit_and_credit_cells_keep_their_columns_across_empty_cells():
    _, _, blocks, res = run(P3 / "bank_statement_c.csv")
    by_id = {b["id"]: b for b in blocks}
    seen = set()
    for name, ptr in res.pointers.items():
        col = re.fullmatch(r"transactions\[\d+\]\.(debit|credit)", name)
        if col:
            cell = by_id[ptr.block_ids[0]]
            assert (cell["col"], cell["column"]) == (
                (3, "Paid out") if col[1] == "debit" else (4, "Paid in"))
            seen.add(col[1])
    assert seen == {"debit", "credit"}


def test_key_value_rows_and_rows_after_a_blank_line_get_no_column():
    col = {b["text"]: b.get("column") for b in _parse(P3 / "bank_statement_c.csv")
           if b["kind"] == "LINE"}
    assert col["Currency"] is None and col["GBP"] is None  # "Currency, GBP" is no header
    assert col["Total paid out"] is None  # the blank row ended the table
    xlsx = {b["text"]: b.get("column") for b in _parse(P2 / "pos_daily_sales_b.xlsx")}
    assert xlsx["214"] == "Units" and xlsx["Gross Sales"] is None
    revenue = [b for b in _parse(P4 / "income_statement_a.xlsx") if b["text"] == "148200"]
    assert revenue[0]["column"] == "2026"  # year headers name the period columns


def test_phase2_to_4_prompts_show_columns_invoice_prompts_do_not():
    blocks = _parse(P3 / "bank_statement_c.csv")
    reg = get_registry()
    statement = render_prompt(blocks, reg.resolve("t", "bank_statement"))
    assert re.search(r"\| cell r\d+ c3 \(Paid out\) \| 412\.75", statement)
    assert re.search(r"\| cell r\d+ c4 \(Paid in\) \| 1,268\.40", statement)
    for kind in ("invoice", "receipt", "purchase_order", "credit_note", "debit_note",
                 "quotation"):
        assert "| cell r" not in render_prompt(blocks, reg.resolve("t", kind))
    stripped = [{k: v for k, v in b.items() if k not in ("row", "col", "column")} for b in blocks]
    assert render_blocks(blocks) == render_blocks(stripped)  # default rendering unchanged


def test_a_debit_cited_as_a_credit_fails_column_identity():
    _, schema, blocks, res = run(P3 / "bank_statement_c.csv")
    credit = _debit_as_credit(res)
    assert (credit, "column_identity") in _blocking(res, blocks, schema)


def test_column_identity_is_off_without_grid_cells():
    _, schema, blocks, res = run(P3 / "bank_statement_c.csv")
    _debit_as_credit(res)
    plain = replace(schema, grid_cells=False)
    assert not [c for c in verify(res, blocks, plain) if c.check == "column_identity"]


# ---------- 2. PII masking beside dates ---------------------------------------


def test_masking_keeps_statement_dates_and_still_hides_the_card_number():
    masked = mask_blocks(_parse(P3 / "bank_statement_d.pdf"))
    text = " ".join(b["text"] for b in masked if b["kind"] == "LINE")
    for kept in ("2026-11-03", "2026-11-09", "2026-11-28", "45002177", "45002586"):
        assert kept in text
    assert "4532" not in text and "4821" not in text and "[CREDIT_DEBIT_NUMBER]" in text
    assert {s[3] for s in spans(masked)} >= {"2026-11-03", "2026-11-30"}


@pytest.mark.parametrize(("text", "masked"), [
    ("2026-11-03 45002177 Fuel Station 118 54.20", "2026-11-03 45002177 Fuel Station 118 54.20"),
    ("03/11/2026 45002177 88123", "03/11/2026 [CREDIT_DEBIT_NUMBER]"),  # 13 digits: still a card
    ("2026-11-09 4532 7781 2290 4821", "2026-11-09 [CREDIT_DEBIT_NUMBER]"),  # was half-masked
    ("Card 4532-7781-2290-4821", "Card [CREDIT_DEBIT_NUMBER]"),
    ("SSN 123-45-6789 on 2026-11-03", "SSN [SSN] on 2026-11-03"),
    ("2026-11-03 555-201-7788", "2026-11-03 [PHONE]"),
    ("4532-11-03-2290-4821-1", "[CREDIT_DEBIT_NUMBER]"),  # no calendar date: unchanged
    ("Ref 20261103450021", "Ref [CREDIT_DEBIT_NUMBER]"),  # unseparated digits: unchanged
])
def test_masking_around_dates(text, masked):
    assert mask(text, detect(text)) == masked


# ---------- 3. dedupe for every kind and schema version ------------------------


def _seed(session, kind, version, *, status="done", doc_id="d-old", tenant="t1", file_hash="h1"):
    session.add(Document(id=doc_id, tenant_id=tenant, file_hash=file_hash, source_uri="s",
                         mime_type="text/plain", schema_version=version, status=status,
                         kind=kind))
    session.commit()


def _store(with_pack: bool, doc_id="d-old"):
    store = InMemoryCheckpointStore()
    if with_pack:
        store.put(checkpoint_uri("b", "t1", doc_id, "export_evidence"),
                  {"values": {"x": "1"}, "pointers": {}}, tenant_id="t1")
    return store


def _arrive(session, store, file_hash="h1"):
    # ingest knows only the default kind's schema (invoice v1)
    payload = {"document_id": "d-new", "tenant_id": "t1", "schema_version": 1,
               "kind": "invoice", "attempt_no": 1, "recovery_attempted": [],
               "non_human_attempts": 0}
    return dispatch("arrival", payload, deps={"session": session, "checkpoint_store": store,
                                              "ingest_bucket": "b", "file_hash": file_hash})


@pytest.mark.parametrize("kind", sorted(get_registry().kinds("__default__")))
def test_every_kind_on_its_current_version_is_deduplicated(session, kind):
    _seed(session, kind, get_registry().resolve("t1", kind).version)
    out = _arrive(session, _store(with_pack=True))
    assert (out["stage_result"]["status"], out["document_id"]) == ("dedup", "d-old")
    assert session.get(Document, "d-new") is None


@pytest.mark.parametrize("kind", ["receipt", "purchase_order", "bank_statement",
                                  "balance_sheet"])
def test_missing_evidence_resumes_export_for_every_kind(session, kind):
    _seed(session, kind, get_registry().resolve("t1", kind).version)
    out = _arrive(session, _store(with_pack=False))
    assert (out["stage_result"]["status"], out["document_id"]) == ("export_pending", "d-old")
    assert session.get(Document, "d-new") is None


def test_receipt_v2_reupload_no_longer_inserts_a_second_row(session):
    """Before: the lookup on (hash, v1) missed the v2 receipt, a v1 row was
    inserted, and classify's rewrite to v2 hit uq_tenant_file_schema."""
    h = hashlib.sha256((P1 / "receipt_grocery.txt").read_bytes()).hexdigest()
    _seed(session, "receipt", 2, file_hash=h)
    assert DocumentRepo(session).find_by_hash(h, 1) is None  # the old lookup's miss
    out = _arrive(session, _store(with_pack=True), file_hash=h)
    assert out["document_id"] == "d-old"
    assert [d.id for d in session.query(Document).filter_by(file_hash=h)] == ["d-old"]


def test_a_document_on_an_outdated_schema_version_is_reprocessed(session):
    _seed(session, "receipt", 1)  # the receipt schema is now v2
    repo = DocumentRepo(session)
    assert repo.find_duplicate("h1", 3, {"receipt": 2}.get) is None  # re-extract under v2
    # same number as the ingest version: a new row would collide on the key -> kept
    assert repo.find_duplicate("h1", 1, {"receipt": 2}.get).id == "d-old"


def test_done_document_preferred_and_unregistered_kinds_kept(session):
    _seed(session, "retired_kind", 7, status="failed", doc_id="d-a")
    _seed(session, "receipt", 2, status="done", doc_id="d-b")
    assert DocumentRepo(session).find_duplicate("h1", 1, {"receipt": 2}.get).id == "d-b"


def test_dedupe_stays_inside_the_tenant(session):
    session.add(Tenant(id="t2", name="Other"))
    session.commit()
    _seed(session, "receipt", 2, tenant="t2", doc_id="d-t2")
    out = _arrive(session, _store(with_pack=True))
    assert (out["stage_result"]["status"], out["document_id"]) == ("ok", "d-new")
    set_current_tenant("t2")
    try:
        assert DocumentRepo(session).find_duplicate("h1", 1, {"receipt": 2}.get).id == "d-t2"
    finally:
        set_current_tenant("t1")


# ---------- 4. signed tax charge / credit --------------------------------------


def test_tax_benefit_reduces_the_net_loss():
    _, schema, blocks, res = run(P4 / "income_statement_c.pdf")
    assert res.normalized["income_tax"] == "-1640"
    assert arith(res, blocks, schema)["net_income"].passed  # (7,820) - (1,640) = (6,180)


def test_tax_benefit_read_as_a_charge_blocks():
    _, schema, blocks, res = run(P4 / "income_statement_c.pdf")
    blocks = _retext(res, blocks, "income_tax", "1,640")
    assert _blocking(res, blocks, schema) == {("net_income", "arithmetic_consistency")}


def test_parenthesised_expenses_make_the_parenthesised_tax_a_charge():
    _, schema, blocks, res = run(P4 / "income_statement_d.txt")
    assert arith(res, blocks, schema)["net_income"].passed  # 5,600 + (1,400) = 4,200
    blocks = _retext(res, blocks, "income_tax", "1,400")  # parentheses lost
    assert _blocking(res, blocks, schema) == {("net_income", "arithmetic_consistency")}


def test_tax_credit_under_the_parenthesised_convention():
    _, schema, blocks, res = run(P4 / "income_statement_d.txt")
    blocks = _retext(res, blocks, "income_tax", "350")  # a credit: no parentheses
    blocks = _retext(res, blocks, "net_income", "5,950")
    assert arith(res, blocks, schema)["net_income"].passed
    blocks = _retext(res, blocks, "net_income", "5,250")  # credit treated as a charge
    assert not arith(res, blocks, schema)["net_income"].passed


def test_tax_charge_printed_positive_still_deducts():
    _, schema, blocks, res = run(P4 / "income_statement_a.xlsx")  # 4,770 charge
    assert arith(res, blocks, schema)["net_income"].passed
