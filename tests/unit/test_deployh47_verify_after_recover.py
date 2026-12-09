"""Verify after recover must check the
RECOVERED result, not re-check the stale extract result.

Fixtures are the real staging checkpoints of document
ecd9b1fc948145bd890a8d5511a22697 (e2e_invoice_a.docx, 0e8b9ba): Bedrock
cited the whole lines ``b6`` "Date: 2026-12-01" and ``b7`` "Due Date:
2026-12-31". The free schema_remap step narrowed them to ``b6.w2`` /
``b7.w3``, but the SFN loop Recover -> Verify re-read the extract
checkpoint, failed again, and the second Recover (schema_remap already
attempted) ended in human review.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from praj.errors import ValidationFailed
from praj.observability import CostLedger
from praj.schemas import get_registry
from praj.workflow.stages import recover as recover_stage
from praj.workflow.stages import verify as verify_stage
from praj.workflow.stages._checkpoint import InMemoryCheckpointStore, checkpoint_uri

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "staging" / "deployh47_docx"
TENANT, DOC, BUCKET = "t-alpha", "ecd9b1fc948145bd890a8d5511a22697", "praj-ingest"


class _NoModelCalls:
    """schema_remap is free: recovering this document must not call Bedrock."""

    def extract(self, *a: object, **k: object) -> object:
        raise AssertionError("recover called the extractor; schema_remap should have fixed it")


@pytest.fixture
def staging() -> tuple[InMemoryCheckpointStore, dict, dict]:
    from praj.data.tenancy import reset_current_tenant, set_current_tenant

    token = set_current_tenant(TENANT)  # the dispatcher does this in production
    store = InMemoryCheckpointStore()
    for stage in ("parse", "extract"):
        obj = json.loads((FIXTURES / f"{stage}.json").read_text(encoding="utf-8"))
        store.put(checkpoint_uri(BUCKET, TENANT, DOC, stage), obj, tenant_id=TENANT)
    payload = {"tenant_id": TENANT, "document_id": DOC, "kind": "invoice", "schema_version": 1,
               "attempt_no": 1, "recovery_attempted": [], "non_human_attempts": 0}
    deps = {"checkpoint_store": store, "ingest_bucket": BUCKET,
            "schema": get_registry().resolve(TENANT, "invoice"),
            "extractor": _NoModelCalls(), "ledger": CostLedger(DOC, TENANT, attempt_no=1)}
    yield store, payload, deps
    reset_current_tenant(token)


def _chk(store: InMemoryCheckpointStore, stage: str) -> dict:
    return store.get(checkpoint_uri(BUCKET, TENANT, DOC, stage))


def test_staging_docx_verify_recover_verify_now_passes(staging) -> None:
    store, payload, deps = staging

    # 1. First Verify fails exactly as on staging (strict invoice_date).
    with pytest.raises(ValidationFailed, match="field_mismatch:invoice_date"):
        verify_stage._handler(dict(payload), deps)

    # 2. Recover narrows the labelled lines to their value words, for free.
    out = recover_stage._handler(dict(payload), deps)
    assert out["stage_result"] == {"status": "ok", "detail": "recovered via schema_remap",
                                   "needs_human": False}
    rec = _chk(store, "recover")
    assert rec["pointers"]["invoice_date"]["block_ids"] == ["b6.w2"]
    assert rec["pointers"]["due_date"]["block_ids"] == ["b7.w3"]
    assert rec["normalized"]["invoice_date"] == "2026-12-01"
    assert rec["normalized"]["due_date"] == "2026-12-31"

    # 3. The SFN loops back to Verify: it must now verify the recovered result.
    verify_stage._handler(dict(out), deps)  # pre-fix: ValidationFailed again

    # Evidence is preserved: the original extract checkpoint and blocks are untouched.
    ext = _chk(store, "extract")
    assert ext["pointers"]["invoice_date"]["block_ids"] == ["b6"]
    words = {b["id"]: b for b in _chk(store, "parse")["blocks"]}
    assert words["b6.w2"]["parent"] == "b6" and words["b6.w2"]["text"] == "2026-12-01"


def test_currency_amount_is_withdrawn_not_accepted(staging) -> None:
    """``$15.00`` cited as currency is never accepted as a currency. Phase 4:
    an unreadable present value blocks, and as nothing labels this citation
    a currency (currency is optional), the free remap withdraws it."""
    store, payload, deps = staging
    out = recover_stage._handler(dict(payload), deps)
    verify_stage._handler(dict(out), deps)
    assert not [c for c in _chk(store, "verify")["checks"] if not c["passed"]]
    assert not deps["schema"].fields["currency"].required
    rec = _chk(store, "recover")
    assert "currency" not in rec["pointers"] and rec["normalized"].get("currency") is None


def test_verify_still_rejects_a_bad_recovered_result(staging) -> None:
    """Reading the recover checkpoint is not a bypass: a recovered result
    that cites the label+value line is re-verified and still fails."""
    store, payload, deps = staging
    recover_stage._handler(dict(payload), deps)
    rec = _chk(store, "recover")
    rec["pointers"]["invoice_date"] = {"block_ids": ["b6"], "join": None}
    rec["values"]["invoice_date"] = "Date: 2026-12-01"
    rec["normalized"].pop("invoice_date", None)
    store.put(checkpoint_uri(BUCKET, TENANT, DOC, "recover"), rec, tenant_id=TENANT)
    with pytest.raises(ValidationFailed, match="field_mismatch:invoice_date"):
        verify_stage._handler(dict(payload), deps)


def test_verify_without_recover_checkpoint_reads_extract(staging) -> None:
    """No recover checkpoint (first pass) -> verify reads extract, as before;
    a legacy recover checkpoint without pointers is ignored the same way."""
    store, payload, deps = staging
    store.put(checkpoint_uri(BUCKET, TENANT, DOC, "recover"), {"values": {}}, tenant_id=TENANT)
    with pytest.raises(ValidationFailed, match="field_mismatch:invoice_date"):
        verify_stage._handler(dict(payload), deps)
