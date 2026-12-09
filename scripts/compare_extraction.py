"""Field-by-field comparison of an evidence pack against a ground-truth sidecar.

Usage:
    python scripts/compare_extraction.py <expected.json> <evidence.json>
        [--actual-kind KIND] [--tenant TENANT] [--out report.json]

<evidence.json> is the export_evidence checkpoint test-e2e.ps1 downloads
({"values": {...}, "pointers": {...}}). Values are compared with the
pipeline's own normalizers, typed by the schema registry, so "$536.25" ==
"536.25" and "Dec 1, 2026" == "2026-12-01", but ".25" != "536.25".

Status per expected field: OK | MISSING | WRONG | NO_EVIDENCE.
Extracted keys the sidecar does not list are reported as EXTRA (informational).
Exit 0 = no MISSING/WRONG/NO_EVIDENCE and kind matches; 1 = defects; 2 = usage.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from praj.engines.normalize import normalize
from praj.engines.schema_mapping import parse_table_key, spec_for, table_key
from praj.schemas import LINE_ITEMS, get_registry

_TOKENS = re.compile(r"[a-z0-9]+")


def _field_kind(schema, name: str) -> str:
    spec = spec_for(name, schema)
    return spec.kind if spec is not None else "free_text"


def same(kind: str, want: str, got: object) -> bool:
    if kind in ("money", "number", "date", "percent", "count", "quantity"):
        a, b = normalize(kind, want), normalize(kind, str(got))
        if not (a.ok and b.ok):
            return False
        if kind == "date":
            return a.value == b.value
        return Decimal(a.value) == Decimal(b.value)
    # identifier / free_text / enum: case-, whitespace- and punctuation-insensitive
    if _TOKENS.findall(want.lower()) == _TOKENS.findall(str(got).lower()):
        return True
    # PII masked at parse ("Refund to card [CREDIT_DEBIT_NUMBER]"): the truth
    # file holds the raw text; it matches when masking it gives the stored value.
    from praj.security import detect, mask
    return "[" in str(got) and mask(want, detect(want)).lower() == str(got).lower()


def compare(expected: dict, evidence: dict, *, actual_kind: str | None, tenant: str) -> dict:
    kind = expected["kind"]
    schema = get_registry().resolve(tenant, kind)
    values = evidence.get("values") or {}  # verbatim literals (evidence)
    pointers = evidence.get("pointers") or {}
    # The pipeline's canonical output (persisted as record.normalized): label-free
    # and typed; None = the literal did not normalize. Packs exported before
    # Carry no "normalized", so the literal is evaluated instead.
    normalized = evidence.get("normalized")

    def canonical(name: str) -> object:
        return normalized.get(name) if isinstance(normalized, dict) and name in normalized else values.get(name)

    want: dict[str, str] = dict(expected.get("fields") or {})
    # Ground-truth tables: "line_items" (legacy key) plus "tables": {name: rows}.
    tables = {LINE_ITEMS: expected.get("line_items") or [], **(expected.get("tables") or {})}
    for table, table_rows in tables.items():
        for i, row in enumerate(table_rows):
            for col, v in row.items():
                want[table_key(table, i, col)] = v

    rows = []
    for name, w in want.items():
        k = _field_kind(schema, name)
        literal = values.get(name)
        if literal in (None, ""):
            status, got = "MISSING", None
        else:
            got = canonical(name)
            if got is None or not same(k, str(w), got):
                status = "WRONG"
            elif not (pointers.get(name) or {}).get("block_ids"):
                status = "NO_EVIDENCE"
            else:
                status = "OK"
        rows.append({"field": name, "type": k, "status": status, "expected": w,
                     "extracted": got, "literal": literal})

    # Extras are informational. canonical None = the pipeline rejected the cited
    # literal as invalid for the field's type (e.g. an amount cited as currency).
    extra = {n: {"value": canonical(n), "literal": v} for n, v in values.items() if n not in want}
    got: dict[str, set[int]] = {}
    for n in values:
        if (cell := parse_table_key(n, schema)) is not None:
            got.setdefault(cell[0], set()).add(cell[1])
    row_counts = {t: {"expected": len(r), "extracted": len(got.get(t, ()))}
                  for t, r in tables.items() if r or got.get(t)}
    defects = [r for r in rows if r["status"] != "OK"]
    kind_ok = actual_kind is None or actual_kind == kind
    return {
        "kind": {"expected": kind, "actual": actual_kind, "ok": kind_ok},
        "summary": {
            "fields_expected": len(rows),
            "ok": len(rows) - len(defects),
            "missing": sum(r["status"] == "MISSING" for r in rows),
            "wrong": sum(r["status"] == "WRONG" for r in rows),
            "no_evidence": sum(r["status"] == "NO_EVIDENCE" for r in rows),
            "extra": len(extra),
            "extra_rejected": sum(e["value"] is None for e in extra.values()),
            "line_items": {"expected": len(tables[LINE_ITEMS]),
                           "extracted": len(got.get(LINE_ITEMS, ()))},
            "tables": row_counts,
        },
        "passed": not defects and kind_ok,
        "fields": rows,
        "extra": extra,
    }


def _print(report: dict) -> None:
    k, s = report["kind"], report["summary"]
    print(f"kind: expected={k['expected']} actual={k['actual']} {'OK' if k['ok'] else 'MISMATCH'}")
    print(f"{'FIELD':32} {'STATUS':12} {'EXPECTED':28} EXTRACTED  [source literal]")
    for r in report["fields"]:
        got = "" if r["extracted"] is None else str(r["extracted"])
        src = f"  [{r['literal']}]" if r["literal"] not in (None, "") and str(r["literal"]) != got else ""
        print(f"{r['field']:32} {r['status']:12} {str(r['expected'])[:28]:28} {got[:40]}{src[:44]}")
    for n, e in report["extra"].items():
        tag, shown = ("EXTRA", str(e["value"])) if e["value"] is not None else ("REJECTED", "(invalid for field type)")
        print(f"{n:32} {tag:12} {'':28} {shown[:40]}  [{str(e['literal'])[:40]}]")
    print(
        f"=> {s['ok']}/{s['fields_expected']} OK, missing={s['missing']} wrong={s['wrong']} "
        f"no_evidence={s['no_evidence']} extra={s['extra']} rejected={s['extra_rejected']} "
        f"line_items={s['line_items']['extracted']}/{s['line_items']['expected']} "
        f"{'PASS' if report['passed'] else 'FAIL'}"
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("expected")
    ap.add_argument("evidence")
    ap.add_argument("--actual-kind")
    ap.add_argument("--tenant", default="__default__")
    ap.add_argument("--out")
    a = ap.parse_args(argv)
    expected = json.loads(Path(a.expected).read_text("utf-8-sig"))
    evidence = json.loads(Path(a.evidence).read_text("utf-8-sig"))
    report = compare(expected, evidence, actual_kind=a.actual_kind, tenant=a.tenant)
    _print(report)
    if a.out:
        Path(a.out).write_text(json.dumps(report, indent=2, default=str), "utf-8")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
