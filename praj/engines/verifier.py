"""Verifier — Chapter 4 Step 5 + the B2 locality guard.

Checks, per canonical field of the applicable ``KindSchema``:
  1. Evidence present — the cited blocks exist and are non-empty. A
     REQUIRED field with no pointer fails; an OPTIONAL field with no
     pointer is recorded as ``not_present`` (passed) -- absence is a
     legitimate, non-fabricated outcome.
  2. Value matches evidence — the stored literal must equal what the
     deterministic copier produces from the cited blocks (strict
     grounding; unchanged since B3).
  3. Value format — the literal must normalize cleanly for
     the field's kind (a money value must be a complete amount, a date
     must be a real, unambiguous date). ``.25`` fails here.
  4. Normalized value — if the result carries a normalized
     value, it must equal the normalization of the grounded literal.
  5. Entity role — a party field with
     ``counterparty_labels`` must not be cited from another party's
     section (bill to / ship to / customer ...).
  6. B2 label-proximity — a neighbour label from the schema is on the
     same page as the cited block. For ``header_entity`` fields an
     unlabelled value may instead pass on header-entity evidence
     (``entity_evidence.header_entity_evidence``); weak or ambiguous
     evidence keeps the strict failure.

Additional (non-schema) fields are checked for evidence + grounding +
format with ``severity="advisory"``: recorded, never blocking.

Line-item cells are checked the same way but BLOCK: a line
item the model cited is exported data, so its value must be grounded and
valid for its column's kind; a column that is simply absent is never
checked (optional columns stay optional). A line-item cell must also cite
a cell-level block, not a whole delimited table row (``cell_granularity``).

Schema ``consistency_rules`` add arithmetic cross-checks (sum of line
amounts vs subtotal, subtotal + tax vs total), advisory unless a rule is
declared ``severity="blocking"``; operands may be signed, multiplied
(``op="product"``) or evaluated per table row (``scope="row"``). An
operand that was cited but holds no valid amount is recorded as a FAILED,
unverifiable check -- never as a pass; an operand that is absent skips the
rule (reported by ``rules_not_evaluated``) unless it is written optional
(``?tax_amount``: printed only when it applies, so absent contributes
nothing). ``magnitude=True`` compares absolute values (credit notes print
the same amounts as positive or negative).

Blocking: a failed ``severity="blocking"`` check on a strict-tier field
or on a line-item cell -- see ``is_blocking``.
"""
from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from itertools import combinations

from ..errors import EvidenceMismatch
from ..schemas import ConsistencyRule, FieldSpec, KindSchema
from .entity_evidence import counterparty_violation, header_entity_evidence
from .extraction import ExtractionResult, Pointer, copy_value
from .normalize import NIL_DASHES, canonical_unit, normalize, to_decimal
from .parsing import Block
from .schema_mapping import (
    ADDITIONAL,
    LINE_ITEM,
    classify,
    parse_table_key,
    spec_for,
    table_key,
    value_labels,
)


@dataclass(frozen=True)
class CheckResult:
    field_name: str
    # "evidence_present" | "label_proximity" | "value_format" |
    # "normalization" | "not_present" | "arithmetic_consistency"
    check: str
    passed: bool
    reason: str = ""
    # "advisory" failures are recorded but never block.
    severity: str = "blocking"


def is_blocking(check: CheckResult, schema: KindSchema) -> bool:
    """True when ``check`` is a failure that must stop auto-acceptance."""
    if check.passed or check.severity != "blocking":
        return False
    if check.check == "arithmetic_consistency":
        return True  # Phase 0: only rules declared severity="blocking" get here
    if check.check == "value_format":
        # Phase 4 staging: an optional field may be absent, but a value that is
        # present and unreadable for its kind is not accepted (it reached `done`
        # as "For the year ended 30 June 2026" with no date). recovery's free
        # remap withdraws an optional value whose citation carries none of the
        # field's labels -- that citation is not evidence for the field.
        return True
    if parse_table_key(check.field_name, schema) is not None:
        return True  # Cited line items / table cells are exported data
    spec = schema.fields.get(check.field_name)
    return spec is not None and spec.tier == "strict"


def _neighbour_hit(block: Block, labels: Sequence[str]) -> bool:
    text = (block.get("text") or "").lower()
    return any(lbl in text for lbl in labels)


def _same_page_neighbour(
    cited: Block,
    all_blocks: Sequence[Block],
    labels: Sequence[str],
) -> bool:
    """B2 fallback: any block on the same page whose text matches a label."""
    for b in all_blocks:
        if b.get("page") != cited.get("page"):
            continue
        if _neighbour_hit(b, labels):
            return True
    return False


_COMPUTING_JOINS = ("sum",)


def _names(column: str, spec: FieldSpec) -> set[str]:
    return {" ".join(re.findall(r"[a-z0-9]+", n.replace("_", " ").lower()))
            for n in (column, *spec.aliases)}


def _column_mismatch(fname: str, ptr: Pointer, schema: KindSchema,
                     blocks_by_id: dict[str, Block]) -> str:
    """Shared fix: a CSV / spreadsheet cell knows its header (``column``); a
    table cell cited from a column whose header names ANOTHER declared column
    of that table (a "Withdrawal" cell cited as ``credit``) is the wrong cell.
    Only for kinds that show cells with their columns (``grid_cells``)."""
    cell = parse_table_key(fname, schema) if schema.grid_cells else None
    if cell is None:
        return ""
    cols = schema.table_columns(cell[0]) or {}
    if cell[2] not in cols:
        return ""
    for bid in ptr.block_ids:
        head = (blocks_by_id.get(bid) or {}).get("column")
        if not head:
            continue
        h = " ".join(re.findall(r"[a-z0-9]+", str(head).lower()))
        if h in _names(cell[2], cols[cell[2]]):
            continue
        other = next((c for c, sp in cols.items() if c != cell[2] and h in _names(c, sp)), None)
        if other:
            return f"cited from the {head!r} column, which is {cell[0]}.{other}"
    return ""


def _join_violation(ptr: Pointer, spec: FieldSpec | None) -> str:
    """Reason a multi-block pointer breaks its field's ``allowed_joins``
    ("" when it does not). Empty ``allowed_joins`` = any join (unchanged
    behaviour for fields that declare none); single-block pointers have no join.

    Only a computing join is enforced: ``sum`` yields a value printed nowhere.
    Concatenations and ``pick_first`` copy printed text (grounding checks
    them), and Phase 0/1 declarations predate enforcement -- a date split
    over words ("14 Mar 2026") legitimately uses concat_whitespace."""
    if spec is None or not spec.allowed_joins or len(ptr.block_ids) < 2:
        return ""
    if ptr.join not in _COMPUTING_JOINS or ptr.join in spec.allowed_joins:
        return ""
    return f"join {ptr.join!r} not allowed (allowed: {', '.join(spec.allowed_joins)})"


def _check_field(
    fname: str,
    result: ExtractionResult,
    blocks: Sequence[Block],
    blocks_by_id: dict[str, Block],
    schema: KindSchema,
    *,
    severity: str,
    date_order: str | None,
) -> list[CheckResult]:
    spec = spec_for(fname, schema)
    ptr = result.pointers.get(fname)
    if ptr is None:
        if spec is not None and not spec.required and severity == "blocking":
            return [CheckResult(fname, "not_present", True, "optional field absent")]
        return [CheckResult(fname, "evidence_present", False, "no pointer returned", severity)]

    missing = [bid for bid in ptr.block_ids if bid not in blocks_by_id]
    if missing:
        return [CheckResult(fname, "evidence_present", False, f"missing blocks: {missing}", severity)]
    out = [CheckResult(fname, "evidence_present", True, severity=severity)]

    # Phase 3 (B3 allowed_joins): a multi-block pointer may only use a join
    # its field allows -- a printed total cited as join="sum" of other cells
    # is a computed value, not evidence.
    why = _join_violation(ptr, spec)
    if why:
        out.append(CheckResult(fname, "join_rule", False, why, severity))
        return out

    # One line-item column must not cite a whole delimited table
    # row that the parser split into cells (it carries the other columns too).
    if parse_table_key(fname, schema) is not None and any(
        blocks_by_id[bid].get("cells") for bid in ptr.block_ids
    ):
        out.append(CheckResult(
            fname, "cell_granularity", False,
            "cites a whole table row; cite the cell for this column", severity,
        ))
        return out

    why = _column_mismatch(fname, ptr, schema, blocks_by_id)
    if why:
        out.append(CheckResult(fname, "column_identity", False, why, severity))
        return out

    # Grounding: the copier is deterministic -- if the stored value
    # disagrees with what the copier produces, the extractor cheated.
    expected = copy_value(ptr, blocks_by_id)
    actual = str(result.values.get(fname, ""))
    if expected.strip() != actual.strip():
        out.append(CheckResult(
            fname, "evidence_present", False,
            f"value {actual!r} != copied evidence {expected!r}", severity,
        ))
        return out

    kind = spec.kind if spec is not None else "free_text"
    norm = normalize(kind, expected, date_order=date_order, labels=value_labels(spec),
                     allowed=spec.allowed_values if spec is not None else (),
                     dr_cr=spec.dr_cr if spec is not None else "")
    if not norm.ok:
        # H5: reason carries a code, never the document text.
        out.append(CheckResult(fname, "value_format", False, f"{kind}: {norm.reason}", severity))
        return out
    if fname in result.normalized and result.normalized[fname] != norm.value:
        out.append(CheckResult(
            fname, "normalization", False,
            "stored normalized value does not match grounded evidence", severity,
        ))
        return out

    # A party field cited from ANOTHER party's
    # section (bill to / ship to / customer ...) always fails, labelled or
    # not -- a vendor label elsewhere on the page must not let the buyer
    # pass as the vendor.
    if spec is not None and spec.counterparty_labels:
        for bid in ptr.block_ids:
            why = counterparty_violation(fname, spec, bid, blocks, schema)
            if why:
                out.append(CheckResult(fname, "entity_role", False, why, severity))
                return out

    if spec is not None and spec.neighbour_labels:
        cited = blocks_by_id[ptr.block_ids[0]]
        if not _same_page_neighbour(cited, blocks, spec.neighbour_labels):
            if spec.header_entity:
                # Unlabelled letterhead: accept only on header-entity
                # evidence; anything weak or ambiguous keeps the failure
                # (=> recovery / human review).
                ok, why = header_entity_evidence(fname, spec, result, blocks, schema)
                if ok:
                    out.append(CheckResult(fname, "header_entity", True, why, severity))
                    return out
                out.append(CheckResult(
                    fname, "label_proximity", False,
                    f"no neighbour label in {spec.neighbour_labels} on page "
                    f"{cited.get('page')}; header_entity: {why}",
                    severity,
                ))
                return out
            out.append(CheckResult(
                fname, "label_proximity", False,
                f"no neighbour label in {spec.neighbour_labels} on page {cited.get('page')}",
                severity,
            ))
            return out
        out.append(CheckResult(fname, "label_proximity", True, severity=severity))
    return out


def _amount(result: ExtractionResult, fname: str, schema: KindSchema,
            blocks_by_id: dict[str, Block]) -> Decimal | None:
    ptr = result.pointers.get(fname)
    if ptr is None or any(b not in blocks_by_id for b in ptr.block_ids):
        return None
    spec = spec_for(fname, schema)
    norm = normalize(spec.kind if spec else "money", copy_value(ptr, blocks_by_id),
                     labels=value_labels(spec), dr_cr=spec.dr_cr if spec else "")
    return to_decimal(norm.value) if norm.ok else None


def _unit(result: ExtractionResult, name: str, schema: KindSchema,
          blocks_by_id: dict[str, Block]) -> str | None:
    """Phase 5: unit of measure of a quantity -- printed with it ("45.5 kg"),
    else its row's ``unit`` column; None when neither is printed."""
    spec = spec_for(name, schema)
    ptr = result.pointers.get(name)
    if (spec is None or spec.kind != "quantity" or ptr is None
            or any(b not in blocks_by_id for b in ptr.block_ids)):
        return None
    unit = normalize("quantity", copy_value(ptr, blocks_by_id)).unit
    key = parse_table_key(name, schema)
    if unit is None and key is not None and "unit" in (schema.table_columns(key[0]) or {}):
        uptr = result.pointers.get(table_key(key[0], key[1], "unit"))
        if uptr is not None and all(b in blocks_by_id for b in uptr.block_ids):
            unit = canonical_unit(copy_value(uptr, blocks_by_id))
    return unit


def _operand(op: str) -> tuple[int, str]:
    """``-discounts`` -> (-1, "discounts"); ``-?discount`` -> (-1, "discount")."""
    op = op.strip()
    sign, op = (-1, op[1:].strip()) if op.startswith("-") else (1, op)
    return sign, op.removeprefix("?").strip()


def _optional(op: str) -> bool:
    """``?tax_amount`` / ``-?discount``: absent on the document = contributes nothing."""
    return op.strip().lstrip("-").strip().startswith("?")


_COLUMN_OPERAND = re.compile(r"^(\w+)\.(\w+)(?:\[(\w+)=([^\]]+)\])?$")


def _column_cells(result: ExtractionResult, name: str, schema: KindSchema,
                  blocks_by_id: dict[str, Block]) -> tuple[list[str], bool] | None:
    """``(cells, present)`` of a ``<table>.<column>`` operand, cells in row
    order; None when ``name`` is not a declared table column.

    Phase 2: ``<table>.<column>[<other column>=a|b]`` keeps the rows whose
    ``<other column>`` normalizes to one of the listed values (refund rows,
    card payments ...). Present = the column is cited at all (and, with a
    filter, the filter column too): then no matching row means zero; when
    either is absent the operand is absent (rule not evaluated).
    """
    m = _COLUMN_OPERAND.match(name)
    if m is None or schema.table_columns(m.group(1)) is None:
        return None
    table, col, fcol, wanted = m.groups()
    rows: dict[int, dict[str, str]] = defaultdict(dict)
    for n in result.pointers:
        if (c := parse_table_key(n, schema)) is not None and c[0] == table:
            rows[c[1]][c[2]] = n
    ordered = [r for _, r in sorted(rows.items())]
    present = any(col in r for r in ordered)
    if fcol is None:
        return [r[col] for r in ordered if col in r], present
    if not any(fcol in r for r in ordered):
        return [], False
    options = {o.strip().casefold() for o in wanted.split("|")}
    keep = []
    for r in ordered:
        if col not in r or fcol not in r:
            continue
        ptr = result.pointers[r[fcol]]
        if any(b not in blocks_by_id for b in ptr.block_ids):
            continue
        spec = spec_for(r[fcol], schema)
        norm = normalize(spec.kind if spec else "free_text", copy_value(ptr, blocks_by_id),
                         allowed=spec.allowed_values if spec else ())
        if norm.ok and str(norm.value).strip().casefold() in options:
            keep.append(r[col])
    return keep, present


_GRID_REF = re.compile(r"^(.*?)row (\d+) col (\d+)$")
_SHEET_REF = re.compile(r"^(.*!)([A-Z]+)(\d+)$")
Grid = tuple[dict[str, tuple[str, int, int]], dict[tuple[str, int, int], str]]


def _cell_pos(b: Block) -> tuple[str, int, int] | None:
    if b.get("kind") in ("CELL", "MERGED_CELL") and b.get("row") and b.get("col"):
        return str(b.get("table_id")), int(b["row"]), int(b["col"])
    ref = str(b.get("ref") or "")
    if m := _GRID_REF.match(ref):
        return m[1], int(m[2]), int(m[3])
    if m := _SHEET_REF.match(ref):
        col = 0
        for ch in m[2]:
            col = col * 26 + ord(ch) - 64
        return m[1], int(m[3]), col
    return None


def grid_index(blocks_by_id: dict[str, Block]) -> Grid:
    """Phase 5 staging: ``(pos, at)`` -- every printed table cell's position
    ``(grid, row, col)`` for the cell and the words / lines inside it, and
    the cell block at each position."""
    pos: dict[str, tuple[str, int, int]] = {}
    at: dict[tuple[str, int, int], str] = {}
    for bid, b in blocks_by_id.items():
        if (p := _cell_pos(b)) is not None:
            pos[bid] = p
            at.setdefault(p, bid)
            for c in b.get("children") or ():
                pos.setdefault(str(c), p)
    for bid, b in blocks_by_id.items():  # a Textract LINE whose words fill one cell
        kids = {pos.get(str(c)) for c in b.get("children") or ()}
        if bid not in pos and len(kids) == 1 and None not in kids:
            pos[bid] = kids.pop()  # type: ignore[assignment]
    return pos, at


def printed_gap(result: ExtractionResult, name: str, schema: KindSchema,
                blocks_by_id: dict[str, Block], grid: Grid) -> str | None:
    """Phase 5 staging: the source cell of a line-item cell the extraction
    left out -- its row's other cells and the column's cells in other rows
    place it on one printed grid position, and that cell holds text no
    field of the document cites. None when the cell is blank, unplaceable or
    ambiguous (an absent cell then stays absent, never zero)."""
    key = parse_table_key(name, schema)
    if key is None or name in result.pointers:
        return None
    pos, at = grid
    row_at: set[tuple[str, int]] = set()
    cols: set[int] = set()
    cited = {pos.get(b, b) for ptr in result.pointers.values() for b in ptr.block_ids}
    for n, ptr in result.pointers.items():
        k = parse_table_key(n, schema)
        if k is None or k[0] != key[0] or len(ptr.block_ids) != 1:
            continue
        p = pos.get(ptr.block_ids[0])
        if k[1] == key[1]:
            if p is not None:
                row_at.add(p[:2])
        elif k[2] == key[2] and p is not None:
            cols.add(p[2])
    if len(row_at) != 1 or len(cols) != 1:
        return None
    here = (*row_at.pop(), cols.pop())
    bid = at.get(here)  # type: ignore[arg-type]
    text = str(blocks_by_id[bid].get("text") or "").strip() if bid is not None else ""
    if here in cited or bid in cited or not text or text in NIL_DASHES:
        return None  # blank or a printed nil: leaving it out loses no value
    return bid


def _operand_value(result: ExtractionResult, name: str, schema: KindSchema,
                   blocks_by_id: dict[str, Block], *, count: bool = False,
                   ) -> tuple[Decimal | None, bool]:
    """``(value, cited)`` for a field or a ``<table>.<column>`` sum (or, with
    ``count``, the number of rows citing that column).

    ``cited`` without a value = the operand is on the document but holds no
    valid amount (unverifiable); neither = absent (rule not evaluated).
    """
    cc = _column_cells(result, name, schema, blocks_by_id)
    if cc is not None:
        cells, present = cc
        if not present:
            return None, False
        if count:
            return Decimal(len(cells)), True
        vals = [_amount(result, n, schema, blocks_by_id) for n in cells]
        if any(v is None for v in vals):
            return None, True
        return sum(vals, Decimal(0)), True  # type: ignore[arg-type]
    return _amount(result, name, schema, blocks_by_id), name in result.pointers


def _evaluate(rule: ConsistencyRule, target_name: str, operands: Sequence[tuple[str, str]],
              result: ExtractionResult, schema: KindSchema,
              blocks_by_id: dict[str, Block], grid: Grid | None = None) -> CheckResult | None:
    """One rule instance. ``operands`` = (as written, field/column name).
    None = not evaluated (target or an operand absent -- never a pass).

    Phase 5 staging: a row cell left out of the extraction although its
    source cell is printed (``printed_gap``) fails as unverifiable instead
    -- a missing backordered quantity must not skip its row's check."""
    def left_out(written: str, name: str) -> CheckResult | None:
        if grid is None or printed_gap(result, name, schema, blocks_by_id, grid) is None:
            return None
        return CheckResult(target_name, "arithmetic_consistency", False,
                           f"unverifiable: {written} is printed but was not extracted",
                           rule.severity)

    target = _amount(result, target_name, schema, blocks_by_id)
    if target is None:
        return left_out(rule.target, target_name) if target_name not in result.pointers else None
    if rule.requires_any and not any(
            _operand_value(result, n, schema, blocks_by_id)[1] for n in rule.requires_any):
        return None
    # Phase 3: a value cited through a join its field does not allow (a total
    # cited as join="sum" of the cells it is checked against) cannot verify.
    for name in (target_name, *(n for _, n in operands)):
        cc = _column_cells(result, name, schema, blocks_by_id)
        for cell in (cc[0] if cc is not None else [name]):
            ptr = result.pointers.get(cell)
            if ptr is not None and _join_violation(ptr, spec_for(cell, schema)):
                return CheckResult(
                    target_name, "arithmetic_consistency", False,
                    f"unverifiable: {cell} cites a join its field does not allow",
                    rule.severity,
                )
    if rule.op == "sum":
        # Phase 5: quantities in different units are never added together.
        names = [target_name]
        for _, n in operands:
            cc = _column_cells(result, n, schema, blocks_by_id)
            names.extend(cc[0] if cc is not None else [n])
        if len({u for n in names if (u := _unit(result, n, schema, blocks_by_id))}) > 1:
            if rule.scope == "document":
                return None  # a column of mixed units has no total to check
            return CheckResult(target_name, "arithmetic_consistency", False,
                               "unverifiable: quantities in different units", rule.severity)
    total = Decimal(1) if rule.op == "product" else Decimal(0)
    expenses_negative = any(
        (v := _operand_value(result, n, schema, blocks_by_id)[0]) is not None and v < 0
        for n in rule.expense_sign_from)
    for written, name in operands:
        sign, _ = _operand(written)
        v, cited = _operand_value(result, name, schema, blocks_by_id,
                                  count=rule.op == "count")
        if v is None:
            if cited:
                # A cited operand without a valid amount makes the
                # rule unverifiable -- recorded as a failure, never as a pass.
                return CheckResult(
                    target_name, "arithmetic_consistency", False,
                    f"unverifiable: {written} has no valid amount", rule.severity,
                )
            if (gap := left_out(written, name)) is not None:
                return gap
            if _optional(written):
                continue  # declared optional: not printed => does not apply
            return None  # never treat an absent required operand as 0
        if sign < 0 and rule.expense_sign_from and not rule.magnitude:
            # charge or credit by its printed sign, under the statement's convention
            v = -v if expenses_negative else v
        elif rule.magnitude or sign < 0:
            # A subtracted operand is a deduction however it is printed
            # ("2.00" or "-2.00"); magnitude rules compare unsigned amounts.
            v = abs(v)
        total = total * sign * v if rule.op == "product" else total + sign * v
    if rule.magnitude:
        total, target = abs(total), abs(target)
    ok = abs(total - target) <= Decimal(str(rule.tolerance))
    if not ok and rule.summary_only and rule.op == "sum":
        extras = [v for n in rule.summary_only
                  if (v := _operand_value(result, n, schema, blocks_by_id)[0]) is not None]
        ok = any(abs(total + sum(c, Decimal(0)) - target) <= Decimal(str(rule.tolerance))
                 for r in range(1, len(extras) + 1) for c in combinations(extras, r))
    written_ops = ", ".join(w for w, _ in operands)
    return CheckResult(
        target_name, "arithmetic_consistency", ok,
        "" if ok else f"{rule.target} != {rule.op}({written_ops})",
        rule.severity,
    )


def _rule_instances(rule: ConsistencyRule, result: ExtractionResult,
                    schema: KindSchema) -> list[tuple[str, list[tuple[str, str]]]]:
    if rule.scope not in ("row", "running"):
        return [(rule.target, [(op, _operand(op)[1]) for op in rule.operands])]
    rows = sorted({
        c[1] for n in result.pointers
        if (c := parse_table_key(n, schema)) is not None and c[0] == rule.table
    })
    if rule.scope == "running":
        out = []
        anchor, since = (rule.seed if rule.seed in result.pointers else None), []
        for i in rows:
            since.append(i)
            here = table_key(rule.table, i, rule.target)
            if here not in result.pointers:
                continue
            if anchor is not None:
                out.append((here, [(anchor, anchor)] + [
                    (op, table_key(rule.table, j, _operand(op)[1]))
                    for j in since for op in rule.operands]))
            anchor, since = here, []
        return out
    return [
        (table_key(rule.table, i, rule.target),
         [(op, table_key(rule.table, i, _operand(op)[1])) for op in rule.operands])
        for i in rows
    ]


def _consistency(result: ExtractionResult, schema: KindSchema,
                 blocks_by_id: dict[str, Block],
                 not_evaluated: list[str] | None = None) -> list[CheckResult]:
    out: list[CheckResult] = []
    grid = grid_index(blocks_by_id) if any(r.scope == "row" for r in schema.consistency_rules) \
        else None
    for rule in schema.consistency_rules:
        for target_name, operands in _rule_instances(rule, result, schema):
            check = _evaluate(rule, target_name, operands, result, schema, blocks_by_id,
                              grid if rule.scope == "row" else None)
            if check is not None:
                out.append(check)
            elif not_evaluated is not None:
                not_evaluated.append(target_name)
    return out


def rules_not_evaluated(result: ExtractionResult, blocks: Sequence[Block],
                        schema: KindSchema) -> list[str]:
    """Rule targets skipped because a value they need is absent. Reported
    downstream as "not evaluated" -- distinct from passed and from failed."""
    skipped: list[str] = []
    _consistency(result, schema, {b["id"]: b for b in blocks}, skipped)
    return skipped


def verify(
    result: ExtractionResult,
    blocks: Sequence[Block],
    schema: KindSchema,
    *,
    date_order: str | None = None,
) -> list[CheckResult]:
    """Run every check and return the per-field result list.

    Does NOT raise — the workflow decides what to do with blocking failures.
    """
    checks: list[CheckResult] = []
    blocks_by_id = {b["id"]: b for b in blocks}

    for fname in schema.fields:
        checks.extend(_check_field(
            fname, result, blocks, blocks_by_id, schema,
            severity="blocking", date_order=date_order,
        ))

    # Additional fields: advisory. Line-item cells: blocking.
    for fname in result.pointers:
        if fname in schema.fields:
            continue
        cls = classify(fname, schema)
        if cls not in (ADDITIONAL, LINE_ITEM):
            continue
        checks.extend(_check_field(
            fname, result, blocks, blocks_by_id, schema,
            severity="blocking" if cls == LINE_ITEM else "advisory",
            date_order=date_order,
        ))

    checks.extend(_consistency(result, schema, blocks_by_id))
    checks.extend(_duplicate_rows(result, schema, blocks_by_id))
    return checks


def _duplicate_rows(result: ExtractionResult, schema: KindSchema,
                    blocks_by_id: dict[str, Block]) -> list[CheckResult]:
    """Phase 3 staging: one printed transaction read as two table rows. A
    money cell's evidence is resolved to its words (a LINE or CELL to its
    children: Textract's LINE and CELL list the same WORDs); a row whose
    money cell cites a word another row already cited is that row again,
    from another representation of the page. A transaction legitimately
    repeated is printed twice and cites different words, so it passes."""
    owner: dict[str, tuple[str, int]] = {}
    out: list[CheckResult] = []
    for fname in sorted(result.pointers, key=lambda n: (parse_table_key(n, schema) or ("", -1, ""))[:2]):
        key = parse_table_key(fname, schema)
        if key is None:
            continue
        spec = (schema.table_columns(key[0]) or {}).get(key[2])
        if spec is None or spec.kind != "money":
            continue
        words = {str(w) for bid in result.pointers[fname].block_ids
                 for w in ((blocks_by_id.get(bid) or {}).get("children") or [bid])}
        other = next((owner[w] for w in words if w in owner and owner[w] != key[:2]), None)
        if other is not None:
            out.append(CheckResult(
                fname, "row_duplicate", False,
                f"cites the same printed amount as {other[0]}[{other[1]}]", "blocking"))
            continue
        for w in words:
            owner.setdefault(w, key[:2])
    return out


def enforce(
    checks: Sequence[CheckResult],
    schema: KindSchema,
) -> None:
    """Raise ``EvidenceMismatch`` for a failed check on a strict-tier field."""
    for c in checks:
        if is_blocking(c, schema):
            raise EvidenceMismatch(f"{c.field_name}: {c.check} — {c.reason}")


def failed_fields(checks: Sequence[CheckResult]) -> list[str]:
    """Unique field names with at least one failed check."""
    seen: dict[str, bool] = {}
    for c in checks:
        if not c.passed and c.field_name not in seen:
            seen[c.field_name] = True
    return list(seen)
