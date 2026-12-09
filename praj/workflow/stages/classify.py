"""Classify stage — reads the parse checkpoint, writes a classify
checkpoint carrying the ``kind``.

Deps consumed:

- ``checkpoint_store``, ``ingest_bucket``
- ``classifier`` — optional callable ``(blocks) -> kind``. When absent
  the payload's existing ``kind`` is passed through (the FastAPI caller
  supplies it today).

``build_deps`` wires ``BedrockDocClassifier`` here, so the
ingest default kind is only a placeholder until this stage runs. A
classifier answer of ``"unknown"`` (or empty) raises ``NeedsHuman``; the
ASL Classify Catch routes it to EnqueueReview instead of extracting the
document under a schema it does not match. The classified kind is also
written to ``documents.kind`` so persist / review see it.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ...data.repositories import DocumentRepo
from ...errors import NeedsHuman
from ..stage_dispatcher import register_stage
from . import _checkpoint

_STAGE = "classify"


def _resolve(tenant_id: str, kind: str) -> Any:
    from ...schemas import get_registry
    try:
        return get_registry().resolve(tenant_id, kind)
    except KeyError:
        return None


def _handler(payload: dict[str, Any], deps: Mapping[str, Any]) -> dict[str, Any]:
    store = deps.get("checkpoint_store")
    bucket = deps.get("ingest_bucket", "praj-ingest")
    classifier = deps.get("classifier")

    blocks: list[dict[str, Any]] = []
    parsed: dict[str, Any] | None = None
    if store is not None:
        parsed = _checkpoint.read(
            store, bucket,
            tenant_id=payload["tenant_id"],
            document_id=payload["document_id"],
            stage="parse",
        )
        if parsed is not None:
            blocks = parsed.get("blocks", [])

    if callable(classifier):
        # Parse masked PII only if the ingest placeholder kind is a PII
        # kind. The real kind is unknown until now, so mask before the
        # classifier sees the text, and persist the masked blocks below if
        # the classified kind turns out to be a PII kind.
        from ...config import get_settings
        from ...security import mask_blocks
        pii_kinds = get_settings().pii_default_on_kinds
        premasked = payload["kind"] in pii_kinds
        if blocks and not premasked:
            blocks = mask_blocks(blocks)
        kind = classifier(blocks)
        if not kind or kind == "unknown":
            # SFN discards this Lambda's output on error; the reason travels
            # in the Catch's $.error (Praj.NeedsHuman + message).
            raise NeedsHuman(f"document {payload['document_id']} kind unclassified")
        if kind in pii_kinds and not premasked and store is not None and parsed is not None:
            _checkpoint.write(
                store, bucket,
                tenant_id=payload["tenant_id"],
                document_id=payload["document_id"],
                stage="parse",
                obj={**parsed, "blocks": blocks},
            )
        payload["kind"] = kind
        # Keep provenance (persist prompt_version, drift guard) on the
        # classified kind's schema version, not the ingest default's.
        schema = _resolve(payload["tenant_id"], kind)
        if schema is not None:
            payload["schema_version"] = schema.version
        session = deps.get("session")
        doc = DocumentRepo(session).get(payload["document_id"]) if session is not None else None
        if doc is not None:
            doc.kind = kind
            doc.schema_version = int(payload["schema_version"])

    if store is not None:
        _checkpoint.write(
            store, bucket,
            tenant_id=payload["tenant_id"],
            document_id=payload["document_id"],
            stage=_STAGE,
            obj={"kind": payload["kind"], "block_count": len(blocks)},
        )

    payload["stage_result"] = {
        "status": "ok", "detail": f"classified as {payload['kind']}",
        "needs_human": False,
    }
    return payload


register_stage(_STAGE, _handler)
