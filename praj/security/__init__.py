"""H1 — PII masking (default-on for pii_structural kinds).

A single module. The masker runs on raw-layer text *before* persist and
*before* any model call. Dev uses regex detectors; prod swaps in Amazon
Comprehend via the ``detect`` adapter interface without changing callers.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass

# Order matters: more specific patterns first so a credit-card doesn't
# get swallowed by the generic account-number rule.
_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("EMAIL", re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")),
    # US SSN
    ("SSN", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    # Credit/Debit, 13-19 digit groups separated by space/dash/none
    ("CREDIT_DEBIT_NUMBER", re.compile(r"\b(?:\d[ -]?){13,19}\b")),
    ("PHONE", re.compile(r"\b(?:\+?\d{1,3}[-.\s]?)?\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}\b")),
    # IBAN-ish: 2 letters, 2 digits, 11-30 alphanumerics
    ("BANK_ACCOUNT_NUMBER", re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b")),
)


@dataclass(frozen=True)
class PiiSpan:
    start: int
    end: int
    label: str


# Shared fix: the digit-run patterns (card, phone, SSN) must not run across
# a calendar date into the reference printed next to it ("2026-11-03
# 4500217788 ..." on a statement line) -- that masked the date and, for a
# real card printed after a date, left the card's last groups unmasked.
# Date-shaped tokens (year 1900-2099, month 01-12, day 01-31; ISO or
# day-month-year) are blanked, same length so offsets hold, before those
# patterns run. Card groups (4-4-4-4, 4-6-5) never have a date's 4-2-2 or
# 2-2-4 shape.
_DATE_TOKEN = re.compile(
    r"(?<![\d-])(?:(?:19|20)\d{2}[-/.](?:0[1-9]|1[0-2])[-/.](?:0[1-9]|[12]\d|3[01])"
    r"|(?:0[1-9]|[12]\d|3[01])[-/.](?:0[1-9]|1[0-2])[-/.](?:19|20)\d{2})(?![\d-])"
)
_DIGIT_RUN_LABELS = {"SSN", "CREDIT_DEBIT_NUMBER", "PHONE"}


def _without_dates(text: str) -> str:
    return _DATE_TOKEN.sub(lambda m: "x" * len(m.group()), text)


# Phase 6 (payroll): identifiers with no fixed shape are masked when a label
# names them -- tax identifiers (EIN, NI number, SIN, UTR, PAN, TIN ...) and
# bank account / routing / sort-code numbers. Only the value is masked. A value
# printed already masked ("XXX-XX-1234", "****4417", "XXXXXX4417") is kept, so
# the last digits a payslip shows stay readable.
_LABEL_SEP = r"\s*[:#.,\-]?\s*(?:No\.?|Number|#)?\s*[:#.,\-]?\s*"
_ID_VALUE = r"(?P<v>[A-Z0-9]+(?:[ \-/.][A-Z0-9]+)*)(?![A-Za-z0-9])"
_LABELLED: tuple[tuple[str, re.Pattern[str], int], ...] = (
    ("TAX_ID", re.compile(
        r"(?<![A-Za-z])(?i:SSN|SIN|ITIN|FEIN|EIN|TIN|UTR|PAN|TFN|NINO|NI|"
        r"National\s+Insurance|Social\s+(?:Security|Insurance)|"
        r"Tax(?:payer)?\s*(?:ID|Identification|Reference|Ref))(?![A-Za-z])"
        + _LABEL_SEP + _ID_VALUE), 4),
    ("BANK_ACCOUNT_NUMBER", re.compile(
        r"(?<![A-Za-z])(?i:(?:Bank\s+)?(?:Account|Acct|A/C)|IBAN|Routing|ABA|"
        r"Sort\s*Code|BSB|IFSC|Transit)(?![A-Za-z])" + _LABEL_SEP + _ID_VALUE), 6),
)
_PUNCT = ",.;:()[]{}\"'"
_ALREADY_MASKED = re.compile(r"[X*\u2022]{2,}")
# "Social Security 1093.00", "NI 142.30": a payslip's tax lines are amounts.
_AMOUNT = re.compile(r"\d+(?:[ ,]\d{3})*\.\d{2}(?![.\d])")  # value starts with an amount


def _labelled(text: str) -> list[PiiSpan]:
    out = []
    for label, pat, min_digits in _LABELLED:
        for m in pat.finditer(text):
            v = m.group("v")
            alnum = re.sub(r"[^A-Za-z0-9]", "", v)
            if (sum(c.isdigit() for c in v) >= min_digits and len(alnum) >= 6
                    and not _ALREADY_MASKED.search(v) and not _AMOUNT.match(v)):
                out.append(PiiSpan(m.start("v"), m.end("v"), label))
    return out


def detect(text: str) -> list[PiiSpan]:
    """Return non-overlapping PII spans, first-match-wins."""
    spans: list[PiiSpan] = []
    occupied: list[tuple[int, int]] = []
    dateless = _without_dates(text)
    for label, pat in _PATTERNS:
        for m in pat.finditer(dateless if label in _DIGIT_RUN_LABELS else text):
            s, e = m.start(), m.end()
            if any(not (e <= os_ or s >= oe) for os_, oe in occupied):
                continue  # overlaps an earlier (higher-priority) span
            spans.append(PiiSpan(s, e, label))
            occupied.append((s, e))
    for sp in _labelled(dateless):
        if not any(not (sp.end <= os_ or sp.start >= oe) for os_, oe in occupied):
            spans.append(sp)
            occupied.append((sp.start, sp.end))
    spans.sort(key=lambda sp: sp.start)
    return spans


def mask(text: str, spans: Sequence[PiiSpan] | None = None) -> str:
    """Return ``text`` with every PII span replaced by ``[<LABEL>]``.

    The replacement is length-preserving where possible is not required —
    evidence block IDs are preserved; downstream code reads masked text.
    """
    if spans is None:
        spans = detect(text)
    if not spans:
        return text
    out: list[str] = []
    cursor = 0
    for sp in spans:
        out.append(text[cursor:sp.start])
        out.append(f"[{sp.label}]")
        cursor = sp.end
    out.append(text[cursor:])
    return "".join(out)


def mask_blocks(
    blocks: Iterable[dict],
    *,
    detector: Callable[[str], list[PiiSpan]] = detect,
) -> list[dict]:
    """Mask the ``text`` field in each raw-layer block, in place-safe copy.

    The block shape is ``{id, page, bbox, text, kind}`` — we keep every
    other field so the evidence contract (B1) still holds.
    """
    blocks = list(blocks)
    out = []
    for b in blocks:
        copy = dict(b)
        text = copy.get("text") or ""
        copy["text"] = mask(text, detector(text))
        # a table cell under a labelling header ("NI Number", "Account No")
        head = f"{b['column']}: " if b.get("column") and copy["text"] == text else ""
        if head:
            labelled = mask(head + text, detector(head + text))
            if labelled.startswith(head):
                copy["text"] = labelled[len(head):]
        out.append(copy)
    # Phase 6: a value is often split over several blocks -- the words of a
    # line ("4111 1111 1111 1111"), or a label and its value in neighbouring
    # spreadsheet / CSV cells ("NI Number" | "QQ123456C"). Each piece alone
    # does not look like PII, so pieces are also masked when they fall inside
    # a span detected on their line (parent / children links) or grid row.
    for context, members in _contexts(blocks):
        spans = detector(context[0])
        if not spans:
            continue
        for i, (start, end) in members:
            # wholly inside the span: a neighbour it only touches stays as printed
            hit = next((sp for sp in spans if sp.start <= start and end <= sp.end), None)
            if hit is not None and hit.label == "CREDIT_DEBIT_NUMBER" and sum(
                    c.isdigit() for c in blocks[i].get("text") or "") < 4:
                continue  # card groups have >= 4 digits; "191 106 6 43" is a stock row

            if hit is not None:
                out[i]["text"] = f"[{hit.label}]"
    return out


def _contexts(blocks: list[dict]) -> list[tuple[tuple[str], list[tuple[int, tuple[int, int]]]]]:
    """(line text,) with the offsets of the blocks it is made of."""
    index = {b.get("id"): i for i, b in enumerate(blocks)}
    kids: dict[int, list[int]] = {}
    for i, b in enumerate(blocks):
        for cid in b.get("children") or ():
            if cid in index:
                kids.setdefault(i, []).append(index[cid])
    for i, b in enumerate(blocks):
        p = index.get(b.get("parent"))
        if p is not None and i not in kids.get(p, []):
            kids.setdefault(p, []).append(i)
    out = []
    for p, members in kids.items():
        text, cursor, placed = blocks[p].get("text") or "", 0, []
        for i in members:
            piece = blocks[i].get("text") or ""
            at = text.find(piece, cursor) if piece else -1
            if at >= 0:
                core = piece.strip(_PUNCT)  # "41234567," -> its digits
                lead = piece.find(core) if core else 0
                placed.append((i, (at + lead, at + lead + max(len(core), 1))))
                cursor = at + len(piece)
        out.append(((text,), placed))
    rows: dict[tuple, list[int]] = {}
    for i, b in enumerate(blocks):
        if b.get("row") is not None and b.get("col") is not None and b.get("parent") is None:
            sheet = str(b.get("ref") or "").split("!")[0] if "!" in str(b.get("ref")) else ""
            rows.setdefault((b.get("page"), b.get("table_id"), sheet, b["row"]), []).append(i)
    for members in rows.values():
        if len(members) < 2:
            continue
        members.sort(key=lambda i: blocks[i]["col"])
        text, placed = "", []
        for i in members:
            piece = blocks[i].get("text") or ""
            text += ": " if text else ""
            placed.append((i, (len(text), len(text) + len(piece))))
            text += piece
        out.append(((text,), placed))
    return out
