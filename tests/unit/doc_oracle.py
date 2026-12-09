"""Oracle extraction over real fixture documents (Phases 2-4).

Same method as tests/unit/test_phase1_documents.py, generalised to every
declared table: the fixture is parsed by the production native parser; for
each ground-truth value the oracle cites the smallest piece of parsed
evidence that holds it (as Bedrock is instructed to); the result goes
through the production mapping, verifier and accuracy scorer. Table rows are
matched in document order (tables in the order the ground truth lists them).
"""
from __future__ import annotations

import importlib.util
import json
from collections import defaultdict
from pathlib import Path

from praj.engines.extraction import Pointer, StubExtractor
from praj.engines.native_formats import MIME_BY_EXT, parse_document
from praj.engines.normalize import NIL_DASHES, normalize
from praj.engines.schema_mapping import finalize, spec_for, table_key, value_labels
from praj.engines.verifier import verify
from praj.schemas import FieldSpec, get_registry

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("cx", ROOT / "scripts" / "compare_extraction.py")
cx = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cx)  # type: ignore[union-attr]

_NUMERIC = ("money", "number", "date", "percent", "count", "quantity")


def spans(blocks: list[dict], cells_only: bool = False) -> list[tuple]:
    """Citable evidence in reading order: (position, block_ids, join, text, line_text)."""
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


def matches(spec: FieldSpec | None, text: str, want: str) -> bool:
    kind = spec.kind if spec else "free_text"
    if text.strip() in NIL_DASHES:
        return False  # a printed nil: the truth files leave those cells out
    norm = normalize(kind, text, labels=value_labels(spec),
                     allowed=spec.allowed_values if spec else (),
                     dr_cr=spec.dr_cr if spec else "")
    if not norm.ok:
        return False
    if kind in _NUMERIC:
        return cx.same(kind, want, norm.value)
    return cx._TOKENS.findall(str(norm.value).lower()) == cx._TOKENS.findall(want.lower())


def oracle(blocks: list[dict], truth: dict, schema) -> dict[str, Pointer]:
    ptrs: dict[str, Pointer] = {}
    all_spans = spans(blocks)
    for name, want in truth["fields"].items():
        spec = schema.fields[name]
        hits = [s for s in all_spans if matches(spec, s[3], want)]
        assert hits, f"{name}={want!r}: no evidence for it in the parsed document"
        labelled = [s for s in hits if any(lbl in s[4].lower() for lbl in spec.neighbour_labels)]
        # a line that is exactly the value first, then the tightest word span
        best = min(labelled or hits,
                   key=lambda s: (0 if s[3] == s[4] else s[0][2] or 99, s[0]))
        ptrs[name] = Pointer(best[1], best[2])
    rows = spans(blocks, cells_only=any(b["kind"] == "CELL" for b in blocks))
    cursor = (-1, -1, -1)
    tables = {"line_items": truth.get("line_items") or [], **(truth.get("tables") or {})}
    for table, table_rows in tables.items():
        for i, row in enumerate(table_rows):
            for col, want in row.items():
                key = table_key(table, i, col)
                spec = spec_for(key, schema)
                hit = next((s for s in rows if s[0] > cursor and matches(spec, s[3], want)), None)
                assert hit, f"{key}={want!r}: no evidence after the previous cell"
                ptrs[key] = Pointer(hit[1], hit[2])
                cursor = (hit[0][0], hit[0][1] + max(hit[0][2], 1) - 1, 99)
    return ptrs


def run(path: Path, tenant: str = "t-oracle", *, masked: bool = False):
    """``masked``: run on PII-masked blocks, as production does for PII kinds."""
    truth = json.loads(path.with_name(path.stem + ".expected.json").read_text(encoding="utf-8"))
    schema = get_registry().resolve(tenant, truth["kind"])
    blocks, _ = parse_document(path.read_bytes(), mime_type=MIME_BY_EXT[path.suffix],
                               filename=path.name)
    if masked:
        from praj.security import mask_blocks
        blocks = mask_blocks(blocks)
    res = finalize(StubExtractor(pointers=oracle(blocks, truth, schema)).extract(
        blocks, kind=schema.kind), schema, blocks)
    return truth, schema, blocks, res


def pack(res) -> dict:
    return {"values": res.values, "normalized": res.normalized,
            "pointers": {k: {"block_ids": list(p.block_ids), "join": p.join}
                         for k, p in res.pointers.items()}}


def arith(res, blocks, schema) -> dict:
    """Arithmetic checks keyed by target; further instances on the same
    target are keyed ``target#2``, ``target#3`` in rule order."""
    out: dict = {}
    for c in verify(res, blocks, schema):
        if c.check != "arithmetic_consistency":
            continue
        key, n = c.field_name, 1
        while key in out:
            n += 1
            key = f"{c.field_name}#{n}"
        out[key] = c
    return out


def tamper(path: Path, old: str, new: str, tmp_path: Path) -> Path:
    """Copy of a fixture with ``old`` replaced in the document and its truth."""
    data = path.read_bytes()
    assert old.encode() in data, f"{old!r} not in {path.name}"
    out = tmp_path / path.name
    out.write_bytes(data.replace(old.encode(), new.encode()))
    truth = path.with_name(path.stem + ".expected.json").read_text(encoding="utf-8")
    out.with_name(out.stem + ".expected.json").write_text(truth.replace(old, new),
                                                          encoding="utf-8")
    return out
