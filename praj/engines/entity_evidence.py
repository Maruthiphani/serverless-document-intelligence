"""Party / entity evidence for unlabelled header values.

Invoices usually print the issuing vendor as an unlabelled letterhead, so
the B2 neighbour-label rule cannot be satisfied for ``vendor_name`` even
when the extraction is correct. This module decides, from the document's
own blocks, whether a cited value is the header entity -- and refuses
when the evidence is weak or ambiguous, so the document goes to human
review.

Everything is driven by the ``FieldSpec`` (``header_entity``,
``counterparty_labels``) and by the schema (other fields' labels,
line-item column names); there are no vendor names, layouts or fixed
coordinates.

Evidence required for an unlabelled header entity (ALL must hold):
  1. Header section (reading order): the cited line is on the first page
     of its own document (an email attachment counts from its own first
     page, via the parser's ``part`` tag)
     and precedes the document body -- the first counterparty section,
     line-item table header or monetary line. If the parser supplies real
     bounding boxes, the line must also sit in the upper part of the page;
     position alone is never sufficient.
  2. Not a counterparty: the line is not inside a "bill to" / "ship to" /
     "customer" / ... section.
  3. Organisation-like: not a document title, address, contact detail,
     labelled field ("Invoice #: ..."), amount or date.
  4. Not shared: no other schema field cites the same block.
  5. Unique: it is the only organisation-like header line, or the only one
     carrying a legal-entity suffix (LLC, Ltd, GmbH, ...).
"""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

from ..schemas import FieldSpec, KindSchema
from .extraction import ExtractionResult
from .normalize import normalize_date, normalize_money
from .parsing import Block

_HEADER_MAX_TOP = 0.4  # only used when the parser provides normalized bboxes
_SECTION_MAX_LINES = 4

_TITLE_WORDS = {
    "invoice", "tax", "commercial", "proforma", "pro", "forma", "receipt",
    "statement", "purchase", "order", "quotation", "quote", "credit", "debit",
    "note", "bill", "original", "copy", "duplicate", "page", "of", "estimate",
    # Phases 2-4: titles of POS reports, statements and financial statements
    # ("Daily Sales Summary", "REFUND REPORT", "Statement of Cash Flows").
    "report", "reports", "sales", "summary", "daily", "shift", "end", "day", "z", "x",
    "refund", "refunds", "return", "returns", "transaction", "transactions", "journal",
    "account", "card", "balance", "sheet", "profit", "loss", "income", "cash", "flow",
    "flows", "financial", "position", "comprehensive", "and", "the", "for", "period",
    "year", "ended", "month", "consolidated", "statements", "changes", "in", "equity",
    "operations", "unaudited", "audited", "activity", "export", "history",
    # units lines: "(In thousands of US dollars)", "(Amounts in pounds sterling)"
    "thousands", "millions", "amounts", "expressed", "us", "dollars", "pounds", "sterling",
    "euros", "rupees", "lakhs", "crores", "except", "per", "share",
    "current", "savings", "deposit", "checking", "cheque",  # "Current Account Statement"
    # Phase 5: "Stock Movement Report", "Delivery Note", "Packing Slip",
    # "Goods Received Note", "Employee Expense Claim"
    "inventory", "stock", "movement", "valuation", "on", "hand", "count", "physical",
    "delivery", "packing", "slip", "dispatch", "despatch", "goods", "received", "list",
    "expense", "expenses", "claim", "reimbursement", "travel", "employee",
    # Phase 6: "Payslip", "Earnings Statement", "Payroll Summary Report", "Pay Advice"
    "payslip", "pay", "payroll", "earnings", "advice", "salary", "wage", "wages",
    "register", "remittance", "employer", "employees",
}
_LEGAL_SUFFIX = re.compile(
    r"\b(llc|l\.l\.c|inc|incorporated|ltd|limited|gmbh|co|corp|corporation|company|"
    r"plc|pvt|llp|lp|sa|s\.a|ag|bv|b\.v|srl|s\.r\.l|spa|s\.p\.a|pty|kg|oy|ab|nv|"
    r"sarl|kk|bhd|sdn)\b\.?",
    re.IGNORECASE,
)
_CONTACT = re.compile(r"@|www\.|https?://|\btel\b|\bphone\b|\bfax\b|\bemail\b|\+\d", re.IGNORECASE)
_POSTAL = re.compile(r"\b\d{4,}\b|\b[A-Z]{1,2}\d[A-Z\d]? ?\d[A-Z]{2}\b")
_ADDRESS = re.compile(r"\S+@\S+|https?://\S+|www\.\S+", re.IGNORECASE)
_CENTS = re.compile(r"\d[.,]\d{2}\)?-?$")


def _lower(b: Block) -> str:
    """Section text for label matching: an email address or URL is never a
    label ("customer@..." does not open a customer section)."""
    return _ADDRESS.sub(" ", (b.get("text") or "")).strip().lower()


def _has_label(text: str, labels: Sequence[str]) -> bool:
    return any(lbl in text for lbl in labels)


def _real_bbox(b: Block) -> list[float] | None:
    box = b.get("bbox") or []
    if len(box) == 4 and any(box) and all(0.0 <= float(v) <= 1.0 for v in box):
        return [float(v) for v in box]
    return None


def _lines(blocks: Sequence[Block], page: object) -> list[Block]:
    """Line-level blocks of one page in reading order (WORDs are folded
    into their lines; text-less structural blocks are skipped)."""
    return [
        b for b in blocks
        if b.get("page", 1) == page and b.get("kind") not in ("WORD", "CELL", "MERGED_CELL")
        and (b.get("text") or "").strip()
    ]


def _line_of(block_id: str, blocks: Sequence[Block]) -> str:
    """The line a cited block belongs to (a WORD maps to its parent LINE)."""
    for b in blocks:
        if b.get("id") == block_id:
            if b.get("parent"):
                return str(b["parent"])
            break
    for b in blocks:
        if block_id in (b.get("children") or ()) and b.get("kind") == "LINE":
            return str(b["id"])
    return block_id


def organisation_like(text: str) -> bool:
    t = (text or "").strip()
    letters = sum(ch.isalpha() for ch in t)
    if letters < 2 or ":" in t or _CONTACT.search(t):
        return False
    if t[:1].isdigit() or _POSTAL.search(t):
        return False  # street line / postcode line
    words = re.findall(r"[a-z]+", t.lower())
    if words and all(w in _TITLE_WORDS for w in words):
        return False  # document title ("TAX INVOICE", "Page 1 of 2")
    date = normalize_date(t)
    return not (normalize_money(t).ok or date.ok or date.ambiguous)


def _words(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", text.lower()))


def _label_lines(schema: KindSchema) -> set[str]:
    """Field labels as whole lines: a line that is only a label is no entity."""
    return {_words(lbl) for s in schema.fields.values() for lbl in s.neighbour_labels} | {
        _words(name.replace("_", " ")) for name in schema.fields} | {
        # Phase 2: a field's alias printed as its label ("Sales Date")
        _words(a.replace("_", " ")) for s in schema.fields.values() for a in s.aliases}


def _body_labels(schema: KindSchema) -> tuple[str, ...]:
    cols: list[str] = []
    for name, spec in (c for cols_ in schema.all_tables.values() for c in cols_.items()):
        cols.append(name.replace("_", " "))
        cols.extend(a.replace("_", " ") for a in spec.aliases)
    return tuple(c.lower() for c in cols)


def _is_table_header(text: str, column_words: Sequence[str]) -> bool:
    words = set(re.findall(r"[a-z]+", text))
    hits = {c for c in column_words if c and all(w in words for w in c.split())}
    # Phase 2: spreadsheets / CSV put each header cell on its own line
    # ("Department"), so a line that is exactly one column name counts too.
    return len(hits) >= 2 or " ".join(re.findall(r"[a-z]+", text)) in column_words


def _sections(
    lines: Sequence[Block], spec: FieldSpec, schema: KindSchema,
) -> tuple[int, set[str]]:
    """Return (index where the body starts, ids of counterparty lines)."""
    column_words = _body_labels(schema)
    other_labels = tuple(
        lbl for name, s in schema.fields.items() for lbl in s.neighbour_labels
    )
    body_start = len(lines)
    counterparty: set[str] = set()
    i = 0
    while i < len(lines):
        text = _lower(lines[i])
        if _has_label(text, spec.counterparty_labels):
            body_start = min(body_start, i)
            # The label line, plus the following lines of that block until
            # another label, a labelled field or a blank-equivalent.
            counterparty.add(str(lines[i].get("id")))
            j = i + 1
            while j < len(lines) and j <= i + _SECTION_MAX_LINES:
                nxt = _lower(lines[j])
                if ":" in nxt or _has_label(nxt, spec.neighbour_labels) or _has_label(
                    nxt, spec.counterparty_labels
                ) or _is_table_header(nxt, column_words):
                    break
                counterparty.add(str(lines[j].get("id")))
                j += 1
            i = j
            continue
        last = text.split()[-1] if text.split() else ""
        if _is_table_header(text, column_words) or (
            normalize_money(last).ok
            # Phase 1: an unlabelled line ending in a priced amount is an item
            # line (receipts often print items without a table header).
            and (_has_label(text, other_labels) or _CENTS.search(last))
        ):
            body_start = min(body_start, i)
        i += 1
    return body_start, counterparty


def counterparty_violation(
    fname: str, spec: FieldSpec, cited_id: str, blocks: Sequence[Block], schema: KindSchema,
) -> str | None:
    """Reason code when the cited value sits in another party's section."""
    if not spec.counterparty_labels:
        return None
    line_id = _line_of(cited_id, blocks)
    cited = next((b for b in blocks if b.get("id") == line_id), None)
    if cited is None:
        return None
    lines = _lines(blocks, cited.get("page", 1))
    _, counterparty = _sections(lines, spec, schema)
    return "counterparty_section" if line_id in counterparty else None


def header_entity_evidence(
    fname: str,
    spec: FieldSpec,
    result: ExtractionResult,
    blocks: Sequence[Block],
    schema: KindSchema,
) -> tuple[bool, str]:
    """(ok, reason_code) for an unlabelled header-entity value."""
    ptr = result.pointers.get(fname)
    if ptr is None:
        return False, "no_pointer"
    line_ids = {_line_of(bid, blocks) for bid in ptr.block_ids}
    if len(line_ids) != 1:
        return False, "spans_multiple_lines"
    line_id = next(iter(line_ids))
    by_id: Mapping[str, Block] = {str(b.get("id")): b for b in blocks}
    cited = by_id.get(line_id)
    if cited is None:
        return False, "no_pointer"
    # "first page" is the first page of the document the cited
    # block belongs to. Native parsers tag blocks of an embedded document
    # (an email attachment) with ``part``; its first page is the invoice's
    # first page even though the email envelope came before it. Blocks
    # without ``part`` (Textract, PDF, legacy checkpoints) are one document.
    part = cited.get("part", "")
    pages = sorted({b.get("page", 1) for b in blocks if b.get("part", "") == part},
                   key=lambda p: (str(type(p)), p))
    if pages and cited.get("page", 1) != pages[0]:
        return False, "not_first_page"

    lines = _lines(blocks, cited.get("page", 1))
    ids = [str(b.get("id")) for b in lines]
    if line_id not in ids:
        return False, "not_a_line"
    body_start, counterparty = _sections(lines, spec, schema)
    if line_id in counterparty:
        return False, "counterparty_section"
    if ids.index(line_id) >= body_start:
        return False, "not_in_header"
    box = _real_bbox(cited)
    if box is not None and box[1] > _HEADER_MAX_TOP:
        return False, "not_in_header"
    labels = _label_lines(schema)
    value = str(result.values.get(fname, ""))
    if not organisation_like(value) or _words(value) in labels:
        return False, "not_organisation_like"

    # Not shared with any other schema field (e.g. customer_name).
    cited_elsewhere: set[str] = set()
    for other, optr in result.pointers.items():
        if other == fname or other not in schema.fields:
            continue
        other_lines = {_line_of(b, blocks) for b in optr.block_ids}
        if line_id in other_lines:
            return False, f"shared_with_{other}"
        cited_elsewhere |= other_lines

    header = [
        b for b in lines[:body_start]
        if str(b.get("id")) not in counterparty
        and (_real_bbox(b) is None or _real_bbox(b)[1] <= _HEADER_MAX_TOP)  # type: ignore[index]
        and organisation_like(b.get("text") or "")
        and _words(b.get("text") or "") not in labels  # "TOTAL", "DATE": a label line
        and str(b.get("id")) not in cited_elsewhere  # Phase 1: evidence of another field
    ]
    header_ids = [str(b.get("id")) for b in header]
    if header_ids == [line_id]:
        return True, "unique_header_entity"
    suffixed = [str(b.get("id")) for b in header if _LEGAL_SUFFIX.search(b.get("text") or "")]
    if suffixed == [line_id]:
        return True, "unique_legal_entity_in_header"
    return False, "ambiguous_header_entity"
