"""Phase 4 staging E2E follow-up (2026-12-08): replays of the real staging
checkpoints in tests/fixtures/staging/phase4_*.

All six documents reached ``done`` with 185 / 191 expected fields: the six
misses were each document's only date field (``period_end``; the balance
sheet's ``statement_date``). Root cause, shared by all six: Bedrock cited the
statement's reporting heading as the date ("For the year ended 30 June 2026",
"As at December 31, 2026"). That is the right evidence, but the date
normalizer read only a bare date, so the normalized value was None. Free
narrowing could not help (the date spans three words, none a date on its
own), and as the date fields are optional their ``value_format`` failure was
advisory, so the documents were accepted. The currency declarations
("(In thousands of US dollars)", "(Amounts in pounds sterling)") failed the
same way.
"""
from __future__ import annotations

import json
from dataclasses import replace

import pytest

from praj.engines.extraction import Pointer
from praj.engines.normalize import normalize, normalize_currency, normalize_date
from praj.engines.recovery import narrow_free
from praj.engines.schema_mapping import finalize, result_from_checkpoint
from praj.engines.verifier import is_blocking, verify
from praj.schemas import get_registry
from tests.unit.doc_oracle import ROOT, cx, pack, run

STAGING = ROOT / "tests" / "fixtures" / "staging"
FIX = ROOT / "tests" / "fixtures" / "phase4"
DATE_FIELD = {"balance_sheet": "statement_date"}


def _blocking(res, blocks, schema) -> set[tuple[str, str]]:
    return {(c.field_name, c.check) for c in verify(res, blocks, schema) if is_blocking(c, schema)}


def _report(truth, res, schema):
    return cx.compare(truth, pack(res), actual_kind=schema.kind, tenant="t-alpha")


def _bad(report) -> list:
    return [(r["field"], r["status"]) for r in report["fields"] if r["status"] != "OK"]


def _staged(name: str):
    base = STAGING / f"phase4_{name}"
    blocks = json.loads((base / "parse.json").read_text(encoding="utf-8-sig"))["blocks"]
    ext = json.loads((base / "extract.json").read_text(encoding="utf-8-sig"))
    schema = get_registry().resolve("t-alpha", "income_statement")
    truth = json.loads((FIX / f"{name}.expected.json").read_text(encoding="utf-8"))
    return blocks, ext, schema, finalize(result_from_checkpoint(ext), schema, blocks), truth


# ---------- the staging checkpoints ------------------------------------------------


@pytest.mark.parametrize(("name", "currency"), [
    ("income_statement_c", "USD"),   # Textract, "For the year ended December 31, 2026"
    ("income_statement_d", "GBP"),   # native TXT, "For the year ended 30 June 2026"
])
def test_staging_checkpoint_replays_with_every_expected_field(name, currency):
    blocks, ext, schema, res, truth = _staged(name)
    assert ext["normalized"]["period_end"] is None and ext["normalized"]["currency"] is None
    out = narrow_free(res, schema, blocks)
    # the evidence is unchanged: the heading / declaration lines as cited
    assert out.values["period_end"] == ext["values"]["period_end"]
    assert out.values["currency"] == ext["values"]["currency"]
    assert out.pointers["period_end"] == res.pointers["period_end"]
    assert out.normalized["period_end"] == truth["fields"]["period_end"]
    assert out.normalized["currency"] == currency
    # monetary scale: every amount keeps its printed value ("in thousands" is not applied)
    for k, v in ext["normalized"].items():
        if k not in ("period_end", "currency"):
            assert out.normalized[k] == v, k
    report = _report(truth, out, schema)
    assert report["passed"], _bad(report)
    assert _blocking(out, blocks, schema) == set()


@pytest.mark.parametrize(("fixture", "currency"), [
    ("balance_sheet_a.pdf", "USD"), ("cash_flow_a.csv", "GBP"),
    ("income_statement_a.xlsx", "USD"), ("income_statement_b.txt", "GBP"),
    ("income_statement_c.pdf", "USD"), ("income_statement_d.txt", "GBP"),
])
def test_all_six_documents_read_the_heading_date_and_declared_currency(fixture, currency):
    """Each Phase 4 fixture, with its date field and currency cited as their
    whole printed lines (as Bedrock cited them on staging)."""
    truth, schema, blocks, res = run(FIX / fixture)
    date_field = DATE_FIELD.get(schema.kind, "period_end")
    heading = next(b for b in blocks if b["kind"] == "LINE" and b["text"] != truth["fields"][date_field]
                   and normalize("date", b["text"]).value == truth["fields"][date_field])
    declared = next(b for b in blocks if b["kind"] == "LINE" and normalize_currency(b["text"]).ok)
    pointers = {**res.pointers, date_field: Pointer((heading["id"],), None),
                "currency": Pointer((declared["id"],), None)}
    out = finalize(replace(res, pointers=pointers, values={}, normalized={}), schema, blocks)
    assert out.values[date_field] == heading["text"]
    assert out.normalized[date_field] == truth["fields"][date_field]
    assert (out.values["currency"], out.normalized["currency"]) == (declared["text"], currency)
    report = _report(truth, out, schema)
    assert report["passed"], _bad(report)
    assert _blocking(out, blocks, schema) == set()


# ---------- the validation gap: a present, unreadable value ------------------------


def _with_heading(text: str):
    blocks, _, schema, res, _ = _staged("income_statement_d")
    bid = res.pointers["period_end"].block_ids[0]
    blocks = [{**b, "text": text} if b["id"] == bid else b for b in blocks]
    return blocks, schema, finalize(replace(res, values={}, normalized={}), schema, blocks)


@pytest.mark.parametrize("heading", [
    "For the year ended 03/04/2026",                 # day / month ambiguous: no guess
    "For the years ended 30 June 2026 and 2025",     # comparative heading
    "For the period from 1 January 2026 to 30 June 2026",
])
def test_a_labelled_heading_whose_date_cannot_be_read_blocks(heading):
    blocks, schema, res = _with_heading(heading)
    assert not schema.fields["period_end"].required
    out = narrow_free(res, schema, blocks)
    assert out.values["period_end"] == heading  # kept as evidence, not withdrawn
    assert ("period_end", "value_format") in _blocking(out, blocks, schema)


def test_an_optional_value_citing_no_evidence_for_its_field_is_withdrawn():
    blocks, _, schema, res, _ = _staged("income_statement_d")
    company = res.pointers["company_name"]
    wrong = finalize(replace(res, pointers={**res.pointers, "currency": company},
                             values={}, normalized={}), schema, blocks)
    assert ("currency", "value_format") in _blocking(wrong, blocks, schema)
    out = narrow_free(wrong, schema, blocks)
    assert "currency" not in out.pointers
    assert _blocking(out, blocks, schema) == set()


def test_a_required_field_is_never_withdrawn():
    blocks, _, schema, res, _ = _staged("income_statement_d")
    wrong = finalize(replace(res, pointers={**res.pointers, "revenue": res.pointers["company_name"]},
                             values={}, normalized={}), schema, blocks)
    out = narrow_free(wrong, schema, blocks)
    assert "revenue" in out.pointers
    assert any(f == "revenue" for f, _ in _blocking(out, blocks, schema))


def test_an_absent_optional_date_is_still_fine():
    blocks, _, schema, res, _ = _staged("income_statement_d")
    pointers = {k: v for k, v in res.pointers.items() if k not in ("period_end", "currency")}
    out = finalize(replace(res, pointers=pointers, values={}, normalized={}), schema, blocks)
    assert _blocking(out, blocks, schema) == set()


# ---------- normalization -------------------------------------------------------------


@pytest.mark.parametrize(("text", "iso"), [
    ("For the year ended 30 June 2026", "2026-06-30"),
    ("For the year ended December 31, 2026", "2026-12-31"),
    ("As at December 31, 2026", "2026-12-31"),
    ("As of December 31, 2026", "2026-12-31"),
    ("At 31 December 2026", "2026-12-31"),
    ("For the period ended 31 March 2026", "2026-03-31"),
    ("Three months ended 30 September 2026", "2026-09-30"),
    ("For the six-month period ended 30 June 2026", "2026-06-30"),
    ("For the 52 weeks ended 2 January 2027", "2027-01-02"),
    ("Fiscal year ending 2026-06-30", "2026-06-30"),
    ("(For the year ended 31 December 2026)", "2026-12-31"),
    ("Year ended 31/12/2026", "2026-12-31"),
])
def test_reporting_headings_give_their_date(text, iso):
    assert normalize_date(text).value == iso


@pytest.mark.parametrize("text", [
    "For the year ended 03/04/2026",
    "For the years ended December 31, 2026 and 2025",
    "For the period from 1 January 2026 to 30 June 2026",
    "Date: 2026-12-01",           # a label is not a heading: narrowing handles it
    "Due on receipt",
])
def test_no_date_is_guessed(text):
    assert not normalize_date(text).ok


def test_an_ambiguous_heading_date_follows_the_tenant_date_order():
    assert normalize_date("For the year ended 03/04/2026").ambiguous
    assert normalize_date("For the year ended 03/04/2026", date_order="DMY").value == "2026-04-03"


@pytest.mark.parametrize(("text", "code"), [
    ("(In thousands of US dollars)", "USD"),
    ("(Amounts in pounds sterling)", "GBP"),
    ("Amounts in thousands of euros", "EUR"),
    ("(Expressed in millions of Canadian dollars)", "CAD"),
    ("All amounts are stated in U.S. dollars", "USD"),
    ("USD '000", "USD"), ("(£'000)", "GBP"), ("€ millions", "EUR"),
    ("USD", "USD"), ("USD ($)", "USD"), ("£", "GBP"),
])
def test_currency_declarations_give_their_code(text, code):
    assert normalize_currency(text).value == code


@pytest.mark.parametrize("text", [
    "In thousands of dollars", "(Amounts in pounds)", "$", "$15.00", "In thousands",
])
def test_a_currency_that_is_not_named_is_not_guessed(text):
    assert not normalize_currency(text).ok


def test_the_declared_scale_is_never_applied_to_amounts():
    assert normalize_currency("(In thousands of US dollars)").value == "USD"
    assert normalize("money", "18,450").value == "18450"
    assert normalize("money", "(7,670)").value == "-7670"


# ---------- a fresh staging retest despite per-tenant dedupe -------------------------


@pytest.mark.parametrize("fixture", sorted(
    p.name for p in FIX.iterdir() if not p.name.endswith(".json")))
def test_retest_copies_change_the_hash_but_not_the_parsed_text(fixture):
    import hashlib

    from scripts.make_retest_copies import _texts, variant
    path = FIX / fixture
    data = path.read_bytes()
    one, two = (variant(data, path.suffix.lower(), n) for n in (1, 2))
    assert len({hashlib.sha256(x).digest() for x in (data, one, two)}) == 3
    assert _texts(one, path) == _texts(two, path) == _texts(data, path)


def test_retest_copies_refuse_a_format_they_cannot_vary_safely():
    from scripts.make_retest_copies import variant
    with pytest.raises(ValueError):
        variant(b"\x89PNG", ".png", 1)
