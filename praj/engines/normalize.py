"""Value normalization for verified fields.

The copier (B3) produces the literal text the document shows. This module
turns that literal into a canonical, machine-comparable form per field
``kind`` -- money -> plain decimal string, date -> ISO-8601 -- WITHOUT
inventing anything:

- A value that does not parse cleanly is reported ``ok=False`` with a
  reason; the verifier turns that into a failed check. It is never coerced.
- Ambiguous inputs (``01/02/2026`` with no tenant date-order hint) are
  reported ``ok=False, ambiguous=True`` rather than guessed.
- Money must carry at least one digit before the decimal separator, so a
  truncated literal such as ``.25`` (the earlier fixture defect: the
  ``$536`` prefix was lost upstream) fails instead of silently becoming
  0.25.

Normalized values are stored ALONGSIDE the literal; grounding is always
checked on the literal.
"""
from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation

_WS = re.compile(r"\s+")


@dataclass(frozen=True)
class Normalized:
    ok: bool
    value: str | None = None
    reason: str = ""
    currency: str | None = None
    ambiguous: bool = False
    # Phase 5: unit of measure printed with a quantity ("45.5 kg"), canonical.
    unit: str | None = None


# ---------- money / number --------------------------------------------------

_CURRENCY_SYMBOLS = {
    "$": "USD", "US$": "USD", "€": "EUR", "£": "GBP", "₹": "INR", "¥": "JPY",
    "RS.": "INR", "RS": "INR", "A$": "AUD", "C$": "CAD", "S$": "SGD",
}
_ISO_CODE = re.compile(r"^[A-Z]{3}$")
_THOUSANDS_SPACE = re.compile(r"(?<=\d)[\s  '’](?=\d{3}\b)")

_US = re.compile(r"^\d{1,3}(,\d{3})+(\.\d+)?$|^\d+(\.\d+)?$")
_EU = re.compile(r"^\d{1,3}(\.\d{3})+(,\d+)?$|^\d+,\d{1,2}$")
_IN = re.compile(r"^\d{1,2}(,\d{2})+,\d{3}(\.\d+)?$")


def _strip_currency(text: str) -> tuple[str, str | None]:
    t = text.strip()
    upper = t.upper()
    # Longest symbols first so "US$" wins over "$".
    for sym in sorted(_CURRENCY_SYMBOLS, key=len, reverse=True):
        if upper.startswith(sym):
            return t[len(sym):].strip(), _CURRENCY_SYMBOLS[sym]
        if upper.endswith(sym):
            return t[: len(t) - len(sym)].strip(), _CURRENCY_SYMBOLS[sym]
    parts = t.split()
    if len(parts) == 2:
        if _ISO_CODE.match(parts[0].upper()):
            return parts[1], parts[0].upper()
        if _ISO_CODE.match(parts[1].upper()):
            return parts[0], parts[1].upper()
    return t, None


def _parse_decimal(body: str) -> Decimal | None:
    body = _THOUSANDS_SPACE.sub("", body)
    if _IN.match(body) or _US.match(body):
        # "1,234" (comma + exactly 3 digits) is a thousands separator.
        return Decimal(body.replace(",", ""))
    if _EU.match(body):
        return Decimal(body.replace(".", "").replace(",", "."))
    return None


def normalize_money(text: str) -> Normalized:
    raw = (text or "").strip()
    if not raw:
        return Normalized(False, reason="empty")
    negative = False
    body = raw
    if body.startswith("(") and body.endswith(")"):
        negative, body = True, body[1:-1].strip()
    elif body.endswith(")") and "(" not in body:
        # Phase 1: closing bracket of a note the amount ends, e.g. the last
        # word of "(includes VAT 20%: GBP 5.00)" -- punctuation, not a sign.
        body = body[:-1].strip()
    if body.startswith(("-", "−")):
        negative, body = True, body[1:].strip()
    elif body.endswith("-"):
        negative, body = True, body[:-1].strip()
    body, currency = _strip_currency(body)
    if body.startswith("-"):
        negative, body = True, body[1:].strip()
    if not body or not body[0].isdigit():
        # Covers ".25", "$.00", "Total: 5" etc. -- the value is incomplete
        # or the cited block contains more than the amount.
        return Normalized(False, reason="not_a_complete_amount", currency=currency)
    try:
        dec = _parse_decimal(body)
    except InvalidOperation:
        dec = None
    if dec is None:
        return Normalized(False, reason="unparseable_amount", currency=currency)
    if negative:
        dec = -dec
    return Normalized(True, value=str(dec), currency=currency)


def normalize_number(text: str) -> Normalized:
    raw = (text or "").strip()
    if not raw:
        return Normalized(False, reason="empty")
    neg = raw.startswith("-")
    body = raw[1:] if neg else raw
    if not body or not body[0].isdigit():
        return Normalized(False, reason="not_a_number")
    try:
        dec = _parse_decimal(body)
    except InvalidOperation:
        dec = None
    if dec is None:
        return Normalized(False, reason="not_a_number")
    return Normalized(True, value=str(-dec if neg else dec))


_PERCENT = re.compile(r"\s*(%|per\s*cent|percent)$", re.IGNORECASE)
# Phase 1: a quantity printed with a multiplication mark ("x2", "2x", "× 2").
_QTY_MARK = re.compile(r"^\s*[x×]\s*(?=\d)|(?<=\d)\s*[x×]\s*$", re.IGNORECASE)


def normalize_percent(text: str) -> Normalized:
    """``7.25%`` / ``7.25 %`` / ``7.25`` (a cell under a "%" header) -> ``7.25``."""
    raw = (text or "").strip()
    norm = normalize_number(_PERCENT.sub("", raw))
    return norm if norm.ok else Normalized(False, reason="not_a_percent")


def normalize_count(text: str) -> Normalized:
    """A whole, non-negative quantity (transaction count, units): ``1,204`` -> ``1204``."""
    norm = normalize_number(text)
    if not norm.ok:
        return Normalized(False, reason="not_a_count")
    dec = Decimal(norm.value or "0")
    if dec < 0:
        return Normalized(False, reason="negative_count")
    if dec != dec.to_integral_value():
        return Normalized(False, reason="not_a_whole_count")
    return Normalized(True, value=str(int(dec)))


# Phase 5: units of measure. Spellings of one unit share a canonical name;
# anything else is compared as printed (case-folded). No conversion between
# units is ever made (a box is not assumed to hold 12 each).
_UNIT_NAMES = {
    **dict.fromkeys(("ea", "each", "pc", "pcs", "piece", "pieces", "unit", "units", "nos", "no"),
                    "ea"),
    **dict.fromkeys(("kg", "kgs", "kilo", "kilos", "kilogram", "kilograms"), "kg"),
    **dict.fromkeys(("g", "gm", "gms", "gram", "grams"), "g"),
    **dict.fromkeys(("l", "lt", "ltr", "ltrs", "litre", "litres", "liter", "liters"), "l"),
    **dict.fromkeys(("ml", "millilitre", "millilitres", "milliliter", "milliliters"), "ml"),
    **dict.fromkeys(("m", "mtr", "mtrs", "metre", "metres", "meter", "meters"), "m"),
    **dict.fromkeys(("lb", "lbs", "pound", "pounds"), "lb"),
    **dict.fromkeys(("box", "boxes", "bx"), "box"),
    **dict.fromkeys(("case", "cases", "cs"), "case"),
    **dict.fromkeys(("pack", "packs", "pk", "pkt", "pkts"), "pack"),
    **dict.fromkeys(("pallet", "pallets", "plt"), "pallet"),
    **dict.fromkeys(("doz", "dozen", "dz"), "dozen"),
    **dict.fromkeys(("roll", "rolls"), "roll"),
    **dict.fromkeys(("hr", "hrs", "hour", "hours"), "hour"),
}
_QTY_UNIT = re.compile(r"^(.*?[\d)])\s*([A-Za-z][A-Za-z.²³]{0,11})$")


def canonical_unit(text: str) -> str | None:
    """``"KGs"`` -> ``"kg"``; ``"Each"`` -> ``"ea"``; empty -> None."""
    raw = _WS.sub(" ", (text or "").strip()).strip(".").casefold()
    return _UNIT_NAMES.get(raw, raw) or None


def normalize_quantity(text: str) -> Normalized:
    """A signed quantity, optionally with its unit of measure (Phase 5 stock
    movements): ``120``, ``45.5 kg``, ``-5``, ``(5)`` (a negative
    adjustment), ``+3``, ``24 EA``. The unit is reported, never applied."""
    raw = _WS.sub(" ", _QTY_MARK.sub("", (text or "").strip()))
    if not raw:
        return Normalized(False, reason="empty")
    unit = None
    m = _QTY_UNIT.match(raw)
    if m:
        raw, unit = m[1], canonical_unit(m[2])
    neg = False
    if raw.startswith("(") and raw.endswith(")"):
        raw, neg = raw[1:-1].strip(), True
    if raw.startswith("+"):
        raw = raw[1:].strip()
    norm = normalize_number(raw)
    if not norm.ok:
        return Normalized(False, reason="not_a_quantity")
    if neg:
        if norm.value.startswith("-"):
            return Normalized(False, reason="not_a_quantity")
        norm = Normalized(True, value=f"-{norm.value}" if Decimal(norm.value) else norm.value)
    return Normalized(True, value=norm.value, unit=unit)


def to_decimal(normalized_value: str | None) -> Decimal | None:
    if normalized_value is None:
        return None
    try:
        return Decimal(normalized_value)
    except InvalidOperation:
        return None


# ---------- dates -----------------------------------------------------------

_MONTHS = {
    m: i for i, names in enumerate(
        (
            (), ("jan", "january"), ("feb", "february"), ("mar", "march"),
            ("apr", "april"), ("may",), ("jun", "june"), ("jul", "july"),
            ("aug", "august"), ("sep", "sept", "september"), ("oct", "october"),
            ("nov", "november"), ("dec", "december"),
        )
    ) for m in names
}

_ISO = re.compile(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$")
_TIME_OF_DAY = re.compile(
    r"(?<=\d)(?:[ ,]+|T)\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?\s*(?:[ap]\.?m\.?)?"
    r"\s*(?:z|utc|gmt|[+-]\d{2}:?\d{2})?$",
    re.IGNORECASE,
)
_NUMERIC = re.compile(r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{2}|\d{4})$")
_DMY_TEXT = re.compile(r"^(\d{1,2})(?:st|nd|rd|th)?[\s\-/.]+([A-Za-z]{3,9})\.?[\s\-/.,]+(\d{2}|\d{4})$")
_MDY_TEXT = re.compile(r"^([A-Za-z]{3,9})\.?[\s\-/.]+(\d{1,2})(?:st|nd|rd|th)?,?[\s\-/.]+(\d{2}|\d{4})$")


# Phase 4: a financial statement heading prints its reporting date after a
# period phrase ("For the year ended 30 June 2026", "As at December 31, 2026",
# "Three months ended 31 March 2026"). The phrase is dropped and the rest is
# read by the rules below, so an ambiguous or comparative date still fails.
_PERIOD = (r"(?:(?:fiscal|financial)\s+)?(?:year|period|quarter|half[\s-]?year"
           r"|(?:\w+[\s-])?(?:months?|weeks?)(?:\s+period)?)")
_REPORTING_HEADING = re.compile(
    rf"^\(?\s*(?:(?:for\s+)?(?:the\s+)?{_PERIOD}\s+(?:ended|ending)|as\s+(?:at|of)|at)"
    r"\s*:?\s+(.+?)\s*\)?$",
    re.IGNORECASE,
)


def _year(y: str) -> int:
    return int(y) + 2000 if len(y) == 2 else int(y)


def _iso(y: int, m: int, d: int) -> Normalized:
    try:
        return Normalized(True, value=date(y, m, d).isoformat())
    except ValueError:
        return Normalized(False, reason="invalid_calendar_date")


def normalize_date(text: str, *, date_order: str | None = None) -> Normalized:
    """``date_order`` is a tenant hint: ``"DMY"`` or ``"MDY"``; None = unknown."""
    raw = _WS.sub(" ", (text or "").strip())
    if not raw:
        return Normalized(False, reason="empty")
    # Phase 1: a printed time of day after the date ("Dec 02, 2026 08:41 AM",
    # "2026-11-18 14:32", ISO "...T14:32:00Z") is not part of the date.
    raw = _TIME_OF_DAY.sub("", raw) or raw
    m = _REPORTING_HEADING.match(raw)
    if m:
        raw = m[1]
    m = _ISO.match(raw)
    if m:
        return _iso(int(m[1]), int(m[2]), int(m[3]))
    m = _DMY_TEXT.match(raw)
    if m and m[2].lower() in _MONTHS:
        return _iso(_year(m[3]), _MONTHS[m[2].lower()], int(m[1]))
    m = _MDY_TEXT.match(raw)
    if m and m[1].lower() in _MONTHS:
        return _iso(_year(m[3]), _MONTHS[m[1].lower()], int(m[2]))
    m = _NUMERIC.match(raw)
    if m:
        a, b, y = int(m[1]), int(m[2]), _year(m[3])
        if a > 12 and b <= 12:
            return _iso(y, b, a)  # unambiguously D/M
        if b > 12 and a <= 12:
            return _iso(y, a, b)  # unambiguously M/D
        if a == b:
            return _iso(y, a, b)
        if date_order == "DMY":
            return _iso(y, b, a)
        if date_order == "MDY":
            return _iso(y, a, b)
        return Normalized(False, reason="ambiguous_day_month", ambiguous=True)
    return Normalized(False, reason="unparseable_date")


# ---------- labels --------------------------------------------------------------

_LABEL_DELIM = re.compile(r"^\s*[:：]\s*")
# Text-like kinds only. A labelled money/date/number line must keep failing
# value_format so the recovery ladder narrows the citation to the exact value
# word (tighter evidence); multi-word text values cannot be narrowed that way.
_LABEL_SEPARATED_KINDS = frozenset({"free_text", "identifier", "enum", "currency"})
_NIL_KINDS = frozenset({"money", "quantity", "number", "count"})
NIL_DASHES = frozenset({"-", "–", "—", "−"})


def strip_label(text: str, labels: Sequence[str]) -> str:
    """``"Bill To: Beta Corp"`` -> ``"Beta Corp"`` when ``bill to`` is one of the
    FIELD'S OWN labels (schema-driven, never a global word list).

    The label must be followed by an explicit ``:`` -- or itself end in
    punctuation (``invoice #``, ``inv no.``) -- so a value that merely starts
    with a label word (``Customer Care Ltd``) is never cut. Returns the input
    unchanged when nothing matches or nothing would remain.
    """
    raw = (text or "").strip()
    low = raw.lower()
    for lbl in sorted({(l or "").strip().lower() for l in labels}, key=len, reverse=True):
        if not lbl or not low.startswith(lbl):
            continue
        rest = raw[len(lbl):]
        m = _LABEL_DELIM.match(rest)
        if m is None and not lbl[-1].isalnum() and (rest[:1].isspace() or lbl.endswith("#")):
            # Phase 1: a number sign may touch its value ("Order #A-1093").
            m = re.match(r"\s*", rest)
        if m is not None and rest[m.end():].strip():
            return rest[m.end():].strip()
    return raw


# ---------- currency ------------------------------------------------------------

# ISO 4217 active codes (reference data, 2025).
_ISO_4217_CODES = (
    "AED AFN ALL AMD ANG AOA ARS AUD AWG AZN BAM BBD BDT BGN BHD BIF BMD BND BOB BRL "
    "BSD BTN BWP BYN BZD CAD CDF CHF CLP CNY COP CRC CUP CVE CZK DJF DKK DOP DZD EGP "
    "ERN ETB EUR FJD FKP GBP GEL GHS GIP GMD GNF GTQ GYD HKD HNL HTG HUF IDR ILS INR "
    "IQD IRR ISK JMD JOD JPY KES KGS KHR KMF KPW KRW KWD KYD KZT LAK LBP LKR LRD LSL "
    "LYD MAD MDL MGA MKD MMK MNT MOP MRU MUR MVR MWK MXN MYR MZN NAD NGN NIO NOK NPR "
    "NZD OMR PAB PEN PGK PHP PKR PLN PYG QAR RON RSD RUB RWF SAR SBD SCR SDG SEK SGD "
    "SHP SLE SOS SRD SSP STN SVC SYP SZL THB TJS TMT TND TOP TRY TTD TWD TZS UAH UGX "
    "USD UYU UZS VES VND VUV WST XAF XCD XCG XOF XPF YER ZAR ZMW ZWG"
)
_ISO_4217 = frozenset(_ISO_4217_CODES.split())
# Symbols that name exactly one currency. "$", "¥", "kr", "Rs" are shared by
# several currencies and are NOT resolved without a code on the document.
_UNAMBIGUOUS_SYMBOLS = {
    "€": "EUR", "£": "GBP", "₹": "INR", "₩": "KRW", "₦": "NGN", "₱": "PHP", "₺": "TRY",
    "₫": "VND", "₪": "ILS", "฿": "THB", "₴": "UAH", "₽": "RUB",
    "US$": "USD", "A$": "AUD", "AU$": "AUD", "C$": "CAD", "CA$": "CAD", "NZ$": "NZD",
    "S$": "SGD", "HK$": "HKD", "R$": "BRL", "MX$": "MXN",
}
_AMBIGUOUS_SYMBOLS = frozenset({"$", "¥", "KR", "KR.", "RS", "RS.", "R", "₨"})


# Phase 4: currencies a financial statement names in words. Only names that
# denote one currency; a bare "dollars" / "pounds" / "francs" stays ambiguous.
_CURRENCY_NAMES = tuple((re.compile(rf"^(?:{pat})$", re.IGNORECASE), code) for pat, code in (
    (r"(?:u\.?s\.?|united states)\s+dollars?", "USD"),
    (r"canadian\s+dollars?", "CAD"), (r"australian\s+dollars?", "AUD"),
    (r"new zealand\s+dollars?", "NZD"), (r"singapore\s+dollars?", "SGD"),
    (r"hong kong\s+dollars?", "HKD"),
    (r"(?:pounds?\s+)?sterling|(?:british|uk)\s+pounds?(?:\s+sterling)?", "GBP"),
    (r"euros?", "EUR"), (r"japanese\s+yen", "JPY"), (r"swiss\s+francs?", "CHF"),
    (r"indian\s+rupees?", "INR"), (r"(?:chinese\s+)?renminbi|chinese\s+yuan", "CNY"),
    (r"south african\s+rand", "ZAR"), (r"mexican\s+pesos?", "MXN"),
))
_AMBIGUOUS_NAMES = re.compile(r"^(?:dollars?|pounds?|francs?|pesos?|rupees?|yen|yuan|kron[aeo]r?)$",
                              re.IGNORECASE)
# "(In thousands of US dollars)", "Amounts in pounds sterling", "USD '000",
# "(expressed in millions of euros)": the declaration and its scale are
# dropped here. The scale is not applied: amounts stay as printed, and the
# field's literal keeps the full declaration as evidence.
_SCALE = r"(?:thousands?|millions?|billions?|['’]?000s?|['’]000,000)"
_CURRENCY_DECLARATION = re.compile(
    r"^\(?\s*(?:(?:all\s+)?(?:amounts|figures)(?:\s+are)?"
    r"(?:\s+(?:expressed|stated|presented|shown|reported))?\s+)?"
    r"(?:(?:expressed|stated|presented|shown|reported)\s+)?in\s+"
    rf"(?:{_SCALE}\s+of\s+)?(.+?)\s*\)?$",
    re.IGNORECASE,
)
_TRAILING_SCALE = re.compile(rf"(?:[\s,(]+(?:in\s+)?{_SCALE}|['’]000s?)\)?$", re.IGNORECASE)


def normalize_currency(text: str) -> Normalized:
    """Currency fields hold a currency, never an amount: ``USD``, ``€``,
    ``USD ($)`` -> ISO code. ``$15.00`` fails (``amount_not_currency``); a
    bare ``$`` fails as ambiguous instead of being guessed as USD. A
    statement's declaration ("In thousands of US dollars") -> its currency."""
    raw = _WS.sub(" ", (text or "").strip())
    if not raw:
        return Normalized(False, reason="empty")
    m = _CURRENCY_DECLARATION.match(raw)
    if m:
        raw = m[1]
    raw = _TRAILING_SCALE.sub("", raw).strip(" ()") or raw
    for pat, code in _CURRENCY_NAMES:
        if pat.match(raw):
            return Normalized(True, value=code)
    if _AMBIGUOUS_NAMES.match(raw):
        return Normalized(False, reason="ambiguous_currency_name", ambiguous=True)
    if any(ch.isdigit() for ch in raw):
        return Normalized(False, reason="amount_not_currency")
    codes: set[str] = set()
    ambiguous = False
    for part in re.split(r"[\s()\[\]/,;]+", raw):
        if not part:
            continue
        up = part.upper()
        if part.isupper() and up in _ISO_4217:  # lower-case "all"/"top" are words, not codes
            codes.add(up)
        elif up in _UNAMBIGUOUS_SYMBOLS:
            codes.add(_UNAMBIGUOUS_SYMBOLS[up])
        elif up in _AMBIGUOUS_SYMBOLS:
            ambiguous = True
        else:
            return Normalized(False, reason="not_a_currency")
    if len(codes) == 1:
        return Normalized(True, value=codes.pop())
    if len(codes) > 1:
        return Normalized(False, reason="conflicting_currencies")
    return Normalized(False, reason="ambiguous_currency_symbol", ambiguous=ambiguous)


# ---------- dispatch ----------------------------------------------------------


def normalize(
    kind: str,
    text: str,
    *,
    date_order: str | None = None,
    labels: Sequence[str] = (),
    allowed: Sequence[str] = (),
    dr_cr: str = "",
) -> Normalized:
    """Normalize one literal according to the schema field ``kind``.

    ``labels`` are the field's own labels; a leading ``label:`` is separated
    from the value first. The literal itself is never modified -- grounding
    stays on the literal; only the normalized value is label-free.

    ``allowed`` (the field's ``allowed_values``) closes the vocabulary: the
    value must match one entry case- and whitespace-insensitively and is
    normalized to that entry's spelling; anything else fails.

    ``dr_cr`` (Phase 3, money only; the field's ``FieldSpec.dr_cr``) accepts
    a trailing DR / CR marker ("1,234.00 CR") and signs the amount by it:
    ``credit_positive`` (bank account: CR = in credit) or ``debit_positive``
    (card account: DR = owed). Empty = markers are not part of an amount.
    """
    if kind == "money" and dr_cr:
        m = _DR_CR.search(text or "")
        if m:
            norm = _normalize_kind(kind, text[:m.start()], date_order=date_order,
                                   labels=labels)
            if not norm.ok:
                return norm
            positive = m.group(1).upper() == ("CR" if dr_cr == "credit_positive" else "DR")
            mag = str(norm.value).lstrip("-")
            return Normalized(True, value=mag if positive or mag.strip("0.") == "" else f"-{mag}",
                              currency=norm.currency)
    norm = _normalize_kind(kind, text, date_order=date_order, labels=labels)
    if not allowed or not norm.ok:
        return norm
    want = _WS.sub(" ", str(norm.value)).casefold()
    for value in allowed:
        if _WS.sub(" ", value.strip()).casefold() == want:
            return Normalized(True, value=value, currency=norm.currency)
    return Normalized(False, reason="not_an_allowed_value")


# shortcut: trailing markers only ("1,234.00 CR"); a leading "CR 1,234.00" fails value_format.
_DR_CR = re.compile(r"(?<![A-Za-z])(DR|CR)\.?\s*$", re.IGNORECASE)


def _normalize_kind(
    kind: str,
    text: str,
    *,
    date_order: str | None,
    labels: Sequence[str],
) -> Normalized:
    if labels and kind in _LABEL_SEPARATED_KINDS:
        text = strip_label(text, labels)
    if kind in _NIL_KINDS and (text or "").strip() in NIL_DASHES:
        # Phase 5 staging: a lone dash printed in an amount / quantity cell is
        # the document's own nil ("Rejected: -", accounting format) -- zero
        # because the document prints it, not because a value is missing.
        return Normalized(True, value="0")
    if kind == "currency":
        return normalize_currency(text)
    if kind == "money":
        return normalize_money(text)
    if kind == "date":
        return normalize_date(text, date_order=date_order)
    if kind == "number":
        return normalize_number(_QTY_MARK.sub("", text or ""))
    if kind == "percent":
        return normalize_percent(text)
    if kind == "count":
        return normalize_count(text)
    if kind == "quantity":
        return normalize_quantity(text)
    collapsed = _WS.sub(" ", (text or "").strip())
    if not collapsed:
        return Normalized(False, reason="empty")
    return Normalized(True, value=collapsed)
