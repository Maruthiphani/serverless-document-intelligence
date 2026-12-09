"""Phase 1 (doc-type expansion): receipts, purchase orders, credit notes,
debit notes and quotations on real fixture documents.

Each fixture in tests/fixtures/phase1 (written by
scripts/make_phase1_fixtures.py) is parsed by the production native parser.
An oracle extractor cites, for every ground-truth value, the smallest piece
of parsed evidence that holds it (as Bedrock is instructed to); the result
then goes through the production mapping, verifier and accuracy scorer.
That validates, against the original documents, that the parser preserves
every value, the schemas accept them, the evidence checks pass and the
document arithmetic reconciles. The staging E2E runs the same documents
through the real model.
"""
from __future__ import annotations

import importlib.util
import json
from collections import defaultdict
from dataclasses import replace
from pathlib import Path

import pytest

from praj.engines.extraction import Pointer, StubExtractor
from praj.engines.native_formats import MIME_BY_EXT, parse_document
from praj.engines.normalize import normalize
from praj.engines.schema_mapping import finalize, spec_for, table_key, value_labels
from praj.engines.verifier import is_blocking, rules_not_evaluated, verify
from praj.schemas import FieldSpec, SchemaRegistry, get_registry
from praj.schemas.registry import SchemaExtension

ROOT = Path(__file__).resolve().parents[2]
FIX = ROOT / "tests" / "fixtures" / "phase1"
_spec = importlib.util.spec_from_file_location("cx", ROOT / "scripts" / "compare_extraction.py")
cx = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cx)  # type: ignore[union-attr]

NATIVE = sorted(p for p in FIX.iterdir() if p.suffix not in (".json", ".png"))
_NUMERIC = ("money", "number", "date", "percent", "count", "quantity")


# ---------- oracle extraction ------------------------------------------------


def _spans(blocks: list[dict], cells_only: bool = False) -> list[tuple]:
    """Citable evidence in reading order: (position, block_ids, join, text, line_text).

    position = (line index, first word/column, width) -- whole LINEs sort
    before their own word spans."""
    order = {b["id"]: i for i, b in enumerate(blocks) if b["kind"] == "LINE"}
    line_text = {b["id"]: b["text"] for b in blocks if b["kind"] == "LINE"}
    words: dict[str, list[dict]] = defaultdict(list)
    out = []
    for b in blocks:
        if b["kind"] == "WORD":
            words[b["parent"]].append(b)
        elif b["kind"] == "CELL":
            out.append(((order[b["parent"]], b["col"], 1), (b["id"],), None, b["text"],
                        line_text[b["parent"]]))
    if cells_only:
        return sorted(out)
    for lid, i in order.items():
        out.append(((i, 0, 0), (lid,), None, line_text[lid], line_text[lid]))
        ws = words[lid]
        for s in range(len(ws)):
            for e in range(s + 1, len(ws) + 1):
                ids = tuple(w["id"] for w in ws[s:e])
                out.append(((i, s + 1, e - s), ids, "concat_whitespace" if e - s > 1 else None,
                            " ".join(w["text"] for w in ws[s:e]), line_text[lid]))
    return sorted(out)


def _matches(spec: FieldSpec | None, text: str, want: str) -> bool:
    kind = spec.kind if spec else "free_text"
    norm = normalize(kind, text, labels=value_labels(spec),
                     allowed=spec.allowed_values if spec else ())
    if not norm.ok:
        return False
    if kind in _NUMERIC:
        return cx.same(kind, want, norm.value)
    return cx._TOKENS.findall(str(norm.value).lower()) == cx._TOKENS.findall(want.lower())


def _oracle(blocks: list[dict], truth: dict, schema) -> dict[str, Pointer]:
    ptrs: dict[str, Pointer] = {}
    spans = _spans(blocks)
    for name, want in truth["fields"].items():
        spec = schema.fields[name]
        hits = [s for s in spans if _matches(spec, s[3], want)]
        assert hits, f"{name}={want!r}: no evidence for it in the parsed document"
        labelled = [s for s in hits if any(lbl in s[4].lower() for lbl in spec.neighbour_labels)]
        best = min(labelled or hits, key=lambda s: (s[0][2] or 99, s[0]))
        ptrs[name] = Pointer(best[1], best[2])
    rows = _spans(blocks, cells_only=any(b["kind"] == "CELL" for b in blocks))
    cursor = (-1, -1, -1)
    for i, row in enumerate(truth["line_items"]):
        for col, want in row.items():
            key = table_key("line_items", i, col)
            spec = spec_for(key, schema)
            hit = next((s for s in rows if s[0] > cursor and _matches(spec, s[3], want)), None)
            assert hit, f"{key}={want!r}: no evidence after the previous cell"
            ptrs[key] = Pointer(hit[1], hit[2])
            # the next column must start after this cell's last word
            cursor = (hit[0][0], hit[0][1] + max(hit[0][2], 1) - 1, 99)
    return ptrs


def _run(path: Path):
    truth = json.loads(path.with_name(path.stem + ".expected.json").read_text(encoding="utf-8"))
    schema = get_registry().resolve("t-phase1", truth["kind"])
    blocks, _ = parse_document(path.read_bytes(), mime_type=MIME_BY_EXT[path.suffix],
                               filename=path.name)
    res = finalize(StubExtractor(pointers=_oracle(blocks, truth, schema)).extract(
        blocks, kind=schema.kind), schema, blocks)
    return truth, schema, blocks, res


def _pack(res) -> dict:
    return {"values": res.values, "normalized": res.normalized,
            "pointers": {k: {"block_ids": list(p.block_ids), "join": p.join}
                         for k, p in res.pointers.items()}}


def _arith(res, blocks, schema) -> dict:
    return {c.field_name: c for c in verify(res, blocks, schema)
            if c.check == "arithmetic_consistency"}


# ---------- per-document validation -----------------------------------------

# Rule targets that cannot run because the document does not print a value
# they need -- reported downstream as "not evaluated", never as passed.
NOT_EVALUATED = {"receipt_grocery": [], "receipt_eshop": [
    "line_items[0].amount", "line_items[1].amount", "change_due"]}  # no unit prices printed
# receipt_eshop prints a VAT-INCLUSIVE total (subtotal 29.99, "includes VAT
# 5.00", total 29.99): correct for that receipt, which is why the receipt
# total rule is advisory -- recorded, never blocking.
ADVISORY_FAILS = {"receipt_eshop": [(
    "total_amount", "total_amount != sum(subtotal, -?discount_amount, ?tax_amount, ?tip_amount)")]}


@pytest.mark.parametrize("path", NATIVE, ids=lambda p: p.name)
def test_document_extracts_verifies_and_reconciles(path: Path):
    truth, schema, blocks, res = _run(path)
    report = cx.compare(truth, _pack(res), actual_kind=truth["kind"], tenant="t-phase1")
    assert report["passed"], [r for r in report["fields"] if r["status"] != "OK"]
    assert report["summary"]["line_items"]["extracted"] == len(truth["line_items"])

    checks = verify(res, blocks, schema)
    assert [(c.field_name, c.check, c.reason) for c in checks if is_blocking(c, schema)] == []
    arith = [c for c in checks if c.check == "arithmetic_consistency"]
    assert [(c.field_name, c.reason) for c in arith if not c.passed] == \
        ADVISORY_FAILS.get(path.stem, [])
    # every priced row (qty x price), the line sum and the total -- plus change on cash receipts
    priced = sum("unit_price" in row for row in truth["line_items"])
    evaluated = priced + 2 + ("change_due" in truth["fields"])
    assert len(arith) == evaluated
    assert rules_not_evaluated(res, blocks, schema) == NOT_EVALUATED.get(
        path.stem, ["change_due"] if schema.kind == "receipt" else [])


def test_every_phase1_kind_has_a_fixture_with_ground_truth():
    kinds = {json.loads(p.read_text(encoding="utf-8"))["kind"] for p in FIX.glob("*.expected.json")}
    assert kinds == {"receipt", "purchase_order", "credit_note", "debit_note", "quotation"}
    assert (FIX / "receipt_cafe.png").exists()  # image path: Textract, staging E2E only


# ---------- document-specific arithmetic ------------------------------------


def _tamper(path: Path, old: str, new: str, tmp_path: Path) -> Path:
    data = path.read_bytes()
    assert old.encode() in data
    out = tmp_path / path.name
    out.write_bytes(data.replace(old.encode(), new.encode()))
    truth = path.with_name(path.stem + ".expected.json").read_text(encoding="utf-8")
    out.with_name(out.stem + ".expected.json").write_text(truth.replace(old, new),
                                                          encoding="utf-8")
    return out


def test_credit_note_total_that_does_not_reconcile_blocks(tmp_path):
    _, schema, blocks, res = _run(_tamper(FIX / "credit_note_b.pdf", "550.80", "505.80", tmp_path))
    fails = [(c.field_name, c.check) for c in verify(res, blocks, schema) if is_blocking(c, schema)]
    assert fails == [("total_amount", "arithmetic_consistency")]


def test_credit_note_signs_compare_by_magnitude():
    # credit_note_b prints positive lines and a negative "(550.80)" total
    _, schema, blocks, res = _run(FIX / "credit_note_b.pdf")
    assert res.normalized["total_amount"] == "-550.80"
    signed = replace(schema, consistency_rules=tuple(
        replace(r, magnitude=False) for r in schema.consistency_rules))
    assert [c.field_name for c in verify(res, blocks, signed) if is_blocking(c, signed)] == [
        "total_amount"]
    assert not [c for c in verify(res, blocks, schema) if is_blocking(c, schema)]


def test_purchase_order_total_includes_freight_and_tax():
    truth, schema, blocks, res = _run(FIX / "purchase_order_a.pdf")
    arith = _arith(res, blocks, schema)
    assert arith["subtotal"].passed and arith["total_amount"].passed
    # the v1 rule (total = sum of lines) was wrong for any PO with tax or freight
    assert sum(float(i["amount"]) for i in truth["line_items"]) != float(
        truth["fields"]["total_amount"])


def test_receipt_discount_and_change_rules(tmp_path):
    _, schema, blocks, res = _run(FIX / "receipt_grocery.txt")
    arith = _arith(res, blocks, schema)
    assert arith["total_amount"].passed  # 23.84 - 1.50 (printed "-1.50") + 1.79
    assert arith["change_due"].passed    # 30.00 - 24.13
    _, schema, blocks, res = _run(_tamper(FIX / "receipt_grocery.txt", "5.87", "6.87", tmp_path))
    change = _arith(res, blocks, schema)["change_due"]
    assert (change.passed, change.severity) == (False, "advisory")


def test_optional_operand_absent_still_evaluates_required_absent_does_not():
    _, schema, blocks, res = _run(FIX / "quotation_a.html")
    for name in ("tax_amount", "discount_amount"):
        res.pointers.pop(name)
    assert _arith(res, blocks, schema)["total_amount"].passed is False  # evaluated: mismatch shown
    res.pointers.pop("subtotal")
    assert "total_amount" in rules_not_evaluated(res, blocks, schema)


# ---------- evidence: issuing party ----------------------------------------


def _cite(res, field: str, block: dict) -> None:
    res.pointers[field] = Pointer((block["id"],), None)
    res.values[field] = res.normalized[field] = block["text"]


def test_receipt_merchant_cited_from_an_item_line_fails():
    _, schema, blocks, res = _run(FIX / "receipt_grocery.txt")
    # drop the "Store 0217" line so only header-entity evidence can satisfy B2
    blocks = [b for b in blocks if not b.get("text", "").startswith("Store")
              and not b.get("parent", "").startswith("b5")]
    good = [(c.check, c.passed) for c in verify(res, blocks, schema)
            if c.field_name == "merchant_name"]
    assert ("header_entity", True) in good
    item = next(b for b in blocks if b["kind"] == "LINE" and b["text"].startswith("BANANAS"))
    _cite(res, "merchant_name", next(b for b in blocks if b.get("parent") == item["id"]))
    fails = [(c.field_name, c.check) for c in verify(res, blocks, schema) if is_blocking(c, schema)]
    assert fails == [("merchant_name", "label_proximity")]


def test_credit_note_vendor_cited_from_customer_section_fails():
    _, schema, blocks, res = _run(FIX / "credit_note_b.pdf")
    _cite(res, "vendor_name", next(b for b in blocks if b["text"] == "Lakeside Logistics LLC"
                                   and b["kind"] == "LINE"))
    res.pointers.pop("customer_name")
    fails = [(c.field_name, c.check) for c in verify(res, blocks, schema) if is_blocking(c, schema)]
    assert fails == [("vendor_name", "entity_role")]


@pytest.mark.parametrize(("name", "field"), [
    ("quotation_a.html", "vendor_name"), ("debit_note_a.xlsx", "issuer_name"),
    ("receipt_eshop.eml", "merchant_name"), ("credit_note_a.docx", "vendor_name"),
])
def test_unlabelled_letterhead_issuer_passes(name: str, field: str):
    _, schema, blocks, res = _run(FIX / name)
    got = [(c.check, c.passed) for c in verify(res, blocks, schema) if c.field_name == field]
    assert all(ok for _, ok in got) and got, got


# ---------- registry / classification --------------------------------------


def test_new_kinds_are_registered_with_categories_and_titles_in_descriptions():
    reg = get_registry()
    want = {"receipt": ("receipt:v2", "accounting", "receipt"),
            "purchase_order": ("purchase_order:v2", "procurement", "purchase order"),
            "credit_note": ("credit_note:v1", "accounting", "credit note"),
            "debit_note": ("debit_note:v1", "accounting", "debit note"),
            "quotation": ("quotation:v1", "procurement", "quotation")}
    for kind, (sid, cat, title) in want.items():
        s = reg.resolve("t-any", kind)
        assert (s.schema_id, s.category) == (sid, cat)
        assert title in s.description.lower()
    assert reg.resolve("t-any", "invoice").schema_id == "invoice:v1"


def test_tenant_extension_on_new_kind_is_isolated():
    reg = SchemaRegistry()
    reg.register("__default__", get_registry().get("__default__", "credit_note"))
    reg.register_extension("t-a", SchemaExtension(kind="credit_note", version=2, fields={
        "credit_reason_code": FieldSpec("credit_reason_code", "relaxed", "identifier",
                                        required=False)}))
    assert "credit_reason_code" in reg.resolve("t-a", "credit_note").fields
    assert "credit_reason_code" not in reg.resolve("t-b", "credit_note").fields


# ---------- staging follow-up: real Bedrock/Textract output -----------------
# tests/fixtures/staging/phase1_receipt_{grocery,cafe}: parse + extract
# checkpoints of the two receipts staging sent to review (E2E 2026-12-07).

STAGING = ROOT / "tests" / "fixtures" / "staging"


def _staged(name: str):
    from praj.engines.schema_mapping import result_from_checkpoint
    base = STAGING / f"phase1_{name}"
    blocks = json.loads((base / "parse.json").read_text(encoding="utf-8-sig"))["blocks"]
    schema = get_registry().resolve("t-alpha", "receipt")
    res = finalize(result_from_checkpoint(json.loads(
        (base / "extract.json").read_text(encoding="utf-8-sig"))), schema, blocks)
    truth = json.loads((FIX / f"{name}.expected.json").read_text(encoding="utf-8"))
    return blocks, schema, res, truth


def _ctx(blocks, schema):
    from praj.engines.recovery import RecoveryContext
    from praj.observability import CostLedger
    return RecoveryContext("t-alpha", "doc", schema, blocks, extractor=None,
                           ledger=CostLedger(document_id="doc", tenant_id="t-alpha"),
                           spend_cap_cents=100)


def _ladder(blocks, schema, res):
    from praj.engines.recovery import run_ladder
    return run_ladder(_ctx(blocks, schema), res, verify(res, blocks, schema))


def _remap(blocks, schema, res):
    from praj.engines.recovery import _schema_remap
    return _schema_remap(_ctx(blocks, schema), finalize(res, schema, blocks))


def test_staging_grocery_receipt_whole_line_citations_recover_for_free():
    blocks, schema, res, truth = _staged("receipt_grocery")
    # the model cited whole lines ("SUBTOTAL 23.84", item rows) for every value
    # 17 strict fields, plus (Phase 4) 5 optional ones: present but unreadable now blocks
    assert len([c for c in verify(res, blocks, schema) if is_blocking(c, schema)]) == 22
    out = _ladder(blocks, schema, res)
    assert (out.passed, out.strategy) == (True, "schema_remap")  # no paid step
    report = cx.compare(truth, _pack(out.result), actual_kind="receipt", tenant="t-alpha")
    assert report["passed"], [r for r in report["fields"] if r["status"] != "OK"]


def test_staging_cafe_receipt_date_with_time_verifies_first_time():
    blocks, schema, res, truth = _staged("receipt_cafe")
    assert res.values["transaction_date"] == "Dec 02, 2026 08:41 AM"
    assert res.normalized["transaction_date"] == "2026-12-02"
    assert res.normalized["receipt_number"] == "A-1093"  # "Order #A-1093"
    assert [c for c in verify(res, blocks, schema) if is_blocking(c, schema)] == []
    assert cx.compare(truth, _pack(res), actual_kind="receipt", tenant="t-alpha")["passed"]


@pytest.mark.parametrize(("text", "want"), [
    ("Dec 02, 2026 08:41 AM", "2026-12-02"), ("2026-11-18 14:32", "2026-11-18"),
    ("2026-11-18T14:32:00Z", "2026-11-18"), ("27 Nov 2026, 10:05", "2026-11-27"),
    ("2026-11-18 14:32 Rcpt 0217-03-58841", None), ("14:32", None),
])
def test_date_ignores_a_trailing_time_of_day_only(text: str, want: str | None):
    assert normalize("date", text).value == want


def test_text_row_narrowing_needs_the_row_arithmetic_to_hold():
    blocks, schema, res, _ = _staged("receipt_grocery")
    row = next(b for b in blocks if b.get("kind") == "LINE" and b["text"].startswith("EGGS"))
    blocks = [{**b, "text": "9.99"} if b.get("parent") == row["id"] and b["text"] == "7.58" else b
              for b in blocks]  # amount no longer = 2 x 3.79
    out = _remap(blocks, schema, res)
    assert out.pointers["line_items[2].amount"].block_ids == (row["id"],)  # untouched
    assert out.pointers["line_items[1].amount"].block_ids != (row["id"],)  # other rows narrowed


def test_shared_line_narrowing_is_refused_when_ambiguous():
    blocks, schema, res, _ = _staged("receipt_grocery")
    # without its "Rcpt" label the date line leaves two unclaimed words for
    # receipt_number ("14:32", "0217-03-58841") -> no guess
    blocks = [{**b, "text": "No"} if b.get("text") == "Rcpt" else b for b in blocks]
    out = _remap(blocks, schema, res)
    assert out.values["receipt_number"].startswith("2026-11-18")  # whole line kept
    assert out.values["payment_method"] == "CASH"  # the unambiguous shared line still narrows
