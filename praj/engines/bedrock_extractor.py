"""Bedrock-backed pointer extractor.

Implements the ``Extractor`` Protocol via Amazon Bedrock's ``converse`` API
with Instructor-style JSON schema output. Per-tenant inference profile
routing (H3) is applied when the settings' ``tenant_inference_profiles``
map names the tenant.

Design notes
============
- The adapter is intentionally thin: it builds the request, calls
  ``bedrock-runtime.converse``, parses the JSON, hands the parsed pointers
  to the existing B3 ``copy_value`` deterministic copier, and surfaces the
  Pydantic-validation failure path to the recovery ladder.
- Local tests never touch AWS. They use ``botocore.stub.Stubber`` (or moto
  where it supports Bedrock) via the injected ``client`` argument.
- The optional ``PRAJ_BEDROCK_ENDPOINT_URL`` env var lets a developer
  point this at a localstack / moto bedrock-runtime endpoint without any
  code change.
- Retries on schema-validation failure use ``settings.instructor_max_retries``
  (G1). On the last failure the extractor raises ``ValidationFailed`` and
  the recovery ladder catches it.
"""
from __future__ import annotations

import json
import logging
import os
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import boto3
from botocore.config import Config as BotoConfig
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

from ..config import Settings, get_settings
from ..errors import BedrockThrottled, ValidationFailed
from ..schemas import KindSchema
from .extraction import JOIN_RULES, ExtractionResult, Pointer, copy_value
from .parsing import Block
from .schema_mapping import finalize, parse_table_key, render_prompt, table_key


def _is_throttle(exc: Exception) -> bool:
    """Detect Bedrock throttling across botocore error shapes.

    AWS surfaces throttling as:
      - botocore ClientError with ``response.Error.Code`` in
        {ThrottlingException, TooManyRequestsException,
         ServiceUnavailableException, ProvisionedThroughputExceededException}.
      - A typed exception class with one of the above names.
    Match the stable ``response.Error.Code`` field first (opaque across
    SDK versions) and fall back to the class name.
    """
    err = getattr(exc, "response", None)
    _codes = {
        "ThrottlingException",
        "TooManyRequestsException",
        "ServiceUnavailableException",
        "ProvisionedThroughputExceededException",
    }
    if isinstance(err, dict):
        code = (err.get("Error") or {}).get("Code", "")
        if code in _codes:
            return True
    return type(exc).__name__ in _codes | {"ThrottledException"}

_LOG = logging.getLogger(__name__)


# ---------- Request-side JSON schema (Instructor-style) -----------------


class _PointerJson(BaseModel):
    """Schema the model must fill. Keeps the surface tiny on purpose."""

    block_ids: list[str] = Field(min_length=1)
    join: str | None = None

    @field_validator("join")
    @classmethod
    def _validate_join(cls, v: str | None) -> str | None:
        if v is not None and v not in JOIN_RULES:
            raise ValueError(f"unknown join rule: {v}")
        return v


_NULL_JOINS = frozenset({"", "none", "null"})


def _normalize_pointer(entry: Any) -> tuple[dict[str, Any] | None, str]:
    """Return ``(pointer, "")`` or ``(None, reason)`` for ONE model pointer.

    Only unambiguous structural slips are repaired; anything that would need
    a guess drops just this field (never the document, never a made-up id):
    - bare id string -> one-element list; ids are trimmed
    - join: case/whitespace folded; "", "none", "null" -> None
    - single block -> join=None (every join rule over one block is that block)
    - null / missing / empty ids, or any null / blank id -> "uncited" (keeping
      part of a multi-block citation would change the joined value)
    - several blocks with no / unknown join -> "ambiguous_join" (copy_value
      would silently keep only the first block)
    """
    if not isinstance(entry, dict):
        return None, "malformed"
    ids = entry.get("block_ids")
    if isinstance(ids, str):
        ids = [ids]
    if not isinstance(ids, list) or not ids or not all(isinstance(i, str) and i.strip() for i in ids):
        return None, "uncited"
    ids = [i.strip() for i in ids]
    join = entry.get("join")
    if isinstance(join, str):
        join = join.strip().lower()
        join = None if join in _NULL_JOINS else join
    elif join is not None:
        return None, "invalid_join"
    if len(ids) == 1:
        return {"block_ids": ids, "join": None}, ""
    if join not in JOIN_RULES:
        return None, "ambiguous_join"
    return {"block_ids": ids, "join": join}, ""


class _ExtractionJson(BaseModel):
    """Top-level model: ``{field_name: {block_ids, join}}``.

    ``additional`` carries document-specific fields outside the
    schema; optional so earlier response shapes still validate.
    """

    pointers: dict[str, _PointerJson]
    additional: dict[str, _PointerJson] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _normalize_pointers(cls, data: Any) -> Any:
        """Per-field pointer normalization BEFORE strict validation,
        so one malformed field can never fail the whole document (see
        ``_normalize_pointer``). A dropped field is simply absent: a required
        one fails the verifier's ``evidence_present`` check and follows the
        existing recovery / human-review path. Unknown block ids are NOT
        handled here -- they stay a whole-response retry (hallucination)."""
        if not isinstance(data, dict):
            return data
        out = dict(data)
        dropped: dict[str, int] = {}
        for group in ("pointers", "additional"):
            entries = out.get(group)
            if entries is None:
                out[group] = {}
            elif isinstance(entries, dict):
                kept: dict[str, Any] = {}
                for name, entry in entries.items():
                    ptr, reason = _normalize_pointer(entry)
                    if ptr is None:
                        dropped[reason] = dropped.get(reason, 0) + 1
                    else:
                        kept[name] = ptr
                out[group] = kept
        if dropped:
            # Counts by reason only: field names may be model-chosen text.
            _LOG.info("bedrock extractor dropped malformed pointers", extra={"dropped": dropped})
        return out

    @field_validator("pointers", "additional")
    @classmethod
    def _validate_pointers(cls, v: dict[str, _PointerJson]) -> dict[str, _PointerJson]:
        for name, p in v.items():
            if len(p.block_ids) == 1 and p.join is not None:
                raise ValueError(f"{name}: single-block pointer must have join=None")
        return v


# ---------- Adapter ------------------------------------------------------


def _build_bedrock_client(settings: Settings) -> Any:
    """Honour ``PRAJ_BEDROCK_ENDPOINT_URL`` so moto/localstack can be targeted."""
    endpoint = os.environ.get("PRAJ_BEDROCK_ENDPOINT_URL") or None
    session = boto3.Session(region_name=settings.bedrock_region)
    return session.client(
        "bedrock-runtime",
        endpoint_url=endpoint,
        config=BotoConfig(
            retries={"max_attempts": 3, "mode": "standard"},
            read_timeout=30,
            connect_timeout=5,
        ),
    )


def _pointer_prompt(blocks: Sequence[Block], kind: str, field_names: Sequence[str]) -> str:
    """Compose the user message. Deterministic order: block id, page, text.

    We never send bbox or other layout hints — the adapter's job is pointer
    extraction, not visual reasoning. Vision_fallback is a separate branch.
    """
    body_lines = [f"Document kind: {kind}", "Fields to extract: " + ", ".join(field_names), ""]
    body_lines.append("Available blocks (id | page | text):")
    for b in blocks:
        bid = b.get("id", "")
        page = b.get("page", 1)
        text = (b.get("text") or "").replace("\n", " ")
        body_lines.append(f"  {bid} | p{page} | {text}")
    body_lines.append("")
    body_lines.append(
        'Return JSON matching {"pointers": {"<field_name>": '
        '{"block_ids": ["<id>", ...], "join": "concat_none" | "concat_whitespace" | '
        '"sum" | "pick_first" | null}}}. '
        "Single-block pointers must use join=null. Use only block ids listed above. "
        "Do not invent values; name the blocks that contain each field."
    )
    return "\n".join(body_lines)


def _parse_converse_response(resp: Mapping[str, Any]) -> str:
    """Extract the text block from a Bedrock converse response."""
    output = resp.get("output") or {}
    message = output.get("message") or {}
    content_list = message.get("content") or []
    for item in content_list:
        if isinstance(item, dict) and "text" in item:
            return item["text"]
    raise ValidationFailed("bedrock converse response had no text content")


def _pick_json(text: str) -> dict[str, Any]:
    """Tolerate the common case where the model wraps JSON in prose / fences."""
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    # Strip ```json fences if present.
    stripped = text.strip()
    for fence in ("```json", "```JSON", "```"):
        if stripped.startswith(fence):
            stripped = stripped[len(fence):].lstrip()
            break
    if stripped.endswith("```"):
        stripped = stripped[:-3].rstrip()
    try:
        return json.loads(stripped)
    except json.JSONDecodeError as exc:
        raise ValidationFailed(f"bedrock response was not JSON: {exc}") from exc


# Phase 3: long tables. Output room per part; the opening units every part
# repeats as context (statement header + column headings).
_CHUNK_MAX_TOKENS = 8192
_SINGLE_MAX_TOKENS = 4096
# Phase 5 staging: an inventory part of 23 rows x 11 columns citing Textract
# UUIDs needed more than 8192 output tokens and every attempt was cut off
# (stopReason max_tokens). Parts are sized to a 3/4 share of the output room
# by an estimate of the pointers they need, and a part still cut off is
# halved -- at most _MAX_SPLITS times; a truncated reply is never repaired.
_TRUNCATED = "output_truncated"
_MAX_SPLITS = 3
# shortcut: a fixed 12-unit context assumes headings sit near the top; a
# table whose headings come later reads later parts without them.
_CHUNK_CONTEXT_UNITS = 12
_SHEET_CELL = re.compile(r"^(.*!)[A-Z]+(\d+)$")


def _units(blocks: Sequence[Block]) -> list[list[Block]]:
    """Blocks grouped into printed rows: a block plus its words / cells
    (``parent``), every cell of one CSV / spreadsheet row (``ref`` "row N
    col M" / "Sheet!B4"), or every cell of one Textract table row.

    Textract lists the same text several times, grouped by block type (all
    LINEs, then all WORDs, then TABLE / CELLs, then KEY_VALUE_SETs), and its
    WORDs name no ``parent``. Grouping that output as it comes made every
    word a unit and put each representation in its own part, so a chunked
    read returned every transaction once per representation (staging E2E
    2026-12-07). Here a word goes with the cell (else the line) that lists
    it in ``children``; a LINE whose words all sit in table cells is the
    table's duplicate and gives way to the cells, which carry the column;
    blocks without text (PAGE, TABLE, KEY_VALUE_SET) are not rendered, so
    they are not units; and units are ordered by page position when the
    parser supplies one (native parsers do not, and keep their order)."""
    by_id = {b.get("id"): b for b in blocks}
    in_cell: dict[str, str] = {}
    in_line: dict[str, str] = {}
    for b in blocks:
        owners = in_cell if b.get("kind") in ("CELL", "MERGED_CELL") else (
            in_line if b.get("kind") == "LINE" else None)
        if owners is not None:
            for c in b.get("children") or ():
                owners.setdefault(str(c), str(b.get("id")))

    def table_duplicate(b: Block) -> bool:
        kids = [str(c) for c in b.get("children") or ()]
        return b.get("kind") == "LINE" and bool(kids) and all(c in in_cell for c in kids)

    def key(b: Block) -> str:
        bid = str(b.get("id"))
        if bid in in_cell:
            return key(by_id[in_cell[bid]])
        if bid in in_line and not table_duplicate(by_id[in_line[bid]]):
            return key(by_id[in_line[bid]])
        if b.get("parent"):
            parent = by_id.get(b["parent"])
            return key(parent) if parent is not None else str(b["parent"])
        if b.get("kind") in ("CELL", "MERGED_CELL") and b.get("table_id"):
            return f"{b['table_id']}#r{b.get('row')}"
        ref = str(b.get("ref") or "")
        if ref.startswith("row "):
            return ref.split(" col ")[0]
        cell = _SHEET_CELL.match(ref)
        return f"{cell[1]}{cell[2]}" if cell else bid

    grouped: dict[str, list[Block]] = {}
    for b in blocks:
        if not (b.get("text") or "").strip() or table_duplicate(b):
            continue
        grouped.setdefault(key(b), []).append(b)
    units = list(grouped.values())

    def top(unit: list[Block]) -> tuple[int, float, float]:
        boxes = [u.get("bbox") or (0, 0, 0, 0) for u in unit]
        return (int(unit[0].get("page") or 1), min(float(x[1]) for x in boxes),
                min(float(x[0]) for x in boxes))

    if any(any(float(v) for v in (b.get("bbox") or ())) for b in blocks
           if b.get("kind") != "PAGE"):
        units.sort(key=top)
    return units


def _out_tokens(blocks: Sequence[Block]) -> int:
    """Estimated output tokens to cite these blocks: one pointer per table
    cell -- without cells, per line and per word holding a digit (a text
    row's amounts) -- at ~2 characters a token for UUID-heavy JSON."""
    cells = [b for b in blocks if b.get("kind") in ("CELL", "MERGED_CELL")] or [
        b for b in blocks if b.get("kind") not in ("WORD", "PAGE")
        or any(ch.isdigit() for ch in str(b.get("text") or ""))]
    return sum(len(str(b.get("id"))) + 50 for b in cells) // 2


def _chunk_plan(blocks: Sequence[Block], schema: KindSchema | None,
                ) -> tuple[list[list[Block]], list[Block], dict[str, list[Block]],
                           list[tuple[int, int]]]:
    """``(units, head, first_row, ranges)``: the document's printed rows, its
    opening rows, each Textract table's heading row, and the unit ranges
    read as parts -- [] = one call, as before (no ``table_chunk_units``, or
    a short document whose citations fit one call's output)."""
    size = schema.table_chunk_units if schema is not None else 0
    if not size:
        return [], [], {}, []
    units = _units(blocks)
    head = [b for u in units[:_CHUNK_CONTEXT_UNITS] for b in u]
    # the first row of every Textract table: its column headings
    first_row: dict[str, list[Block]] = {}
    span: dict[str, list[int]] = {}
    for i, u in enumerate(units):
        tid = next((b.get("table_id") for b in u if b.get("kind") == "CELL"), None)
        if tid is not None:
            first_row.setdefault(str(tid), u)
            span.setdefault(str(tid), [i, i])[1] = i
    if len(units) <= size and _out_tokens(blocks) <= _SINGLE_MAX_TOKENS:
        return units, head, first_row, []
    # A table that would straddle a part boundary but fits in a part of its
    # own starts a new part: staging (2026-12-08) dropped the 4 rows of a
    # page-2 table left at the tail of part 1 behind the page-1 table.
    starts = [0]
    for first, last in sorted(span.values()):
        while first - starts[-1] >= size:
            starts.append(starts[-1] + size)
        if first > starts[-1] and last - starts[-1] >= size and last - first < size:
            starts.append(first)
    while len(units) - starts[-1] > size:
        starts.append(starts[-1] + size)

    def fit(start: int, end: int, depth: int) -> list[tuple[int, int]]:
        if depth >= _MAX_SPLITS or end - start < 2 or _out_tokens(
                [b for u in units[start:end] for b in u]) <= _CHUNK_MAX_TOKENS * 3 // 4:
            return [(start, end)]
        mid = (start + end) // 2
        return fit(start, mid, depth + 1) + fit(mid, end, depth + 1)

    ranges = [r for start, end in zip(starts, [*starts[1:], len(units)], strict=True)
              for r in fit(start, end, 0)]
    return units, head, first_row, ranges


def _part(units: list[list[Block]], start: int, end: int, head: list[Block],
          first_row: dict[str, list[Block]]) -> tuple[list[Block], list[Block]]:
    """``(context, part)`` for units ``[start, end)``."""
    part = [b for u in units[start:end] for b in u]
    context = list(head) if start else []
    ids = {b.get("id") for b in (*context, *part)}
    for tid in dict.fromkeys(str(b["table_id"]) for b in part
                             if b.get("kind") == "CELL" and b.get("table_id")):
        # a part continuing a table gets its headings, so a cell's column is named
        if start and tid in first_row and not ids & {b.get("id") for b in first_row[tid]}:
            context += first_row[tid]
    return context, part


def _table_chunks(blocks: Sequence[Block],
                  schema: KindSchema | None) -> list[tuple[list[Block], list[Block]]]:
    """``[(context, part), ...]`` when the schema reads long tables in parts
    (``table_chunk_units``) and the document is longer than one part; [] =
    one call, as before."""
    units, head, first_row, ranges = _chunk_plan(blocks, schema)
    return [_part(units, start, end, head, first_row) for start, end in ranges]


@dataclass
class BedrockExtractor:
    """Production extractor. Pass a pre-built ``client`` in tests."""

    client: Any = None  # boto3 bedrock-runtime client; None means build from settings
    tenant_id: str = ""
    settings: Settings | None = None
    # Instrumentation surfaces so CostLedger can attribute tokens.
    input_tokens: int = 0
    output_tokens: int = 0
    cost_cents: int = 0
    # Fields hint — when empty the adapter falls back to a generic prompt.
    # Legacy path only: superseded by ``schema`` when that is set.
    field_names: tuple[str, ...] = field(default_factory=tuple)
    # The resolved, versioned schema (same object the verifier
    # and recovery ladder receive). When set, the prompt is built from it
    # and the result is canonicalized + normalized against it.
    schema: KindSchema | None = None

    def __post_init__(self) -> None:
        self.settings = self.settings or get_settings()
        if self.client is None:
            self.client = _build_bedrock_client(self.settings)

    # --- Extractor Protocol --------------------------------------------

    def extract(self, blocks: Sequence[Block], *, kind: str) -> ExtractionResult:
        schema = self.schema if (self.schema is not None and self.schema.kind == kind) else None
        if schema is not None:
            prompt = render_prompt(blocks, schema)
        else:
            prompt = _pointer_prompt(blocks, kind, self.field_names or ("ALL",))
        known_ids = {b.get("id") for b in blocks}
        self.input_tokens = self.output_tokens = 0
        units, head, first_row, ranges = _chunk_plan(blocks, schema)
        if ranges:
            parsed = self._extract_chunked(schema, units, head, first_row,  # type: ignore[arg-type]
                                           [(a, b, 0) for a, b in ranges])
        else:
            try:
                parsed = self._converse(
                    prompt, _SINGLE_MAX_TOKENS if schema is not None else 2048, known_ids)
            except ValidationFailed as exc:
                # a table cut off in one call is read again in two halves
                if exc.code != _TRUNCATED or len(units) < 2:
                    raise
                mid = len(units) // 2
                parsed = self._extract_chunked(schema, units, head,  # type: ignore[arg-type]
                                               first_row, [(0, mid, 1), (mid, len(units), 1)])
        tokens_in, tokens_out = self.input_tokens, self.output_tokens

        # Translate to the domain Pointer type and let the copier produce values.
        pointers: dict[str, Pointer] = {}
        for fname, pj in parsed.pointers.items():
            pointers[fname] = Pointer(block_ids=tuple(pj.block_ids), join=pj.join)
        for fname, pj in parsed.additional.items():
            key = fname if fname not in pointers else f"{fname}_additional"
            pointers[key] = Pointer(block_ids=tuple(pj.block_ids), join=pj.join)

        blocks_by_id = {b["id"]: b for b in blocks}
        values: dict[str, str | float] = {}
        for fname, ptr in pointers.items():
            values[fname] = copy_value(ptr, blocks_by_id)

        result = ExtractionResult(
            pointers=pointers,
            values=values,
            input_tokens=tokens_in,
            output_tokens=tokens_out,
            cost_cents=self.cost_cents,
        )
        if schema is not None:
            result = finalize(result, schema, blocks)
        return result

    def _converse(self, prompt: str, max_tokens: int, known_ids: set[Any]) -> _ExtractionJson:
        """One bounded-retry converse call: the parsed pointers or the typed
        error. Token usage accumulates on ``self`` (also when every attempt fails)."""
        settings = self.settings
        assert settings is not None  # for the type checker
        model_id = self._resolve_model_id(settings)
        last_error: Exception | None = None
        parsed: _ExtractionJson | None = None
        tokens_in = 0
        tokens_out = 0

        attempts = max(1, int(settings.instructor_max_retries) + 1)
        # Bedrock Guardrails content-filtering.
        # When a guardrail ID is configured, every converse call passes
        # guardrailConfig; Bedrock applies the guardrail server-side
        # before the model sees the prompt and before the user sees the
        # response. No-op when the id is None (earlier behavior).
        converse_kwargs: dict[str, Any] = {
            "modelId": model_id,
            "messages": [{"role": "user", "content": [{"text": prompt}]}],
            # Line-item pointers need more output room than the
            # four-field legacy prompt; 2048 truncated multi-row invoices.
            "inferenceConfig": {
                "temperature": 0.0,
                "maxTokens": max_tokens,
            },
        }
        if settings.bedrock_guardrail_id:
            converse_kwargs["guardrailConfig"] = {
                "guardrailIdentifier": settings.bedrock_guardrail_id,
                "guardrailVersion": settings.bedrock_guardrail_version,
                # ECC advisory (current review): trace="enabled"
                # so blocked calls carry the policy / content details in
                # the guardrailResult. Without this, Bedrock blocks are
                # opaque in CloudTrail -- auditors see "blocked" but
                # not which policy fired or what content tripped it.
                # Negligible cost on unblocked calls.
                "trace": "enabled",
            }
        for attempt in range(attempts):
            try:
                resp = self.client.converse(**converse_kwargs)
            except Exception as exc:  # noqa: BLE001 — boto3/botocore raise diverse concrete types; retry on all
                last_error = exc
                _LOG.warning(
                    "bedrock converse failed",
                    extra={
                        "attempt": attempt + 1,
                        "error": exc.__class__.__name__,
                        "error_detail_len": len(str(exc)),
                    },
                )
                continue

            usage = resp.get("usage") or {}
            tokens_in += int(usage.get("inputTokens", 0) or 0)
            tokens_out += int(usage.get("outputTokens", 0) or 0)
            if resp.get("stopReason") == "max_tokens":
                # the same prompt at temperature 0 is cut off again: the
                # caller reads smaller parts instead of retrying it here
                last_error = ValidationFailed(
                    f"bedrock output reached maxTokens={max_tokens}", code=_TRUNCATED)
                break

            try:
                text = _parse_converse_response(resp)
                raw = _pick_json(text)
                parsed = _ExtractionJson.model_validate(raw)
                # A pointer to a block id that is not on the
                # document is a hallucination -- retry rather than let it
                # reach the copier.
                unknown = sorted(
                    {
                        bid
                        for group in (parsed.pointers, parsed.additional)
                        for pj in group.values()
                        for bid in pj.block_ids
                        if bid not in known_ids
                    }
                )
                if unknown:
                    parsed = None
                    raise ValidationFailed(f"pointer cites {len(unknown)} unknown block id(s)")
                break
            except (ValidationFailed, ValidationError) as exc:
                last_error = exc
                _LOG.info(
                    "bedrock extractor validation retry",
                    extra={
                        "attempt": attempt + 1,
                        "error": exc.__class__.__name__,
                        "error_detail_len": len(str(exc)),
                    },
                )
                # Next iteration retries. Instructor-equivalent bounded retry.
                continue

        self.input_tokens += tokens_in
        self.output_tokens += tokens_out

        if parsed is None:
            # Classify the exhaustion cause so the ASL Retry
            # block can fire correctly. ThrottlingException exhausted =>
            # BedrockThrottled (ASL retries 3x with 5s backoff); every
            # other exhaustion stays ValidationFailed (recovery ladder
            # then picks it up).
            if isinstance(last_error, ValidationFailed) and last_error.code == _TRUNCATED:
                raise last_error
            if last_error is not None and _is_throttle(last_error):
                raise BedrockThrottled(
                    f"bedrock throttled across {attempts} attempts: "
                    f"{type(last_error).__name__}"
                ) from last_error
            raise ValidationFailed(
                f"bedrock extractor exhausted {attempts} attempts: {last_error!r}"
            )
        return parsed

    def _extract_chunked(self, schema: KindSchema, units: list[list[Block]],
                         head: list[Block], first_row: dict[str, list[Block]],
                         ranges: list[tuple[int, int, int]]) -> _ExtractionJson:
        """Phase 3: a long table read in parts. Every part repeats the
        document's opening lines (header fields, column headings) as context;
        table rows citing only that context are dropped, rows of later parts
        are renumbered after the rows already read, and header fields keep
        the first part's reading (unless it was a join="sum"). Phase 5 staging: a part whose reply is cut
        off at maxTokens is read again as two halves of whole rows, in place
        and in order, at most ``_MAX_SPLITS`` deep; then the extraction fails."""
        pointers: dict[str, _PointerJson] = {}
        additional: dict[str, _PointerJson] = {}
        offset: dict[str, int] = defaultdict(int)
        queue = list(ranges)
        done = 0
        while queue:
            start, end, depth = queue.pop(0)
            context, part = _part(units, start, end, head, first_row)
            ctx_ids = {b.get("id") for b in context}
            prompt = render_prompt([*context, *part], schema) + (
                f"\n\nThis is part {done + 1} of {done + 1 + len(queue)} of a long document. "
                + (f"Blocks before {part[0].get('id')} repeat the document's opening lines "
                   "for context only: read table rows from the blocks after them. "
                   if context else "")
                + "Number this part's table rows from 0.")
            try:
                parsed = self._converse(prompt, _CHUNK_MAX_TOKENS,
                                        {b.get("id") for b in (*context, *part)})
            except ValidationFailed as exc:
                if exc.code != _TRUNCATED or depth >= _MAX_SPLITS or end - start < 2:
                    raise
                mid = (start + end) // 2
                queue[:0] = [(start, mid, depth + 1), (mid, end, depth + 1)]
                continue
            done += 1
            rows: dict[str, dict[int, dict[str, _PointerJson]]] = defaultdict(lambda: defaultdict(dict))
            for name, pj in parsed.pointers.items():
                cell = parse_table_key(name, schema)
                if cell is None:
                    # a part that cannot see a printed total may answer with a
                    # sum of its own rows; a later part's printed reading wins
                    if name not in pointers or (pointers[name].join == "sum" != pj.join):
                        pointers[name] = pj
                elif not set(pj.block_ids) <= ctx_ids:
                    rows[cell[0]][cell[1]][cell[2]] = pj
            for name, pj in parsed.additional.items():
                additional.setdefault(name, pj)
            for table, by_row in rows.items():
                for rank, i in enumerate(sorted(by_row)):
                    for col, pj in by_row[i].items():
                        pointers[table_key(table, offset[table] + rank, col)] = pj
                offset[table] += len(by_row)
        return _ExtractionJson.model_validate(
            {"pointers": {n: pj.model_dump() for n, pj in pointers.items()},
             "additional": {n: pj.model_dump() for n, pj in additional.items()}})

    # --- H3: per-tenant Bedrock inference-profile allowlist -------------

    def _resolve_model_id(self, settings: Settings) -> str:
        """Prefer a tenant-specific inference profile if the allowlist names one.

        ``tenant_inference_profiles`` is a ``{tenant_id: profile_or_model_id}``
        map. When the entry is a comma-separated list we pick the first; the
        IAM guard-rail policy (see ``infra/iam/app-stage-execution.json``) is
        the hard enforcement — this adapter is the defence-in-depth.

        Fail-closed semantics. If the operator has
        provisioned per-tenant routing (``tenant_inference_profiles`` is
        non-empty) then every tenant that reaches this path MUST have an
        entry, or the extractor raises ``ConfigError``. Pre-fix the method
        fell back to ``settings.bedrock_model_id`` on miss, which under
        the earlier tenant-tagged IAM meant the call bypassed the
        app-profile gate and hit ``AccessDeniedException`` on the system
        cross-region inference profile. The fail-closed path surfaces the
        misconfiguration at the stage boundary with a clear error, not
        later as an opaque IAM denial. An empty map (dev / unit-test
        default) still falls back to the global model id so test suites
        that never touch H3 keep working.
        """
        profiles = settings.tenant_inference_profiles or {}
        tid = self.tenant_id
        # Empty map => the H3 mechanism is not provisioned in this env.
        # Fall back to the global default (dev / unit-test path).
        if not profiles:
            return settings.bedrock_model_id
        # Map populated but call has no tenant context: fail closed.
        if not tid:
            from ..errors import ConfigError
            raise ConfigError(
                "bedrock extractor: tenant_inference_profiles is "
                "provisioned but BedrockExtractor.tenant_id is empty; "
                "the stage dispatcher must pass tenant_id through "
                "build_deps (see DeployH-41)."
            )
        # Map populated and tenant missing: fail closed. Do NOT fall back
        # to the global model id -- that would silently bypass the
        # tenant-tagged IAM gate and surface as AccessDeniedException.
        allowed = profiles.get(tid)
        if not allowed:
            from ..errors import ConfigError
            raise ConfigError(
                f"bedrock extractor: tenant {tid!r} has no entry in "
                f"tenant_inference_profiles (keys: "
                f"{sorted(profiles)}); provision an application "
                f"inference profile ARN for this tenant in the "
                f"TenantInferenceProfiles CFN parameter."
            )
        # Accept either a string or a comma-separated allowlist.
        if isinstance(allowed, str):
            first = allowed.split(",")[0].strip()
            if first:
                return first
            from ..errors import ConfigError
            raise ConfigError(
                f"bedrock extractor: tenant_inference_profiles entry "
                f"for {tid!r} is empty after parsing"
            )
        from ..errors import ConfigError
        raise ConfigError(
            f"bedrock extractor: tenant_inference_profiles entry for "
            f"{tid!r} must be a string ARN; got {type(allowed).__name__}"
        )
