"""Arrival stage — dedupe check (C5) + arrival checkpoint.

Deps consumed:

- ``session`` — SQLAlchemy session (optional; absent in pure-unit tests).
- ``checkpoint_store`` — see ``_checkpoint.CheckpointStore``.
- ``ingest_bucket`` — S3 bucket name for checkpoint URIs.
- ``file_hash`` — sha256 of the raw bytes (ingest Lambda computes it).

On a hit, stage_result.status = "dedup" and the existing ``document_id``
replaces the payload's — downstream stages read the deduped row. A hit on a
``done`` document whose evidence pack is missing or incomplete returns
"export_pending" instead; the ASL then runs ExportEvidence only.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ...data.models import Document
from ...data.repositories import DocumentRepo
from ...schemas import get_registry
from ..stage_dispatcher import register_stage
from . import _checkpoint

_STAGE = "arrival"


def _pack_complete(pack: Any) -> bool:
    """An exported evidence pack carries at least its values and pointers."""
    return isinstance(pack, dict) and "values" in pack and "pointers" in pack


def _current_version(tenant_id: str, kind: str) -> int | None:
    """The tenant's current schema version for ``kind`` (None: not registered)."""
    try:
        return get_registry().resolve(tenant_id, kind).version
    except KeyError:
        return None


def _handler(payload: dict[str, Any], deps: Mapping[str, Any]) -> dict[str, Any]:
    session = deps.get("session")
    file_hash = deps.get("file_hash")
    bucket = deps.get("ingest_bucket", "praj-ingest")
    store = deps.get("checkpoint_store")

    # C5 — dedupe lookup. Skipped when no session is wired (unit smoke).
    if session is not None and file_hash:
        existing = DocumentRepo(session).find_duplicate(
            file_hash, int(payload["schema_version"]),
            lambda kind: _current_version(payload["tenant_id"], kind),
        )
        if existing is not None:
            payload["document_id"] = existing.id
            payload["stage_result"] = {
                "status": "dedup",
                "detail": f"existing document {existing.id}",
                "needs_human": False,
            }
            # Persisted but its evidence export failed: resume at
            # ExportEvidence only (no parse / extract / persist re-run).
            if existing.status == "done" and store is not None and not _pack_complete(
                _checkpoint.read(store, bucket, tenant_id=payload["tenant_id"],
                                 document_id=existing.id, stage="export_evidence")
            ):
                payload["stage_result"] = {
                    "status": "export_pending",
                    "detail": f"existing document {existing.id} has no evidence pack",
                    "needs_human": False,
                }
            return payload

    # X15 / H-D-H8 — non-dedup branch inserts the Document row so later
    # stages (persist, enqueue_review, export_evidence) can look it up.
    if session is not None and file_hash:
        DocumentRepo(session).add(
            Document(
                id=payload["document_id"],
                tenant_id=payload["tenant_id"],
                file_hash=file_hash,
                source_uri=payload.get("source_uri", "unknown://"),
                mime_type=payload.get("mime_type", "application/octet-stream"),
                kind=payload["kind"],
                schema_version=int(payload["schema_version"]),
                status="received",
            )
        )

    if store is not None:
        _checkpoint.write(
            store,
            bucket,
            tenant_id=payload["tenant_id"],
            document_id=payload["document_id"],
            stage=_STAGE,
            obj={"file_hash": file_hash, "attempt_no": payload["attempt_no"]},
        )

    payload["stage_result"] = {"status": "ok", "detail": "arrival", "needs_human": False}
    return payload


register_stage(_STAGE, _handler)
