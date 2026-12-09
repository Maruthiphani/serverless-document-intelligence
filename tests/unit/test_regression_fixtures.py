"""Regression suite fixtures (scripts/make_regression_fixtures.py): every
native fixture parses locally and shows every ground-truth value; image and
scanned fixtures open with the manifest's page count; every truth satisfies
the registry's consistency rules. No Textract / AWS."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "tests" / "fixtures" / "regression" / "manifest.csv"

pytestmark = pytest.mark.skipif(not MANIFEST.exists(), reason="regression fixtures not generated")


def _gen():
    sys.path.insert(0, str(ROOT / "scripts"))
    return importlib.import_module("make_regression_fixtures")


def test_regression_fixtures_parse_and_match_truth():
    pytest.importorskip("PIL")
    gen = _gen()
    rows = gen.manifest()
    assert rows
    problems = [p for r in rows for p in gen.check(r)]
    problems += [f"{r['file']}: {v}" for r in rows
                 for v in gen._rule_violations(json.loads(
                     (gen.OUT / r["file"]).with_suffix(".expected.json").read_text("utf-8")))]
    assert not problems, "\n".join(problems[:40])


def test_rule_check_catches_a_broken_truth():
    gen = _gen()
    t = json.loads((gen.OUT / gen.manifest()[0]["file"]).with_suffix(".expected.json").read_text("utf-8"))
    t["line_items"][0]["amount"] = "0.01"
    assert gen._rule_violations(t)


def test_payroll_truth_holds_no_maskable_pii():
    from praj.security import detect, mask
    gen = _gen()
    leaks = []
    for r in gen.manifest():
        if r["kind"] not in ("payslip", "payroll_summary"):
            continue
        t = json.loads((gen.OUT / r["file"]).with_suffix(".expected.json").read_text("utf-8"))
        rows = [v for tbl in t.get("tables", {}).values() for row in tbl for v in row.values()]
        leaks += [f"{r['file']}: {v}" for v in [*t["fields"].values(), *rows] if mask(v, detect(v)) != v]
    assert not leaks, leaks[:20]
