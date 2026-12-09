"""Evidence-export resume: a document persisted (status done) whose
ExportEvidence failed is resumed at ExportEvidence on a dedupe hit, and
transient KMS / S3 failures are retried a bounded number of times.

Staging 2026-12-07: the grocery receipt persisted, then KMS Sign rejected
its >4096-byte RAW message; nothing re-exported the stored document.
"""
from __future__ import annotations

import json
import pathlib

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from praj.data.models import Document, RawLayer, Tenant
from praj.data.tenancy import set_current_tenant
from praj.errors import EvidenceExportTransient
from praj.workflow.stage_dispatcher import StagePayloadError, dispatch, register_stage
from praj.workflow.stages import arrival, export_evidence
from praj.workflow.stages._checkpoint import InMemoryCheckpointStore, checkpoint_uri

ROOT = pathlib.Path(__file__).resolve().parents[2]
register_stage("arrival", arrival._handler)
register_stage("export_evidence", export_evidence._handler)


def _payload(**over):
    p = {"document_id": "d-new", "tenant_id": "t1", "schema_version": 1, "kind": "invoice",
         "attempt_no": 1, "recovery_attempted": [], "non_human_attempts": 0}
    p.update(over)
    return p


def _seed(session, status="done", doc_id="d-old", tenant="t1"):
    session.add(Document(id=doc_id, tenant_id=tenant, file_hash="h1", source_uri="s",
                         mime_type="application/pdf", schema_version=1, status=status,
                         kind="invoice"))
    session.commit()


def _store_with_extraction(doc_id="d-old", tenant="t1"):
    store = InMemoryCheckpointStore()
    store.put(checkpoint_uri("b", tenant, doc_id, "extract"),
              {"values": {"invoice_number": "INV-9"},
               "pointers": {"invoice_number": {"block_ids": ["b1"], "join": None}}},
              tenant_id=tenant)
    return store


def _arrive(session, store, **over):
    return dispatch("arrival", _payload(**over),
                    deps={"session": session, "checkpoint_store": store,
                          "ingest_bucket": "b", "file_hash": "h1"})


def _export(session, store, payload, signer=None):
    deps = {"session": session, "checkpoint_store": store, "ingest_bucket": "b"}
    if signer is not None:
        deps["signer"] = signer
    return dispatch("export_evidence", payload, deps=deps)


def _asl():
    return json.loads((ROOT / "infra/stepfunctions/document-pipeline.asl.json").read_text())


# ---------- dedupe hit ----------------------------------------------------


def test_missing_evidence_resumes_export_only(session):
    _seed(session)
    store = _store_with_extraction()
    out = _arrive(session, store)
    assert out["stage_result"]["status"] == "export_pending"
    assert out["document_id"] == "d-old"
    assert session.get(Document, "d-new") is None  # no second document row

    out = _export(session, store, out)
    assert out["stage_result"]["status"] == "ok"
    pack = store.get(checkpoint_uri("b", "t1", "d-old", "export_evidence"))
    assert pack["values"] == {"invoice_number": "INV-9"}
    # nothing upstream re-ran: no raw layer, no new checkpoints, status untouched
    assert session.query(RawLayer).count() == 0
    assert store.get(checkpoint_uri("b", "t1", "d-old", "parse")) is None
    assert session.get(Document, "d-old").status == "done"

    # once exported, the next upload of the same file is a plain dedupe hit
    assert _arrive(session, store)["stage_result"]["status"] == "dedup"


def test_existing_complete_evidence_keeps_plain_dedupe(session):
    _seed(session)
    store = _store_with_extraction()
    store.put(checkpoint_uri("b", "t1", "d-old", "export_evidence"),
              {"values": {}, "pointers": {}, "signature": {"signature_hex": "00"}},
              tenant_id="t1")
    out = _arrive(session, store)
    assert out["stage_result"]["status"] == "dedup"
    assert out["document_id"] == "d-old"


def test_incomplete_evidence_pack_is_resumed(session):
    _seed(session)
    store = _store_with_extraction()
    store.put(checkpoint_uri("b", "t1", "d-old", "export_evidence"), {"values": {}},
              tenant_id="t1")
    assert _arrive(session, store)["stage_result"]["status"] == "export_pending"


@pytest.mark.parametrize("status", ["received", "needs_review", "failed"])
def test_documents_not_persisted_keep_plain_dedupe(session, status):
    _seed(session, status=status)
    assert _arrive(session, _store_with_extraction())["stage_result"]["status"] == "dedup"


def test_dedupe_and_resume_are_tenant_isolated(session):
    session.add(Tenant(id="t2", name="Other"))
    session.commit()
    _seed(session)  # t1's persisted document, no evidence pack
    store = _store_with_extraction()
    set_current_tenant("t2")
    try:
        out = _arrive(session, store, tenant_id="t2", document_id="d-t2")
        # t2 never sees t1's row or its checkpoints: a fresh document
        assert out["stage_result"]["status"] == "ok"
        assert out["document_id"] == "d-t2"
        assert store.get(checkpoint_uri("b", "t1", "d-old", "export_evidence")) is None
    finally:
        set_current_tenant("t1")


def test_asl_routes_export_pending_straight_to_export_evidence():
    states = _asl()["States"]
    choices = {c["StringEquals"]: c["Next"] for c in states["DedupeCheck"]["Choices"]}
    assert choices == {"dedup": "Done", "export_pending": "ExportEvidence"}
    assert states["ExportEvidence"]["Next"] == "Done"


def test_dispatcher_accepts_export_pending_status():
    from praj.workflow.stage_dispatcher import _VALID_STAGE_STATUSES
    assert "export_pending" in _VALID_STAGE_STATUSES
    with pytest.raises(StagePayloadError):
        dispatch("arrival", _payload(stage_result={"status": "made_up"}), deps={})


# ---------- bounded retry of transient KMS / S3 failures -----------------


def _client_error(code: str, op: str = "Sign") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": code}}, op)


class _FlakySigner:
    algorithm = "RSASSA_PSS_SHA_256"
    key_id = "k"

    def __init__(self, errors):
        self.errors = list(errors)
        self.calls = 0

    def sign(self, data: bytes) -> bytes:
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return b"\x01" * 32


@pytest.mark.parametrize("exc", [
    _client_error("ThrottlingException"),
    _client_error("KMSInternalException"),
    _client_error("DependencyTimeoutException"),
    EndpointConnectionError(endpoint_url="https://kms"),
])
def test_transient_kms_failure_is_raised_as_retryable(session, exc):
    _seed(session)
    store = _store_with_extraction()
    with pytest.raises(EvidenceExportTransient) as info:
        _export(session, store, _payload(document_id="d-old"), _FlakySigner([exc]))
    assert type(info.value).__name__ == "Praj.EvidenceExportTransient"  # ASL ErrorEquals
    assert store.get(checkpoint_uri("b", "t1", "d-old", "export_evidence")) is None


def test_permanent_kms_failure_is_not_retried(session):
    _seed(session)
    with pytest.raises(ClientError):
        _export(session, _store_with_extraction(), _payload(document_id="d-old"),
                _FlakySigner([_client_error("ValidationException")]))


def test_transient_s3_write_failure_is_raised_as_retryable(session):
    _seed(session)
    store = _store_with_extraction()
    real_put = store.put

    def put(uri, obj, **kw):
        if "export_evidence" in uri:
            raise _client_error("SlowDown", "PutObject")
        return real_put(uri, obj, **kw)

    store.put = put  # type: ignore[method-assign]
    with pytest.raises(EvidenceExportTransient):
        _export(session, store, _payload(document_id="d-old"))


def test_repeated_retries_converge_on_one_pack(session):
    """What the ASL Retry does: re-invoke the stage until it succeeds (at
    most MaxAttempts). Each attempt writes the same checkpoint key."""
    _seed(session)
    store = _store_with_extraction()
    signer = _FlakySigner([_client_error("ThrottlingException")] * 2)
    retry = _asl()["States"]["ExportEvidence"]["Retry"][0]
    assert "Praj.EvidenceExportTransient" in retry["ErrorEquals"]
    for _ in range(1 + retry["MaxAttempts"]):
        try:
            out = _export(session, store, _payload(document_id="d-old"), signer)
            break
        except EvidenceExportTransient:
            continue
    else:
        pytest.fail("export did not succeed within the bounded retries")
    assert signer.calls == 3
    assert out["stage_result"]["detail"] == "exported (signed)"
    pack = store.get(checkpoint_uri("b", "t1", "d-old", "export_evidence"))
    assert pack["signature"]["signature_hex"] == "01" * 32
    # running it again overwrites the same key with an equivalent pack
    _export(session, store, _payload(document_id="d-old"), signer)
    again = store.get(checkpoint_uri("b", "t1", "d-old", "export_evidence"))
    assert again["values"] == pack["values"] and again["signature"] == pack["signature"]


def test_export_retry_is_bounded_in_both_asl_copies():
    asl = (ROOT / "infra/stepfunctions/document-pipeline.asl.json").read_text()
    cfn = (ROOT / "infra/cloudformation/main.yaml").read_text()
    for text in (asl, cfn):
        assert '"StringEquals": "export_pending", "Next": "ExportEvidence"' in text
        assert '["Praj.EvidenceExportTransient", ' in text
    retry = _asl()["States"]["ExportEvidence"]["Retry"]
    assert retry and all(r["MaxAttempts"] <= 3 for r in retry)
