"""Recovery ladder (D1 priority + D2 spend-cap).

D1 priority order (book + v2 review, five-way):

    1. parser_switch        — swap PDF→OCR, or OCR→digital
    2. field_reread         — ask the model to look just at the failed field
    3. dual_read            — second-reader OCR engine (Unlimited-OCR)
    4. vision_fallback      — vision model reads the cropped region
    5. human_review         — enqueue for a human

Strategies are serial, deduplicated (no strategy is attempted twice per
document), and stop after two non-human attempts; everything after that
goes to the human-review queue.

D2: ``CostLedger.check_cap`` is called before each strategy; if the cap
is already exceeded, the ladder skips straight to human_review.

``schema_remap`` runs once, before step 1. It costs nothing
(no model or OCR call) and corrects extraction/schema mismatches ONLY
where the document's own evidence supports it:

  a. names are canonicalized against the schema (``company_name`` ->
     ``vendor_name`` via schema-declared aliases);
  b. a missing required field adopts the pointer of exactly one returned
     field whose cited block is label-adjacent for that field AND whose
     value is valid for the field's kind (ambiguity => no change);
  c. a field whose cited LINE (or delimited table row) also contains its label
     (``Total Due: $536.25``) is narrowed to the single child word / cell
     that holds a valid value;
  d. a line-item column citing a whole delimited table row is
     narrowed to the row's cell whose column header names that column
     (schema name, aliases, labels) -- exactly one match, else no change.

The remapped result is re-verified with the full verifier; nothing is
invented, and a result that still fails continues down the ladder to
human review. ``schema_remap`` does not count as a non-human attempt.
"""
from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field

from ..errors import NotSupportedYet, SpendCapExceeded
from ..observability import CostLedger
from ..schemas import FieldSpec, KindSchema
from .extraction import ExtractionResult, Extractor, Pointer
from .normalize import normalize, strip_label
from .parsing import Block, OcrProvider
from .schema_mapping import (
    ADDITIONAL,
    classify,
    finalize,
    parse_table_key,
    table_key,
    value_labels,
)
from .verifier import CheckResult, failed_fields, grid_index, is_blocking, printed_gap, verify

SCHEMA_REMAP = "schema_remap"

STRATEGY_ORDER = (
    "parser_switch",
    "field_reread",
    "dual_read",
    "vision_fallback",
    "human_review",
)


@dataclass
class RecoveryContext:
    tenant_id: str
    document_id: str
    schema: KindSchema
    blocks: list[Block]
    extractor: Extractor
    ledger: CostLedger
    spend_cap_cents: int
    # Optional alternatives — any absent strategy is skipped in order.
    alt_parser: OcrProvider | None = None
    dual_parser: OcrProvider | None = None
    vision_extractor: Extractor | None = None
    raw_bytes: bytes | None = None
    mime_type: str | None = None
    attempted: list[str] = field(default_factory=list)


@dataclass
class RecoveryOutcome:
    strategy: str
    result: ExtractionResult
    checks: list[CheckResult]
    passed: bool
    needs_human: bool


def _run_and_verify(ctx: RecoveryContext) -> tuple[ExtractionResult, list[CheckResult]]:
    # D2 pre-flight: refuse the call if the ledger would be busted by the
    # worst-case cost of this extractor invocation.
    from ..config import get_settings

    estimate = get_settings().max_extract_call_cost_cents
    if ctx.ledger.would_exceed(estimate, ctx.spend_cap_cents):
        raise SpendCapExceeded(
            f"document {ctx.document_id}: pre-flight estimate "
            f"{estimate}c would exceed cap {ctx.spend_cap_cents}c"
        )
    result = ctx.extractor.extract(ctx.blocks, kind=ctx.schema.kind)
    # Whatever extractor ran (base, vision, legacy), its output
    # is mapped onto the same schema the verifier checks against.
    result = finalize(result, ctx.schema, ctx.blocks)
    ctx.ledger.add(
        "extract",
        cost_cents=result.cost_cents,
        input_tokens=result.input_tokens,
        output_tokens=result.output_tokens,
    )
    checks = verify(result, ctx.blocks, ctx.schema)
    # Phase 3 staging: a re-extraction cites whole lines again ("Statement
    # Date: 2026-12-01"); give it the same free, evidence-grounded narrowing
    # as the first result instead of discarding that narrowing.
    if not all(c.passed for c in checks):
        remapped = _schema_remap(ctx, result)
        if remapped is not None:
            result, checks = remapped, verify(remapped, ctx.blocks, ctx.schema)
    return result, checks


def _passes(checks: Sequence[CheckResult], schema: KindSchema) -> bool:
    """A strict-tier failure blocks; relaxed / advisory failures do not."""
    return not any(is_blocking(c, schema) for c in checks)


# ---------- Evidence-grounded schema remap --------------------


def _label_adjacent(block_id: str, labels: Sequence[str], blocks: Sequence[Block]) -> bool:
    """The cited block contains a label, or the block just before it on the
    same page (reading order) does."""
    if not labels:
        return False
    for i, b in enumerate(blocks):
        if b.get("id") != block_id:
            continue
        own = (b.get("text") or "").lower()
        if any(lbl in own for lbl in labels):
            return True
        if i > 0 and blocks[i - 1].get("page") == b.get("page"):
            prev = (blocks[i - 1].get("text") or "").lower()
            return any(lbl in prev for lbl in labels)
        return False
    return False


def _valid_for(kind: str, text: str, allowed: Sequence[str] = ()) -> bool:
    return normalize(kind, text, allowed=allowed).ok


def _line_words(line_id: str, blocks: Sequence[Block]) -> list[str]:
    """WORD ids of a LINE in reading order (``children``, else ``parent`` links)."""
    for b in blocks:
        if b.get("id") == line_id and b.get("children"):
            return [str(c) for c in b["children"]]
    return [str(b["id"]) for b in blocks if b.get("kind") == "WORD" and b.get("parent") == line_id]


def _norm_header(text: object) -> str:
    return " ".join(re.sub(r"[^0-9a-z]+", " ", str(text or "").lower()).split())


def _column_names(column: str, spec: FieldSpec) -> set[str]:
    """Header texts that name a line-item column, from the schema only."""
    names = {column, *spec.aliases, *(spec.neighbour_labels or ())}
    return {n for n in (_norm_header(x.replace("_", " ")) for x in names) if n}


def _schema_remap(
    ctx: RecoveryContext, result: ExtractionResult,
) -> ExtractionResult | None:
    """Return a corrected result, or None when evidence supports no change."""
    from .extraction import copy_value

    base = finalize(result, ctx.schema, ctx.blocks)
    pointers = dict(base.pointers)
    mapping = dict(base.mapping)
    by_id = {b.get("id"): b for b in ctx.blocks}
    changed = base.pointers.keys() != result.pointers.keys()

    def _text(ptr: Pointer) -> str | None:
        try:
            return copy_value(ptr, by_id)
        except Exception:  # noqa: BLE001
            return None

    # (b) missing required field <- exactly one label-adjacent candidate.
    for fname, spec in ctx.schema.fields.items():
        if fname in pointers or not spec.required or not spec.neighbour_labels:
            continue
        candidates = []
        for other, ptr in pointers.items():
            if classify(other, ctx.schema) != ADDITIONAL:
                continue
            text = _text(ptr)
            if text is None or not _valid_for(spec.kind, text):
                continue
            if _label_adjacent(ptr.block_ids[0], spec.neighbour_labels, ctx.blocks):
                candidates.append(other)
        if len(candidates) == 1:
            pointers[fname] = pointers.pop(candidates[0])
            mapping[candidates[0]] = fname
            changed = True

    # (j) Phase 5 staging: a printed total cited as a computing join of other
    # cells (join="sum" its field does not allow) is a value printed nowhere
    # -> the one printed value next to the field's own label. Several
    # different labelled values, or none => no change (=> review).
    for fname, ptr in list(pointers.items()):
        spec = ctx.schema.fields.get(fname)
        if spec is None or ptr.join != "sum" or "sum" in spec.allowed_joins:
            continue
        labels = tuple(lbl.lower() for lbl in spec.neighbour_labels)
        found = [(normalize(spec.kind, b.get("text") or "").value, b.get("id"))
                 for b in ctx.blocks if b.get("kind") != "PAGE"
                 and _valid_for(spec.kind, b.get("text") or "")
                 and _label_adjacent(str(b.get("id")), labels, ctx.blocks)]
        if len({v for v, _ in found}) == 1:
            pointers[fname] = Pointer(block_ids=(str(found[0][1]),), join=None)
            changed = True

    # (c) label + value on one LINE -> the single valid child word.
    cites = Counter(p.block_ids for p in pointers.values())
    for fname, ptr in list(pointers.items()):
        spec = ctx.schema.fields.get(fname)
        if spec is None or len(ptr.block_ids) != 1:
            continue
        text = _text(ptr)
        if text is None or _valid_for(spec.kind, text, spec.allowed_values):
            continue
        block = by_id.get(ptr.block_ids[0]) or {}
        words = [
            c for c in (block.get("children") or block.get("cells") or ())
            if c in by_id and _valid_for(spec.kind, by_id[c].get("text") or "", spec.allowed_values)
        ]
        if len(words) == 1:
            pointers[fname] = Pointer(block_ids=(words[0],), join=None)
            changed = True
            continue
        # Phase 6 staging: a closed vocabulary value inside a sentence ("Paid
        # by BACS to account ...", "paid by direct deposit") -> the word run
        # naming it; runs naming different values => no change (=> review).
        if spec.allowed_values:
            kids = [c for c in _line_words(ptr.block_ids[0], ctx.blocks) if c in by_id]
            runs = [kids[i:j] for i in range(len(kids)) for j in range(i + 1, len(kids) + 1)
                    if _valid_for(spec.kind, " ".join(
                        str(by_id[c].get("text") or "") for c in kids[i:j]), spec.allowed_values)]
            named = {normalize(spec.kind, " ".join(str(by_id[c].get("text") or "") for c in r),
                               allowed=spec.allowed_values).value for r in runs}
            if len(named) == 1:
                run = max(runs, key=len)
                pointers[fname] = Pointer(block_ids=tuple(run),
                                          join="concat_whitespace" if len(run) > 1 else None)
                changed = True
                continue
        # Phase 5 staging: a multi-word value after the field's own label
        # ("Dispatch Date: 03 Dec 2026") -> the words after the label.
        kids = [c for c in _line_words(ptr.block_ids[0], ctx.blocks) if c in by_id]
        rest = strip_label(text, value_labels(spec))
        tail = next((kids[i:] for i in range(1, len(kids)) if " ".join(
            str(by_id[c].get("text") or "") for c in kids[i:]) == " ".join(rest.split())), [])
        # a line other fields cite too is split by (g), never given whole to each
        if rest != text and len(tail) > 1 and cites[ptr.block_ids] == 1 and _valid_for(spec.kind, rest):
            pointers[fname] = Pointer(block_ids=tuple(tail), join="concat_whitespace")
            changed = True

    # (g) Phase 3 staging: several fields of one kind citing one LINE that
    # holds exactly that many valid values ("Statement Period: 2026-11-01 to
    # 2026-11-30" for period_start / period_end) -> the line's valid words in
    # reading order, given to the fields in schema order. Only fields whose
    # own label is printed on that line take part; any other count => no change.
    shared: dict[tuple[str, str], list[str]] = {}
    for fname, ptr in pointers.items():
        spec = ctx.schema.fields.get(fname)
        if spec is None or len(ptr.block_ids) != 1:
            continue
        text = _text(ptr)
        if text is not None and not _valid_for(spec.kind, text):
            shared.setdefault((ptr.block_ids[0], spec.kind), []).append(fname)
    order = list(ctx.schema.fields)
    for (bid, kind), names in shared.items():
        line = f" {_norm_header((by_id.get(bid) or {}).get('text'))} "
        names = [n for n in names if any(
            f" {_norm_header(lbl)} " in line for lbl in value_labels(ctx.schema.fields[n])
            if _norm_header(lbl))]
        line_ids = [w for w in _line_words(bid, ctx.blocks) if w in by_id]
        spans = [[w] for w in line_ids if _valid_for(kind, by_id[w].get("text") or "")]
        if len(spans) != len(names):
            # Phase 5 staging: multi-word values ("Period: 01 Nov 2026 to
            # 30 Nov 2026") -> the longest word runs that read as the kind.
            spans, i = [], 0
            while i < len(line_ids):
                j = next((j for j in range(len(line_ids), i, -1) if _valid_for(kind, " ".join(
                    str(by_id[w].get("text") or "") for w in line_ids[i:j]))), None)
                spans, i = (spans + [line_ids[i:j]], j) if j else (spans, i + 1)
        if len(names) < 2 or len(spans) != len(names):
            continue
        for n, span in zip(sorted(names, key=order.index), spans):
            pointers[n] = Pointer(block_ids=tuple(span),
                                  join="concat_whitespace" if len(span) > 1 else None)
            changed = True

    # (d) A line-item column citing a whole delimited table row
    # -> the row's cell whose column header names that column (schema name,
    # aliases, labels). Exactly one such cell, or no change (=> review).
    for fname, ptr in list(pointers.items()):
        key = parse_table_key(fname, ctx.schema)
        if key is None or len(ptr.block_ids) != 1:
            continue
        spec = (ctx.schema.table_columns(key[0]) or {}).get(key[2])
        cells = (by_id.get(ptr.block_ids[0]) or {}).get("cells") or ()
        if spec is None or not cells:
            continue
        names = _column_names(key[2], spec)
        hits = [c for c in cells if c in by_id and _norm_header(by_id[c].get("column")) in names]
        if len(hits) == 1:
            pointers[fname] = Pointer(block_ids=(hits[0],), join=None)
            changed = True

    # (f) Phase 1: a text-like field citing a whole LINE that also holds
    # OTHER fields' evidence ("2026-11-18 14:32 Rcpt 0217-03-58841" where the
    # date is the first word) cannot be entirely its value: narrow to the
    # line's unclaimed words minus this field's own labels -- the single one
    # left, or the one right after the field's label. Ambiguity => no change.
    claimed: set[str] = {b for p in pointers.values() for b in p.block_ids}
    for fname, ptr in list(pointers.items()):
        spec = ctx.schema.fields.get(fname)
        if spec is None or spec.kind not in ("identifier", "enum") or len(ptr.block_ids) != 1:
            continue
        words = _line_words(ptr.block_ids[0], ctx.blocks)
        if not words or not any(w in claimed for w in words):
            continue
        labels = {_norm_header(lbl) for lbl in value_labels(spec)}
        free = [w for w in words if w not in claimed]
        is_label = [_norm_header(by_id[w].get("text")) in labels for w in free]
        values = [w for w, lbl in zip(free, is_label) if not lbl and _norm_header(by_id[w].get("text"))]
        after = [free[i + 1] for i, lbl in enumerate(is_label[:-1]) if lbl and not is_label[i + 1]]
        pick = values if len(values) == 1 else after if len(after) == 1 else []
        if pick and _valid_for(spec.kind, by_id[pick[0]].get("text") or ""):
            pointers[fname] = Pointer(block_ids=(pick[0],), join=None)
            claimed.add(pick[0])
            changed = True

    # (e) Phase 1: line-item columns citing a whole UNSTRUCTURED text row (a
    # LINE without cells, e.g. "WHOLE MILK 1GAL 1 @ 4.29 4.29") -> that row's
    # own words: numeric columns take the row's last numeric words in schema
    # column order, a single text column the words before them. Kept only
    # when the schema's row arithmetic then holds; otherwise no change.
    rows: dict[tuple[str, int, str], dict[str, str]] = {}
    for fname, ptr in pointers.items():
        key = parse_table_key(fname, ctx.schema)
        blk = by_id.get(ptr.block_ids[0]) if len(ptr.block_ids) == 1 else None
        if key is None or blk is None or blk.get("kind") != "LINE" or blk.get("cells"):
            continue
        rows.setdefault((key[0], key[1], ptr.block_ids[0]), {})[key[2]] = fname
    for (table, idx, bid), cols in rows.items():
        columns = ctx.schema.table_columns(table) or {}
        # Phase 2 "count" columns ("Cash 18 412.35") are numeric words too
        numeric = [c for c in columns if c in cols
                   and columns[c].kind in ("money", "number", "count", "quantity")]
        words = _line_words(bid, ctx.blocks)
        nums = [w for w in words if w in by_id and _valid_for("money", by_id[w].get("text") or "")]
        if not numeric or len(nums) < len(numeric):
            continue
        picked = nums[-len(numeric):]
        new = {cols[c]: Pointer(block_ids=(w,), join=None) for c, w in zip(numeric, picked)}
        texts = [c for c in columns if c in cols and c not in numeric]
        lead = words[:words.index(picked[0])]
        if len(texts) == 1 and lead:
            new[cols[texts[0]]] = Pointer(
                block_ids=tuple(lead), join="concat_whitespace" if len(lead) > 1 else None)
        trial = finalize(ExtractionResult(pointers={**pointers, **new}, values={}),
                         ctx.schema, ctx.blocks)
        row_rules = [
            c for c in verify(trial, ctx.blocks, ctx.schema)
            if c.check == "arithmetic_consistency"
            and (k := parse_table_key(c.field_name, ctx.schema)) is not None and k[:2] == (table, idx)
        ]
        if all(c.passed for c in row_rules) and (row_rules or len(nums) == len(numeric)):
            pointers.update(new)
            changed = True

    # (i) Phase 5 staging: a line-item cell left out of the extraction
    # although its row and column place it on a printed source cell
    # (``printed_gap``) -> that cell, when its text is valid for the column.
    # A blank or unplaceable cell stays absent -- never zero.
    grid = grid_index(by_id)
    for table in ctx.schema.tables:
        columns = ctx.schema.table_columns(table) or {}
        rows = sorted({k[1] for n in pointers
                       if (k := parse_table_key(n, ctx.schema)) is not None and k[0] == table})
        for i in rows:
            for col, spec in columns.items():
                name = table_key(table, i, col)
                bid = printed_gap(ExtractionResult(pointers=pointers, values={}), name,
                                  ctx.schema, by_id, grid)
                if bid is not None and _valid_for(spec.kind, by_id[bid].get("text") or ""):
                    pointers[name] = Pointer(block_ids=(bid,), join=None)
                    changed = True

    # (h) Phase 4 staging: an optional field whose value is still unreadable
    # for its kind and whose citation carries none of the field's own labels
    # (on the block or just before it) cites no evidence for the field
    # ("Statement Period: X to Y" as a statement_date, "$15.00" as a
    # currency): withdrawn, as an optional field may be absent. A labelled
    # but unreadable value ("For the year ended 2026") stays and blocks.
    trial = finalize(ExtractionResult(pointers=dict(pointers), values={}), ctx.schema, ctx.blocks)
    unreadable = {c.field_name for c in verify(trial, ctx.blocks, ctx.schema)
                  if c.check == "value_format" and not c.passed}
    for fname, ptr in list(pointers.items()):
        spec = ctx.schema.fields.get(fname)
        if spec is None or spec.required or fname not in unreadable:
            continue
        labels = tuple(lbl.lower() for lbl in value_labels(spec))
        if not any(_label_adjacent(bid, labels, ctx.blocks) for bid in ptr.block_ids):
            del pointers[fname]
            changed = True

    if not changed:
        return None
    remapped = ExtractionResult(
        pointers=pointers, values={},
        input_tokens=result.input_tokens, output_tokens=result.output_tokens,
        cost_cents=result.cost_cents, mapping=mapping,
    )
    return finalize(remapped, ctx.schema, ctx.blocks)


def narrow_free(result: ExtractionResult, schema: KindSchema,
                blocks: Sequence[Block]) -> ExtractionResult:
    """Phase 3 staging: the free, evidence-grounded ``schema_remap`` applied
    right after extraction, so a value cited as its whole labelled line
    ("Statement Date: 2026-11-28") is narrowed even when only relaxed fields
    fail -- those never reach recovery and were persisted with the label.
    Kept only when it strictly reduces the failed checks; a result that
    verifies is returned unchanged."""
    before = {(c.field_name, c.check) for c in verify(result, blocks, schema) if not c.passed}
    if not before:
        return result
    ctx = RecoveryContext("", "", schema, list(blocks), extractor=None,  # type: ignore[arg-type]
                          ledger=None, spend_cap_cents=0)  # type: ignore[arg-type]
    out = _schema_remap(ctx, result)
    if out is None:
        return result
    after = {(c.field_name, c.check) for c in verify(out, blocks, schema) if not c.passed}
    return out if after < before else result


def run_ladder(
    ctx: RecoveryContext,
    first_result: ExtractionResult,
    first_checks: Sequence[CheckResult],
) -> RecoveryOutcome:
    """Walk D1 in order. Returns the final outcome.

    ``first_result`` and ``first_checks`` are the pre-ladder attempt whose
    failure triggered recovery. The ladder never re-runs the base extractor
    against the same blocks — each step changes an input.
    """
    current_result = first_result
    current_checks = list(first_checks)
    non_human_attempts = 0

    # Free, evidence-grounded correction before any paid step.
    if SCHEMA_REMAP not in ctx.attempted and not _passes(current_checks, ctx.schema):
        remapped = _schema_remap(ctx, current_result)
        if remapped is not None:
            ctx.attempted.append(SCHEMA_REMAP)
            current_result = remapped
            current_checks = verify(remapped, ctx.blocks, ctx.schema)

    for strategy in STRATEGY_ORDER:
        if _passes(current_checks, ctx.schema):
            return RecoveryOutcome(
                strategy=ctx.attempted[-1] if ctx.attempted else "none",
                result=current_result,
                checks=current_checks,
                passed=True,
                needs_human=False,
            )
        if strategy in ctx.attempted:
            continue  # dedupe
        # D2: if the next call would blow the cap, fall through to human.
        from ..config import get_settings

        if ctx.ledger.would_exceed(
            get_settings().max_extract_call_cost_cents, ctx.spend_cap_cents
        ):
            strategy = "human_review"

        ctx.attempted.append(strategy)

        if strategy == "parser_switch":
            if (
                ctx.alt_parser is None
                or ctx.raw_bytes is None
                or ctx.mime_type is None
            ):
                continue
            # Image inputs (JPEG/PNG/TIFF) are not parseable by
            # the PDF-only alt parsers; skip the rung instead of crashing.
            try:
                ctx.blocks = ctx.alt_parser.parse(ctx.raw_bytes, mime_type=ctx.mime_type)
            except NotSupportedYet:
                continue
            ctx.ledger.add("parse", cost_cents=0)
            current_result, current_checks = _run_and_verify(ctx)
            non_human_attempts += 1

        elif strategy == "field_reread":
            # Narrow the block set to failing fields' cited pages only.
            fails = set(failed_fields(current_checks))
            cited_pages: set[int] = set()
            for fname in fails:
                ptr = current_result.pointers.get(fname)
                if ptr is None:
                    continue
                by_id = {b["id"]: b for b in ctx.blocks}
                for bid in ptr.block_ids:
                    blk = by_id.get(bid)
                    if blk is not None:
                        cited_pages.add(int(blk.get("page", 1)))
            narrowed = [b for b in ctx.blocks if b.get("page") in cited_pages]
            if not narrowed:
                continue
            saved = ctx.blocks
            ctx.blocks = narrowed
            reread, reread_checks = _run_and_verify(ctx)
            ctx.blocks = saved
            if len(narrowed) == len(saved):
                current_result, current_checks = reread, reread_checks
            else:
                # Phase 5 staging: a re-read of SOME pages cannot replace the
                # whole result (it dropped page 2's rows and total). Only the
                # failing header fields take the re-read's evidence; table
                # cells keep theirs, as the re-read numbers its rows afresh.
                pointers = dict(current_result.pointers)
                for fname in fails:
                    if parse_table_key(fname, ctx.schema) is None and fname in reread.pointers:
                        pointers[fname] = reread.pointers[fname]
                current_result = finalize(ExtractionResult(
                    pointers=pointers, values={}, input_tokens=reread.input_tokens,
                    output_tokens=reread.output_tokens, cost_cents=reread.cost_cents,
                    mapping=dict(current_result.mapping)), ctx.schema, ctx.blocks)
                current_checks = verify(current_result, ctx.blocks, ctx.schema)
            non_human_attempts += 1

        elif strategy == "dual_read":
            if (
                ctx.dual_parser is None
                or ctx.raw_bytes is None
                or ctx.mime_type is None
            ):
                continue
            try:
                ctx.blocks = ctx.dual_parser.parse(ctx.raw_bytes, mime_type=ctx.mime_type)
            except NotSupportedYet:  # See parser_switch
                continue
            current_result, current_checks = _run_and_verify(ctx)
            non_human_attempts += 1

        elif strategy == "vision_fallback":
            if ctx.vision_extractor is None:
                continue
            saved = ctx.extractor
            ctx.extractor = ctx.vision_extractor
            current_result, current_checks = _run_and_verify(ctx)
            ctx.extractor = saved
            non_human_attempts += 1

        elif strategy == "human_review":
            return RecoveryOutcome(
                strategy="human_review",
                result=current_result,
                checks=list(current_checks),
                passed=False,
                needs_human=True,
            )

        # Stop after two non-human attempts.
        if non_human_attempts >= 2 and not _passes(current_checks, ctx.schema):
            return RecoveryOutcome(
                strategy="human_review",
                result=current_result,
                checks=list(current_checks),
                passed=False,
                needs_human=True,
            )

    return RecoveryOutcome(
        strategy=ctx.attempted[-1] if ctx.attempted else "none",
        result=current_result,
        checks=list(current_checks),
        passed=_passes(current_checks, ctx.schema),
        needs_human=not _passes(current_checks, ctx.schema),
    )
