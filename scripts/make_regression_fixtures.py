"""Final regression suite: fresh synthetic fixtures for every APPLICABLE
document-kind x file-format cell (docs/regression/matrix.md).

Usage (local only; needs requirements-fixtures.txt, and Microsoft Word/Excel for .doc/.xls):
    .venv\\Scripts\\python.exe scripts/make_regression_fixtures.py           # generate everything
    .venv\\Scripts\\python.exe scripts/make_regression_fixtures.py --check   # local validation only

Writes tests/fixtures/regression/<kind>/<kind>_<fmt>_<mode>_<size>.<ext> plus a
<same stem>.expected.json sidecar (the schema scripts/compare_extraction.py
scores), tests/fixtures/regression/manifest.csv and docs/regression/matrix.md.

Every document is new: seeded (deterministic) scenario, locale, currency,
parties and figures; totals computed in Decimal and every consistency rule in
the schema registry is re-evaluated against the truth before a file is written
(``_rule_violations``; ``expense_sign_from`` / ``summary_only`` are not modelled:
builders print expenses positive and list fees / interest as rows). Full payroll
identifiers (SSN / NI / SIN / PAN / TFN / PPSN, IBAN, routing + account) are
printed but never put in the truth, whether or not the pipeline's masking
catches them; identifiers printed already masked are in the truth. All names, companies and IDs are synthetic.
"""
from __future__ import annotations

import csv
import io
import json
import random
import re
import shutil
import struct
import sys
import tempfile
import zlib
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from email.message import EmailMessage
from email.policy import SMTP
from html import escape
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "tests" / "fixtures" / "regression"
MATRIX = ROOT / "docs" / "regression" / "matrix.md"
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))
from make_phase1_fixtures import _anonymise  # noqa: E402
from make_phase3_fixtures import _pdf_pages, fmt_in  # noqa: E402

D = Decimal
CENT = D("0.01")
SEED = 20261209


def r2(v: Decimal) -> Decimal:
    return v.quantize(CENT, rounding=ROUND_HALF_UP)


# ------------------------------------------------------------------ locales

_MON = ("January", "February", "March", "April", "May", "June", "July", "August",
        "September", "October", "November", "December")


@dataclass(frozen=True)
class Loc:
    code: str
    cur: str
    datefmt: str
    tax: str
    rate: Decimal
    fx: Decimal  # price scale vs USD
    cities: tuple[str, ...]
    suffix: tuple[str, ...]
    taxid: str
    colon: bool  # "Label: value" (True) or label / value columns


LOCS = {
    "US": Loc("US", "USD", "{b} {d}, {Y}", "Sales Tax", D("8.25"), D("1"),
              ("Austin, TX 78701", "Columbus, OH 43215", "Denver, CO 80202", "Raleigh, NC 27601"),
              ("Inc.", "LLC", "Corp."), "EIN", True),
    "GB": Loc("GB", "GBP", "{d} {b} {Y}", "VAT", D("20"), D("0.8"),
              ("Leeds LS1 4DT", "Bristol BS1 5TR", "Glasgow G2 3BZ", "Norwich NR2 1QA"),
              ("Ltd", "plc", "Ltd"), "VAT Reg No", False),
    "IE": Loc("IE", "EUR", "{d} {B} {Y}", "VAT", D("23"), D("0.92"),
              ("Dublin 2, D02 X285", "Cork T12 R2NC", "Galway H91 E2K7", "Limerick V94 T9PX"),
              ("Limited", "DAC", "Ltd"), "VAT No", False),
    "CA": Loc("CA", "CAD", "{Y}-{m}-{dd}", "HST", D("13"), D("1.37"),
              ("Toronto, ON M5V 2T6", "Ottawa, ON K1P 5G4", "Hamilton, ON L8P 4R5"),
              ("Inc.", "Ltd.", "Corp."), "BN", True),
    "IN": Loc("IN", "INR", "{dd}-{b}-{Y}", "GST", D("18"), D("83"),
              ("Pune 411001", "Bengaluru 560001", "Chennai 600002", "Ahmedabad 380009"),
              ("Pvt Ltd", "Private Limited", "LLP"), "GSTIN", True),
    "AU": Loc("AU", "AUD", "{dd} {b} {Y}", "GST", D("10"), D("1.5"),
              ("Melbourne VIC 3000", "Brisbane QLD 4000", "Perth WA 6000", "Hobart TAS 7000"),
              ("Pty Ltd", "Pty Ltd", "Ltd"), "ABN", False),
}
LOC_ORDER = ("US", "GB", "IE", "CA", "IN", "AU")


def fdate(iso: str, loc: Loc) -> str:
    d = date.fromisoformat(iso)
    return loc.datefmt.format(b=_MON[d.month - 1][:3], B=_MON[d.month - 1], d=d.day,
                              dd=f"{d.day:02d}", m=f"{d.month:02d}", Y=d.year)


def mny(v: Decimal, loc: Loc, dp: int = 2) -> str:
    v = v.quantize(D(1) if dp == 0 else CENT, rounding=ROUND_HALF_UP)
    if loc.cur == "INR":
        s = fmt_in(v)
        s = s[:-3] if dp == 0 else s
        return ("-" if v < 0 else "") + s
    return f"{v:,.{dp}f}"


def num(v: Decimal) -> Decimal:
    return D(str(v).replace(",", "").replace("(", "-").replace(")", ""))


def qty(v: Decimal) -> str:
    return f"{v.normalize():f}"


# ------------------------------------------------------------------ synthetic names

_STEMS = ("Quillfeather", "Saltmarsh", "Tarnwick", "Umberfield", "Vantor", "Wexcombe", "Yarrowby",
          "Zephyrine", "Ashcombe", "Bellmere", "Corrowan", "Duskvale", "Emberline", "Fernhollow",
          "Glenmara", "Hollinbrook", "Ivorydale", "Jessamine", "Kilnmoor", "Larchmont", "Marrowgate",
          "Netherby", "Orchardine", "Pellucid", "Rookwell", "Silverbirch", "Thornbury", "Upland",
          "Verdance", "Wolfridge")
_TRADES = {
    "it": ("Data Systems", "Network Solutions", "Digital Services"),
    "industrial": ("Industrial Supply", "Engineering", "Fasteners"),
    "food": ("Fine Foods", "Catering Supplies", "Provisions"),
    "office": ("Office Supplies", "Print & Pack", "Stationers"),
    "medical": ("Medical Supplies", "Healthcare", "Clinical Products"),
    "client": ("Hospitality Group", "Logistics", "Property Services", "Retail", "Holdings",
               "Construction", "Dental Clinic", "Architects"),
}
_CATALOG = {
    "it": [("Laptop docking station", "ea", 89, 240), ("27in IPS monitor", "ea", 159, 420),
           ("Cat6 patch cable 2m", "ea", 3, 9), ("Managed switch 24-port", "ea", 280, 690),
           ("Wireless access point", "ea", 120, 310), ("Endpoint security licence 12m", "ea", 28, 75),
           ("Rack UPS 1500VA", "ea", 390, 880), ("USB-C travel adapter", "ea", 19, 49),
           ("Helpdesk support", "hr", 65, 140), ("Network cabling install", "hr", 55, 110),
           ("Wireless keyboard and mouse", "ea", 35, 79), ("SSD 1TB NVMe", "ea", 69, 150),
           ("Laser printer toner", "ea", 45, 120), ("Headset noise cancelling", "ea", 59, 189),
           ("Cloud backup 500GB monthly", "ea", 12, 30)],
    "industrial": [("Hex bolt M10x40 zinc", "box", 11, 28), ("Hydraulic hose 3/8in", "m", 6, 18),
                   ("Bearing 6204-2RS", "ea", 4, 12), ("Nitrile safety gloves L", "box", 9, 22),
                   ("Cutting disc 115mm", "ea", 1, 4), ("Pallet stretch film", "roll", 14, 31),
                   ("Torque wrench 3/8in drive", "ea", 65, 180), ("Cable ties 300mm 100pk", "pk", 3, 8),
                   ("Welding rod E6013 5kg", "pk", 18, 42), ("Hi-vis vest class 2", "ea", 4, 11),
                   ("Pipe clamp 50mm", "ea", 2, 6), ("Lubricant spray 400ml", "ea", 5, 13),
                   ("Ear defenders SNR 30", "ea", 9, 25), ("Steel shims assorted", "pk", 12, 29),
                   ("V-belt A42", "ea", 7, 19)],
    "food": [("Arborio rice 5kg", "bag", 11, 19), ("Olive oil extra virgin 5L", "tin", 28, 52),
             ("Free-range eggs 30", "tray", 6, 11), ("Plain flour 16kg", "sack", 12, 21),
             ("Espresso beans 1kg", "bag", 18, 34), ("Oat milk 1L", "ctn", 1, 3),
             ("Parmesan wedge 1kg", "ea", 19, 32), ("Basmati rice 10kg", "bag", 16, 30),
             ("Tinned tomatoes 2.5kg", "tin", 3, 7), ("Unsalted butter 250g", "ea", 2, 4),
             ("Sea salt flakes 1kg", "tub", 6, 12), ("Dark chocolate 70% 2.5kg", "bag", 24, 49),
             ("Frozen peas 2.5kg", "bag", 4, 9), ("Smoked paprika 500g", "tub", 7, 15),
             ("Maple syrup 1L", "btl", 11, 22)],
    "office": [("A4 copier paper 80gsm", "box", 21, 39), ("Gel pens black 12pk", "pk", 6, 14),
               ("Lever arch files", "pk", 9, 19), ("Sticky notes 76x76 12pk", "pk", 5, 12),
               ("Desk organiser mesh", "ea", 8, 22), ("Whiteboard markers 4pk", "pk", 4, 9),
               ("Shredder bags 100pk", "pk", 12, 26), ("Ergonomic footrest", "ea", 25, 59),
               ("Monitor riser", "ea", 18, 45), ("Laminating pouches A4", "box", 7, 18),
               ("Archive boxes 10pk", "pk", 14, 30), ("Label tape 12mm", "ea", 9, 21),
               ("Document wallets 50pk", "pk", 8, 17), ("Stapler heavy duty", "ea", 15, 38),
               ("Envelopes C4 250", "box", 16, 33)],
    "medical": [("Nitrile exam gloves M 100", "box", 5, 11), ("Sterile gauze 10x10 100", "pk", 6, 14),
                ("Syringes 5ml 100", "box", 9, 19), ("Digital thermometer", "ea", 8, 22),
                ("Surgical masks IIR 50", "box", 5, 12), ("Alcohol wipes 200", "box", 4, 9),
                ("Blood pressure cuff adult", "ea", 18, 45), ("Wound dressing 10cm", "pk", 7, 16),
                ("Sharps container 5L", "ea", 4, 10), ("Examination couch roll", "roll", 3, 8),
                ("Pulse oximeter", "ea", 19, 49), ("Saline ampoules 20x10ml", "pk", 6, 13),
                ("Cotton swabs sterile 100", "pk", 3, 7), ("Disposable aprons 100", "pk", 6, 14),
                ("Hand sanitiser 5L", "ea", 15, 32)],
}
_VARIANTS = ("", " - bulk", " - grade A", " - twin pack", " - blue", " - grey", " - large", " - small")
_STREETS = ("Harrow", "Linden", "Quarry", "Mercer", "Foundry", "Wharf", "Chapel", "Orchard", "Kiln",
            "Weaver", "Cooper", "Tanner", "Granary", "Ropewalk")
_FIRST = ("Anika", "Bruno", "Celeste", "Dmitri", "Esme", "Farid", "Greta", "Hugo", "Ines", "Jonah",
          "Keiko", "Lorcan", "Mireille", "Nikhil", "Odette", "Pavel", "Rosalind", "Soren", "Talia",
          "Viktor", "Wanjiru", "Xander", "Yusuf", "Zara", "Aoife", "Bram", "Colm", "Delphine")
_LAST = ("Achterberg", "Bellweather", "Castellano", "Dunmore", "Eriksen", "Fairbrother", "Haverford",
         "Ilunga", "Jarrow", "Lisowski", "Marchetti", "Nakagawa", "Ostrowski", "Penhaligon",
         "Quaresma", "Rathbone", "Sundqvist", "Thistlewood", "Varga", "Whitcombe", "Kavanagh")
_IN_FIRST = ("Aarav", "Diya", "Ishaan", "Kavya", "Rohan", "Meera", "Vihaan", "Ananya", "Arjun", "Saanvi")
_IN_LAST = ("Kulkarni", "Deshpande", "Iyer", "Menon", "Bhatt", "Chatterjee", "Reddy", "Nair", "Joshi")


def company(r: random.Random, loc: Loc, trade: str) -> str:
    return f"{r.choice(_STEMS)} {r.choice(_TRADES[trade])} {r.choice(loc.suffix)}"


def person(r: random.Random, loc: Loc) -> str:
    if loc.code == "IN":
        return f"{r.choice(_IN_FIRST)} {r.choice(_IN_LAST)}"
    return f"{r.choice(_FIRST)} {r.choice(_LAST)}"


def address(r: random.Random, loc: Loc) -> str:
    return (f"{r.randint(2, 980)} {r.choice(_STREETS)} "
            f"{r.choice(('Street', 'Road', 'Avenue', 'Lane', 'Way'))}, {r.choice(loc.cities)}")


def taxid(r: random.Random, loc: Loc) -> str:
    n = lambda k: "".join(str(r.randint(0, 9)) for _ in range(k))  # noqa: E731
    return {"US": f"{n(2)}-{n(7)}", "GB": f"GB {n(3)} {n(4)} {n(2)}", "IE": f"IE{n(7)}W",
            "CA": f"{n(9)} RT0001", "IN": f"27AAB{r.choice('CFHP')}{n(4)}K1Z{n(1)}",
            "AU": f"{n(2)} {n(3)} {n(3)} {n(3)}"}[loc.code]


def amt(r: random.Random, lo: float, hi: float, loc: Loc) -> Decimal:
    return D(r.randint(int(lo * 100 * float(loc.fx)), int(hi * 100 * float(loc.fx)))) / 100


def day(r: random.Random) -> date:
    return date(2026, 1, 6) + timedelta(days=r.randint(0, 320))


# ------------------------------------------------------------------ document model


@dataclass
class Doc:
    """A printed document. ``party``/``foot``/kv values are templates: "{key}" is
    replaced by the printed form of field ``key``. Keys starting "_" are
    printed but are not ground truth (masked-away PII, prior-year figures)."""

    kind: str
    loc: Loc
    title: str
    party: list[str]
    head: list[tuple[str, str]]
    sections: list[tuple]  # ("table", tname, title, cols, foot) | ("kv", title, pairs)
    f: dict[str, str]
    t: dict[str, list[dict]] = field(default_factory=dict)
    dp: int = 2
    paren: bool = False  # negatives printed in parentheses
    txt_fixed: bool = False  # thermal-printer style text (no pipe tables)


def table(tname: str | None, title: str, cols: list[tuple[str, str]], foot: list[tuple] = ()) -> tuple:
    return ("table", tname, title, cols, list(foot))


def kvsec(title: str, pairs: list[tuple[str, str]]) -> tuple:
    return ("kv", title, pairs)


_REG = None


def schema(kind: str):
    global _REG
    if _REG is None:
        from praj.schemas import get_registry
        _REG = get_registry()
    return _REG.resolve("__default__", kind)


def _ftype(doc: Doc, key: str, tname: str | None = None) -> str:
    s = schema(doc.kind)
    if tname is None:
        spec = s.fields.get(key)
    else:
        cols = s.tables.get(tname) or (s.line_item_columns if tname == "line_items" else {})
        spec = cols.get(key)
    return spec.kind if spec is not None else "free_text"


def show(doc: Doc, v: str, kind: str) -> str:
    if v == "":
        return ""
    if kind == "date":
        return fdate(v, doc.loc)
    if kind == "money" and doc.paren and v.startswith("-"):
        return f"({v[1:]})"
    return v


def tpl(doc: Doc, s: str) -> str:
    return re.sub(r"\{(\w+)\}", lambda m: show(doc, doc.f[m[1]], _ftype(doc, m[1])), s)


def cell(doc: Doc, tname: str, row: dict, key: str) -> str:
    return show(doc, row.get(key, ""), _ftype(doc, key, tname))


def kv_pairs(doc: Doc, pairs: list[tuple[str, str]]) -> list[tuple[str, str]]:
    return [(label, tpl(doc, ref if "{" in ref else "{" + ref + "}")) for label, ref in pairs]


def grid(doc: Doc, sec: tuple) -> tuple[list[str], list[list[str]], list[list[str]], list[list[str]]]:
    """header, body rows, full-width foot rows, short (label/value) foot rows."""
    _, tname, _, cols, foot = sec
    head = [h for h, _ in cols]
    body = [[cell(doc, tname, row, k) for _, k in cols] for row in doc.t.get(tname, [])] if tname else []
    full = [[tpl(doc, c) for c in fr] for fr in foot if len(fr) == len(cols)]
    short = [[tpl(doc, c) for c in fr] for fr in foot if len(fr) != len(cols)]
    return head, body, full, short


def pad(cells: list[str], n: int) -> list[str]:
    return [""] * (n - len(cells)) + cells


def truth(doc: Doc) -> dict:
    fields = {k: v for k, v in doc.f.items() if not k.startswith("_") and v != ""}
    tables = {t: [{k: v for k, v in row.items() if not k.startswith("_") and v != ""} for row in rows]
              for t, rows in doc.t.items()}
    out = {"kind": doc.kind, "fields": fields}
    if "line_items" in tables:
        out["line_items"] = tables.pop("line_items")
    if tables:
        out["tables"] = tables
    return out


def field_count(t: dict) -> int:
    rows = [*t.get("line_items", []), *[r for rs in t.get("tables", {}).values() for r in rs]]
    return len(t["fields"]) + sum(len(r) for r in rows)


# ------------------------------------------------------------------ rule self-check


def _rule_violations(t: dict) -> list[str]:
    """Evaluate every registry consistency rule on the truth (Decimal)."""
    s = schema(t["kind"])
    f = t["fields"]
    tabs = {"line_items": t.get("line_items", []), **t.get("tables", {})}

    def col(op: str) -> list[Decimal] | None:
        tname, _, c = op.partition(".")
        flt = None
        if "[" in c:
            c, cond = c[:-1].split("[")
            fk, vals = cond.split("=")
            flt = (fk, set(vals.split("|")))
        rows = [r for r in tabs.get(tname, [])
                if flt is None or str(r.get(flt[0], "")).lower() in flt[1]]
        vals = [num(r[c]) for r in rows if c in r]
        has_col = any(flt[0] in r for r in tabs.get(tname, [])) if flt else False
        return vals if vals or has_col else None

    def val(op: str, row: dict | None) -> Decimal | list | None:
        if row is not None:
            return num(row[op]) if op in row else None
        if "." in op:
            return col(op)
        return num(f[op]) if op in f else None

    bad = []
    for rule in s.consistency_rules:
        scopes: list[dict | None]
        if rule.scope in ("row", "running"):
            scopes = tabs.get(rule.table, [])
        else:
            scopes = [None]
        if rule.scope == "running":
            prev = num(f[rule.seed]) if rule.seed in f else None
            moved = D(0)
            for i, row in enumerate(scopes):
                for op in rule.operands:
                    sign, name = (-1, op[1:]) if op.startswith("-") else (1, op)
                    name = name.lstrip("?")
                    if name in row:
                        moved += sign * num(row[name])
                if rule.target not in row:
                    continue
                if prev is not None and abs(prev + moved - num(row[rule.target])) > D(str(rule.tolerance)):
                    bad.append(f"{rule.target}[{i}] running")
                prev, moved = num(row[rule.target]), D(0)
            continue
        for i, row in enumerate(scopes):
            tv = val(rule.target, row) if row is not None else val(rule.target, None)
            if tv is None:
                continue
            terms, skip = [], False
            for op in rule.operands:
                neg = op.startswith("-")
                name = op.lstrip("-")
                opt = name.startswith("?")
                name = name.lstrip("?")
                v = val(name, row)
                if v is None:
                    skip = skip or not opt
                    continue
                vs = v if isinstance(v, list) else [v]
                if rule.op == "count":
                    terms.append(D(len(vs)))
                    continue
                if rule.magnitude:
                    vs = [abs(x) for x in vs]
                terms.extend(-abs(x) if neg else x for x in vs)
            if skip:
                continue
            if rule.requires_any and not any(
                    val(n, row) is not None for n in rule.requires_any):
                continue
            if rule.op == "product":
                total = D(1)
                for x in terms:
                    total *= x
            else:
                total = sum(terms, D(0))
            target = abs(tv) if rule.magnitude else tv
            if abs((abs(total) if rule.magnitude else total) - target) > D(str(rule.tolerance)):
                bad.append(f"[{rule.severity}] {rule.target}{'' if row is None else f'[{i}]'} "
                           f"= {rule.op}{rule.operands}: {tv} vs {total}")
    return bad


# ------------------------------------------------------------------ builders

ITEM_COLS = [("Description", "description"), ("Qty", "quantity"), ("Unit Price", "unit_price"),
             ("Amount", "amount")]


def line_items(r: random.Random, loc: Loc, trade: str, n: int) -> tuple[list[dict], Decimal]:
    pool = [(d + v, u, lo, hi) for v in _VARIANTS for d, u, lo, hi in _CATALOG[trade]]
    picks = pool[:len(_CATALOG[trade])] if n <= len(_CATALOG[trade]) else pool
    chosen = r.sample(picks, n)
    rows, sub = [], D(0)
    for desc, unit, lo, hi in chosen:
        q = D(r.randint(1, 24 if unit != "hr" else 16))
        p = amt(r, lo, hi, loc)
        a = r2(q * p)
        sub += a
        rows.append({"_code": f"{trade[:2].upper()}-{r.randint(1000, 9999)}", "description": desc,
                     "quantity": qty(q), "unit_price": mny(p, loc), "amount": mny(a, loc)})
    return rows, sub


def _n_items(r: random.Random, size: str) -> int:
    return r.randint(46, 52) if size == "multi" else r.randint(3, 7)


def b_invoice(r: random.Random, loc: Loc, size: str) -> Doc:
    trade = r.choice(list(_CATALOG))
    rows, sub = line_items(r, loc, trade, _n_items(r, size))
    tax = r2(sub * loc.rate / 100)
    d0 = day(r)
    f = {"vendor_name": company(r, loc, trade), "vendor_address": address(r, loc),
         "_taxid": f"{loc.taxid}: {taxid(r, loc)}",
         "invoice_number": f"{r.choice(('INV', 'SI', 'TI'))}-{d0.year}-{r.randint(1000, 9999)}",
         "invoice_date": d0.isoformat(), "due_date": (d0 + timedelta(days=r.choice((14, 30, 45)))).isoformat(),
         "purchase_order_number": f"PO-{r.randint(40000, 79999)}", "customer_name": company(r, loc, "client"),
         "currency": loc.cur, "subtotal": mny(sub, loc), "tax_amount": mny(tax, loc),
         "total_amount": mny(sub + tax, loc)}
    return Doc("invoice", loc, "TAX INVOICE" if loc.code in ("AU", "IN") else "INVOICE",
               ["{vendor_name}", "{vendor_address}", "{_taxid}"],
               [("Invoice No", "invoice_number"), ("Invoice Date", "invoice_date"),
                ("Due Date", "due_date"), ("PO Number", "purchase_order_number"),
                ("Bill To", "customer_name"), ("Currency", "currency")],
               [table("line_items", "", [("Item", "_code"), *ITEM_COLS],
                      [("Subtotal", "{subtotal}"), (f"{loc.tax} {loc.rate}%", "{tax_amount}"),
                       ("Total Due", "{total_amount}")])], f, {"line_items": rows})


def b_purchase_order(r: random.Random, loc: Loc, size: str) -> Doc:
    trade = r.choice(list(_CATALOG))
    rows, sub = line_items(r, loc, trade, _n_items(r, size))
    disc = r2(sub * D(r.choice((0, 2, 5))) / 100)
    ship = amt(r, 15, 120, loc)
    tax = r2((sub - disc) * loc.rate / 100)
    d0 = day(r)
    f = {"buyer_name": company(r, loc, "client"), "_addr": address(r, loc),
         "po_number": f"PO-{r.randint(100000, 999999)}", "order_date": d0.isoformat(),
         "delivery_date": (d0 + timedelta(days=r.randint(7, 28))).isoformat(),
         "supplier_name": company(r, loc, trade), "currency": loc.cur, "subtotal": mny(sub, loc),
         "discount_amount": mny(disc, loc) if disc else "", "tax_amount": mny(tax, loc),
         "shipping_amount": mny(ship, loc), "total_amount": mny(sub - disc + tax + ship, loc)}
    foot = [("Subtotal", "{subtotal}")] + ([("Discount", "{discount_amount}")] if disc else []) + [
        (f"{loc.tax}", "{tax_amount}"), ("Freight", "{shipping_amount}"), ("Order Total", "{total_amount}")]
    return Doc("purchase_order", loc, "PURCHASE ORDER", ["{buyer_name}", "{_addr}"],
               [("PO Number", "po_number"), ("Order Date", "order_date"), ("Required By", "delivery_date"),
                ("Supplier", "supplier_name"), ("Currency", "currency")],
               [table("line_items", "Order lines", ITEM_COLS, foot)], f, {"line_items": rows})


def b_receipt(r: random.Random, loc: Loc, size: str) -> Doc:
    trade = r.choice(("food", "office", "medical"))
    rows, sub = line_items(r, loc, trade, r.randint(3, 8))
    disc = r2(sub * D("0.05")) if r.random() < 0.4 else D(0)
    tax = r2((sub - disc) * loc.rate / 100)
    tip = r2(sub * D("0.1")) if trade == "food" and r.random() < 0.5 else D(0)
    total = sub - disc + tax + tip
    cash = r.random() < 0.4
    tendered = ((total // (10 * loc.fx)) + 1) * 10 * loc.fx if cash else D(0)
    tendered = r2(tendered)
    d0 = day(r)
    f = {"merchant_name": company(r, loc, trade if trade != "medical" else "client"),
         "merchant_address": address(r, loc), "receipt_number": f"{r.randint(1, 9):02d}-{r.randint(10000, 99999)}",
         "transaction_date": d0.isoformat(), "currency": loc.cur, "subtotal": mny(sub, loc),
         "discount_amount": mny(disc, loc) if disc else "", "tax_amount": mny(tax, loc),
         "tip_amount": mny(tip, loc) if tip else "", "total_amount": mny(total, loc),
         "payment_method": "Cash" if cash else r.choice(("Visa", "Mastercard", "Debit Card", "Amex")),
         "amount_tendered": mny(tendered, loc) if cash else "",
         "change_due": mny(tendered - total, loc) if cash else ""}
    pairs = [("Subtotal", "subtotal")] + ([("Member Discount", "discount_amount")] if disc else []) + [
        (f"{loc.tax} {loc.rate}%", "tax_amount")] + ([("Tip", "tip_amount")] if tip else []) + [
        ("TOTAL", "total_amount"), ("Paid by", "payment_method")] + (
        [("Tendered", "amount_tendered"), ("Change", "change_due")] if cash else [])
    return Doc("receipt", loc, "RECEIPT", ["{merchant_name}", "{merchant_address}"],
               [("Receipt", "receipt_number"), ("Date", "transaction_date"), ("Currency", "currency")],
               [table("line_items", "", ITEM_COLS), kvsec("", pairs)], f, {"line_items": rows},
               txt_fixed=True)


def _note(kind: str, r: random.Random, loc: Loc, size: str) -> Doc:
    trade = r.choice(list(_CATALOG))
    rows, sub = line_items(r, loc, trade, r.randint(2, 5))
    tax = r2(sub * loc.rate / 100)
    d0 = day(r)
    credit = kind == "credit_note"
    p = "credit_note" if credit else "debit_note"
    issuer = "vendor_name" if credit else "issuer_name"
    other = "customer_name" if credit else "recipient_name"
    reasons = (("Goods returned damaged in transit", "Pricing error on original invoice",
                "Short delivery credited", "Volume rebate Q3") if credit else
               ("Freight surcharge not invoiced", "Price variance on contract rate",
                "Additional units shipped", "Late payment interest"))
    f = {issuer: company(r, loc, trade), "_addr": address(r, loc),
         f"{p}_number": f"{'CN' if credit else 'DN'}-{d0.year}-{r.randint(100, 999)}",
         f"{p}_date": d0.isoformat(), "original_invoice_number": f"INV-{d0.year}-{r.randint(1000, 9999)}",
         other: company(r, loc, "client"), "reason": r.choice(reasons), "currency": loc.cur,
         "subtotal": mny(sub, loc), "tax_amount": mny(tax, loc), "total_amount": mny(sub + tax, loc)}
    word = "Credit" if credit else "Debit"
    return Doc(kind, loc, f"{word.upper()} NOTE", [f"{{{issuer}}}", "{_addr}"],
               [(f"{word} Note No", f"{p}_number"), ("Date", f"{p}_date"),
                ("Original Invoice", "original_invoice_number"), ("Customer", other),
                ("Reason", "reason"), ("Currency", "currency")],
               [table("line_items", "", ITEM_COLS,
                      [("Subtotal", "{subtotal}"), (f"{loc.tax} {loc.rate}%", "{tax_amount}"),
                       (f"Total {word}", "{total_amount}")])], f, {"line_items": rows})


def b_credit_note(r, loc, size):
    return _note("credit_note", r, loc, size)


def b_debit_note(r, loc, size):
    return _note("debit_note", r, loc, size)


def b_quotation(r: random.Random, loc: Loc, size: str) -> Doc:
    trade = r.choice(list(_CATALOG))
    rows, sub = line_items(r, loc, trade, r.randint(4, 9))
    disc = r2(sub * D(r.choice((3, 5, 10))) / 100)
    tax = r2((sub - disc) * loc.rate / 100)
    d0 = day(r)
    f = {"vendor_name": company(r, loc, trade), "_addr": address(r, loc),
         "quote_number": f"Q-{r.randint(10000, 99999)}", "quote_date": d0.isoformat(),
         "valid_until": (d0 + timedelta(days=30)).isoformat(), "customer_name": company(r, loc, "client"),
         "currency": loc.cur, "subtotal": mny(sub, loc), "discount_amount": mny(disc, loc),
         "tax_amount": mny(tax, loc), "total_amount": mny(sub - disc + tax, loc)}
    return Doc("quotation", loc, "QUOTATION", ["{vendor_name}", "{_addr}"],
               [("Quote No", "quote_number"), ("Quote Date", "quote_date"), ("Valid Until", "valid_until"),
                ("Prepared For", "customer_name"), ("Currency", "currency")],
               [table("line_items", "Proposed supply", ITEM_COLS,
                      [("Subtotal", "{subtotal}"), ("Discount", "{discount_amount}"),
                       (f"{loc.tax} {loc.rate}%", "{tax_amount}"), ("Total", "{total_amount}")])],
               f, {"line_items": rows})


def _split(r: random.Random, total: Decimal, n: int) -> list[Decimal]:
    cuts = sorted(r.sample(range(1, int(total * 100)), n - 1))
    pts = [0, *cuts, int(total * 100)]
    return [D(b - a) / 100 for a, b in zip(pts, pts[1:])]


def b_pos_sales_report(r: random.Random, loc: Loc, size: str) -> Doc:
    cats = r.sample(("Hot drinks", "Cold drinks", "Bakery", "Sandwiches", "Salads", "Snacks",
                     "Merchandise", "Gift cards", "Breakfast", "Desserts"), r.randint(4, 7))
    crow = [{"category": c, "quantity": str(r.randint(12, 240)), "amount": amt(r, 80, 1400, loc)} for c in cats]
    gross = sum(c["amount"] for c in crow)
    disc, refunds = r2(gross * D("0.02")), amt(r, 5, 60, loc)
    net = gross - disc - refunds
    tax = r2(net * loc.rate / 100)
    coll = net + tax
    methods = {"US": ("Cash", "Card", "Apple Pay"), "GB": ("Cash", "Card", "Contactless"),
               "IE": ("Cash", "Card", "Contactless"), "CA": ("Cash", "Debit", "Credit"),
               "IN": ("Cash", "UPI", "Card"), "AU": ("Cash", "EFTPOS", "Credit")}[loc.code]
    pays = [{"method": m, "count": str(r.randint(8, 160)), "amount": mny(a, loc)}
            for m, a in zip(methods, _split(r, coll, 3))]
    for c in crow:
        c["amount"] = mny(c["amount"], loc)
    d0 = day(r)
    f = {"store_name": company(r, loc, "food"), "_addr": address(r, loc), "report_date": d0.isoformat(),
         "report_number": f"Z-{r.randint(1000, 9999)}", "terminal_id": f"T{r.randint(1, 9):02d}",
         "gross_sales": mny(gross, loc), "discounts_total": mny(disc, loc),
         "refunds_total": mny(refunds, loc), "net_sales": mny(net, loc), "tax_total": mny(tax, loc),
         "total_collected": mny(coll, loc), "currency": loc.cur,
         "transaction_count": str(sum(int(p["count"]) for p in pays))}
    return Doc("pos_sales_report", loc, "Z REPORT - END OF DAY", ["{store_name}", "{_addr}"],
               [("Report", "report_number"), ("Terminal", "terminal_id"), ("Business Date", "report_date"),
                ("Currency", "currency")],
               [table("sales_categories", "Sales by category",
                      [("Category", "category"), ("Qty", "quantity"), ("Amount", "amount")]),
                kvsec("Totals", [("Gross Sales", "gross_sales"), ("Discounts", "discounts_total"),
                                 ("Refunds", "refunds_total"), ("Net Sales", "net_sales"),
                                 (f"{loc.tax}", "tax_total"), ("Total Collected", "total_collected"),
                                 ("Transactions", "transaction_count")]),
                table("payments", "Payments", [("Tender", "method"), ("Count", "count"), ("Amount", "amount")])],
               f, {"sales_categories": crow, "payments": pays}, txt_fixed=True)


def _times(r: random.Random, n: int) -> list[str]:
    mins = sorted(r.sample(range(7 * 60, 21 * 60), n))
    return [f"{m // 60:02d}:{m % 60:02d}" for m in mins]


def b_pos_transaction_report(r: random.Random, loc: Loc, size: str) -> Doc:
    n = r.randint(48, 56) if size == "multi" else r.randint(12, 18)
    rows, sales, refs = [], D(0), D(0)
    base = r.randint(20000, 80000)
    for i, tm in enumerate(_times(r, n)):
        typ = "sale" if r.random() < 0.85 or i == 0 else r.choice(("refund", "return"))
        a = amt(r, 3, 140, loc)
        if typ == "sale":
            sales += a
        else:
            refs += a
        rows.append({"time": tm, "receipt_number": f"R{base + i}", "type": typ,
                     "payment_method": r.choice(("Cash", "Card", "Mobile")),
                     "amount": mny(a if typ == "sale" else -a, loc)})
    d0 = day(r)
    f = {"store_name": company(r, loc, r.choice(("food", "office"))), "report_date": d0.isoformat(),
         "currency": loc.cur, "total_sales": mny(sales, loc), "total_refunds": mny(refs, loc),
         "net_total": mny(sales - refs, loc), "transaction_count": str(n)}
    return Doc("pos_transaction_report", loc, "TRANSACTION JOURNAL", ["{store_name}"],
               [("Date", "report_date"), ("Currency", "currency")],
               [table("transactions", "", [("Time", "time"), ("Receipt", "receipt_number"), ("Type", "type"),
                                           ("Tender", "payment_method"), ("Amount", "amount")]),
                kvsec("Summary", [("Total Sales", "total_sales"), ("Total Refunds", "total_refunds"),
                                  ("Net Total", "net_total"), ("Transactions", "transaction_count")])],
               f, {"transactions": rows})


def b_pos_refund_report(r: random.Random, loc: Loc, size: str) -> Doc:
    n = r.randint(5, 11)
    trade = r.choice(list(_CATALOG))
    d0 = day(r)
    rows, tot = [], D(0)
    for _ in range(n):
        a = amt(r, 4, 160, loc)
        tot += a
        rows.append({"date": (d0 - timedelta(days=r.randint(0, 6))).isoformat(),
                     "receipt_number": f"{r.randint(100, 999)}-{r.randint(10000, 99999)}",
                     "item": r.choice(_CATALOG[trade])[0],
                     "reason": r.choice(("Damaged", "Wrong size", "Changed mind", "Faulty", "Duplicate charge")),
                     "amount": mny(a, loc)})
    rows.sort(key=lambda x: x["date"])
    f = {"store_name": company(r, loc, trade), "report_date": d0.isoformat(), "currency": loc.cur,
         "total_refunds": mny(tot, loc), "refund_count": str(n)}
    return Doc("pos_refund_report", loc, "REFUNDS REPORT", ["{store_name}"],
               [("Week ending", "report_date"), ("Currency", "currency")],
               [table("refunds", "", [("Date", "date"), ("Receipt", "receipt_number"), ("Item", "item"),
                                      ("Reason", "reason"), ("Refund", "amount")]),
                kvsec("", [("Total Refunds", "total_refunds"), ("Number of Refunds", "refund_count")])],
               f, {"refunds": rows})


_BANK_TX = {
    "US": ("ACH debit", "POS purchase", "Zelle transfer", "Check deposit", "ATM withdrawal"),
    "GB": ("Direct debit", "Card payment", "Faster payment", "Standing order", "Cash withdrawal"),
    "IE": ("SEPA direct debit", "Card payment", "SEPA credit transfer", "Standing order", "ATM"),
    "CA": ("Pre-authorized debit", "Interac purchase", "Interac e-Transfer", "Bill payment", "ABM withdrawal"),
    "IN": ("UPI", "NEFT", "IMPS", "POS", "ATM WDL"),
    "AU": ("Direct debit", "EFTPOS", "Osko payment", "BPAY", "ATM withdrawal"),
}


def _period(r: random.Random) -> tuple[date, date]:
    m = r.randint(1, 10)
    start = date(2026, m, 1)
    return start, date(2026, m + 1, 1) - timedelta(days=1)


def b_bank_statement(r: random.Random, loc: Loc, size: str) -> Doc:
    n = r.randint(50, 58) if size == "multi" else r.randint(9, 13)
    start, end = _period(r)
    days = sorted(start + timedelta(days=r.randint(0, (end - start).days)) for _ in range(n))
    opening = amt(r, 2500, 9000, loc)
    bal, cr, dr, rows = opening, D(0), D(0), []
    for i, d in enumerate(days):
        credit = i == n // 2 or r.random() < 0.18
        a = amt(r, 1800, 4200, loc) if i == n // 2 else amt(r, 4, 380, loc)
        if not credit and bal - a < 100:
            credit = True
        bal += a if credit else -a
        cr, dr = (cr + a, dr) if credit else (cr, dr + a)
        desc = "Salary " + r.choice(_STEMS) if i == n // 2 else f"{r.choice(_BANK_TX[loc.code])} {r.choice(_STEMS)}"
        rows.append({"date": d.isoformat(), "description": desc, "reference": f"{r.randint(100000, 999999)}",
                     "debit": "" if credit else mny(a, loc), "credit": mny(a, loc) if credit else "",
                     "balance": mny(bal, loc)})
    f = {"bank_name": f"{r.choice(_STEMS)} {r.choice(('Bank', 'Savings Bank', 'Credit Union'))}",
         "account_holder": person(r, loc), "account_number": f"****{r.randint(1000, 9999)}",
         "statement_date": (end + timedelta(days=1)).isoformat(), "period_start": start.isoformat(),
         "period_end": end.isoformat(), "currency": loc.cur, "opening_balance": mny(opening, loc),
         "total_credits": mny(cr, loc), "total_debits": mny(dr, loc), "closing_balance": mny(bal, loc)}
    return Doc("bank_statement", loc, "ACCOUNT STATEMENT", ["{bank_name}"],
               [("Account Holder", "account_holder"), ("Account Number", "account_number"),
                ("Statement Date", "statement_date"), ("Period From", "period_start"),
                ("Period To", "period_end"), ("Currency", "currency")],
               [kvsec("Summary", [("Opening Balance", "opening_balance"), ("Total Credits", "total_credits"),
                                  ("Total Debits", "total_debits"), ("Closing Balance", "closing_balance")]),
                table("transactions", "Transactions",
                      [("Date", "date"), ("Description", "description"), ("Reference", "reference"),
                       ("Debit", "debit"), ("Credit", "credit"), ("Balance", "balance")])],
               f, {"transactions": rows})


def b_credit_card_statement(r: random.Random, loc: Loc, size: str) -> Doc:
    n = r.randint(46, 52) if size == "multi" else r.randint(8, 12)
    start, end = _period(r)
    prev = amt(r, 400, 2600, loc)
    pay = r2(prev * D(r.choice(("0.4", "0.75", "1"))))
    interest = r2((prev - pay) * D("0.019"))
    fee = amt(r, 2, 9, loc) if r.random() < 0.5 else D(0)
    rows = [{"date": (start + timedelta(days=r.randint(2, 6))).isoformat(), "description": "Payment received - thank you",
             "amount": mny(-pay, loc)}]
    purchases = D(0)
    for _ in range(n - 1 - (1 if fee else 0) - (1 if interest else 0)):
        a = amt(r, 4, 260, loc)
        purchases += a
        rows.append({"date": (start + timedelta(days=r.randint(0, (end - start).days - 2))).isoformat(),
                     "description": f"{r.choice(_STEMS)} {r.choice(('Market', 'Fuel', 'Books', 'Pharmacy', 'Cafe', 'Hardware', 'Air', 'Hotels'))}",
                     "amount": mny(a, loc)})
    if fee:
        rows.append({"date": end.isoformat(), "description": "Foreign transaction fee", "amount": mny(fee, loc)})
    if interest:
        rows.append({"date": end.isoformat(), "description": "Interest charge on purchases", "amount": mny(interest, loc)})
    rows.sort(key=lambda x: x["date"])
    for x in rows:
        x["posting_date"] = (date.fromisoformat(x["date"]) + timedelta(days=1)).isoformat()
        x["reference"] = f"TX{r.randint(10 ** 7, 10 ** 8 - 1)}"
    new = prev - pay + purchases + fee + interest
    limit = D(r.choice((5000, 8000, 12000))) * loc.fx
    f = {"issuer_name": f"{r.choice(_STEMS)} Card Services", "cardholder_name": person(r, loc),
         "card_number": f"XXXX XXXX XXXX {r.randint(1000, 9999)}",
         "statement_date": end.isoformat(), "payment_due_date": (end + timedelta(days=21)).isoformat(),
         "currency": loc.cur, "previous_balance": mny(prev, loc), "payments_credits": mny(pay, loc),
         "purchases_total": mny(purchases, loc), "fees_total": mny(fee, loc), "interest_total": mny(interest, loc),
         "new_balance": mny(new, loc), "minimum_payment": mny(max(r2(new * D("0.03")), 25 * loc.fx), loc),
         "credit_limit": mny(limit, loc), "available_credit": mny(limit - new, loc)}
    return Doc("credit_card_statement", loc, "CREDIT CARD STATEMENT", ["{issuer_name}"],
               [("Cardholder", "cardholder_name"), ("Card Number", "card_number"),
                ("Statement Date", "statement_date"), ("Payment Due", "payment_due_date"),
                ("Currency", "currency")],
               [kvsec("Account Summary", [
                   ("Previous Balance", "previous_balance"), ("Payments and Credits", "payments_credits"),
                   ("Purchases", "purchases_total"), ("Fees", "fees_total"), ("Interest", "interest_total"),
                   ("New Balance", "new_balance"), ("Minimum Payment", "minimum_payment"),
                   ("Credit Limit", "credit_limit"), ("Available Credit", "available_credit")]),
                table("transactions", "Transactions",
                      [("Trans Date", "date"), ("Post Date", "posting_date"), ("Description", "description"),
                       ("Reference", "reference"), ("Amount", "amount")])],
               f, {"transactions": rows})


def _fy(loc: Loc) -> date:
    return {"IN": date(2026, 3, 31), "AU": date(2026, 6, 30)}.get(loc.code, date(2025, 12, 31))


def _fin_rows(r: random.Random, loc: Loc, names: list[str], lo: int, hi: int,
              sign: int = 1) -> tuple[list[dict], Decimal, Decimal]:
    rows, cur, pri = [], D(0), D(0)
    for nm in names:
        a = D(r.randint(lo, hi)) * loc.fx // 1 * sign
        p = (a * D(r.randint(80, 115)) / 100) // 1
        cur, pri = cur + a, pri + p
        rows.append({"description": nm, "amount": mny(a, loc, 0), "prior_amount": mny(p, loc, 0)})
    return rows, cur, pri


def _fin_cols(loc: Loc, end: date) -> list[tuple[str, str]]:
    return [("", "description"), (f"{end.year}", "amount"), (f"{end.year - 1}", "prior_amount")]


def b_balance_sheet(r: random.Random, loc: Loc, size: str) -> Doc:
    big = size == "multi"
    end = _fy(loc)
    ca_n = ["Cash and cash equivalents", "Trade receivables", "Inventories", "Prepayments"] + (
        ["Other receivables", "Short-term deposits", "Contract assets", "Derivative assets",
         "Income tax receivable", "Assets held for sale"] if big else [])
    nca_n = ["Property, plant and equipment", "Intangible assets", "Right-of-use assets"] + (
        ["Goodwill", "Investment property", "Deferred tax assets", "Long-term deposits",
         "Investments in associates", "Capital work in progress"] if big else [])
    cl_n = ["Trade payables", "Accrued expenses", "Current tax payable", "Short-term borrowings"] + (
        ["Lease liabilities - current", "Provisions - current", "Contract liabilities",
         "Employee benefits payable", "Dividends payable"] if big else [])
    ncl_n = ["Long-term borrowings", "Lease liabilities"] + (
        ["Deferred tax liabilities", "Provisions - non-current", "Employee benefit obligations",
         "Deferred income"] if big else [])
    ca, ca_c, ca_p = _fin_rows(r, loc, ca_n, 40000, 900000)
    nca, nca_c, nca_p = _fin_rows(r, loc, nca_n, 60000, 1500000)
    cl, cl_c, cl_p = _fin_rows(r, loc, cl_n, 20000, 400000)
    ncl, ncl_c, ncl_p = _fin_rows(r, loc, ncl_n, 50000, 600000)
    ta, tl, ta_p, tl_p = ca_c + nca_c, cl_c + ncl_c, ca_p + nca_p, cl_p + ncl_p
    share = D(r.choice((100000, 250000, 500000))) * loc.fx // 1
    eq_n = ["Share capital"] + (["Share premium", "Revaluation reserve"] if big else [])
    eq, eq_c, eq_p = [], D(0), D(0)
    for nm in eq_n:
        a = share if nm == "Share capital" else D(r.randint(10000, 90000)) * loc.fx // 1
        eq.append({"description": nm, "amount": mny(a, loc, 0), "prior_amount": mny(a, loc, 0)})
        eq_c, eq_p = eq_c + a, eq_p + a
    re_c, re_p = ta - tl - eq_c, ta_p - tl_p - eq_p
    eq.append({"description": "Retained earnings", "amount": mny(re_c, loc, 0), "prior_amount": mny(re_p, loc, 0)})
    te, te_p = ta - tl, ta_p - tl_p
    m = lambda v: mny(v, loc, 0)  # noqa: E731
    f = {"company_name": company(r, loc, "client"), "currency": loc.cur, "statement_date": end.isoformat(),
         "total_current_assets": m(ca_c), "total_non_current_assets": m(nca_c), "total_assets": m(ta),
         "total_current_liabilities": m(cl_c), "total_non_current_liabilities": m(ncl_c),
         "total_liabilities": m(tl), "total_equity": m(te), "total_liabilities_and_equity": m(tl + te)}
    cols = _fin_cols(loc, end)
    return Doc("balance_sheet", loc, "STATEMENT OF FINANCIAL POSITION",
               ["{company_name}", "As at {statement_date}", f"Amounts in {loc.cur}"], [],
               [table("current_assets", "Current assets", cols, [("Total current assets", "{total_current_assets}", m(ca_p))]),
                table("non_current_assets", "Non-current assets", cols,
                      [("Total non-current assets", "{total_non_current_assets}", m(nca_p)),
                       ("Total assets", "{total_assets}", m(ta_p))]),
                table("current_liabilities", "Current liabilities", cols,
                      [("Total current liabilities", "{total_current_liabilities}", m(cl_p))]),
                table("non_current_liabilities", "Non-current liabilities", cols,
                      [("Total non-current liabilities", "{total_non_current_liabilities}", m(ncl_p)),
                       ("Total liabilities", "{total_liabilities}", m(tl_p))]),
                table("equity", "Equity", cols,
                      [("Total equity", "{total_equity}", m(te_p)),
                       ("Total liabilities and equity", "{total_liabilities_and_equity}", m(tl_p + te_p))])],
               f, {"current_assets": ca, "non_current_assets": nca, "current_liabilities": cl,
                   "non_current_liabilities": ncl, "equity": eq}, dp=0, paren=True)


_OPEX = ("Salaries and wages", "Rent and occupancy", "Marketing", "Depreciation", "IT and software",
         "Professional fees", "Travel", "Insurance", "Utilities", "Repairs and maintenance",
         "Training", "Telephone and internet", "Bank charges", "Subscriptions", "Recruitment",
         "Office supplies", "Freight outwards", "Vehicle running costs", "Entertainment",
         "Research and development", "Security", "Cleaning", "Licences and permits", "Postage",
         "Consultancy", "Audit fees", "Legal fees", "Staff welfare", "Sales commissions",
         "Warranty costs", "Amortisation", "Bad debts written off", "Donations", "Printing",
         "Equipment hire", "Software licences", "Contract labour", "Pension costs", "Payroll taxes",
         "Directors fees", "Sundry expenses", "Website hosting", "Trade shows", "Customer support")


def b_income_statement(r: random.Random, loc: Loc, size: str) -> Doc:
    big = size == "multi"
    end = _fy(loc)
    rev_n = ["Product sales", "Service revenue"] + (["Licence income", "Maintenance contracts"] if big else [])
    rev, rv, rv_p = _fin_rows(r, loc, rev_n, 900000, 4000000)
    cos, cos_p = (rv * D(r.randint(45, 58)) / 100) // 1, (rv_p * D(r.randint(45, 58)) / 100) // 1
    op_n = list(_OPEX[:42]) if big else r.sample(_OPEX[:20], 6)
    lo, hi = (int(rv / loc.fx / 260), int(rv / loc.fx / 140)) if big else (int(rv / loc.fx / 40), int(rv / loc.fx / 22))
    opex, ox, ox_p = _fin_rows(r, loc, op_n, lo, hi)
    gp, gp_p = rv - cos, rv_p - cos_p
    oi, oi_p = gp - ox, gp_p - ox_p
    other, intr = D(r.randint(2000, 40000)) * loc.fx // 1, D(r.randint(5000, 60000)) * loc.fx // 1
    ibt = oi + other - intr
    tax = (ibt * D("0.25")) // 1
    m = lambda v: mny(v, loc, 0)  # noqa: E731
    f = {"company_name": company(r, loc, "client"), "currency": loc.cur, "period_end": end.isoformat(),
         "revenue": m(rv), "cost_of_sales": m(cos), "gross_profit": m(gp), "total_operating_expenses": m(ox),
         "operating_income": m(oi), "other_income": m(other), "interest_expense": m(intr),
         "income_before_tax": m(ibt), "income_tax": m(tax), "net_income": m(ibt - tax)}
    p = lambda v: m(v)  # noqa: E731
    other_p, intr_p = (other * 9) // 10, (intr * 11) // 10
    ibt_p = oi_p + other_p - intr_p
    cols = _fin_cols(loc, end)
    return Doc("income_statement", loc, "STATEMENT OF PROFIT OR LOSS",
               ["{company_name}", "For the year ended {period_end}", f"Amounts in {loc.cur}"], [],
               [table("revenue_lines", "Revenue", cols, [("Total revenue", "{revenue}", p(rv_p))]),
                table(None, "", cols, [("Cost of sales", "{cost_of_sales}", p(cos_p)),
                                       ("Gross profit", "{gross_profit}", p(gp_p))]),
                table("operating_expenses", "Operating expenses", cols,
                      [("Total operating expenses", "{total_operating_expenses}", p(ox_p)),
                       ("Operating profit", "{operating_income}", p(oi_p))]),
                table(None, "", cols, [("Other income", "{other_income}", p(other_p)),
                                       ("Finance costs", "{interest_expense}", p(intr_p)),
                                       ("Profit before tax", "{income_before_tax}", p(ibt_p)),
                                       ("Income tax expense", "{income_tax}", p((ibt_p * D("0.25")) // 1)),
                                       ("Profit for the year", "{net_income}", p(ibt_p - (ibt_p * D("0.25")) // 1))])],
               f, {"revenue_lines": rev, "operating_expenses": opex}, dp=0, paren=True)


def b_cash_flow_statement(r: random.Random, loc: Loc, size: str) -> Doc:
    end = _fy(loc)

    def sec(spec: list[tuple[str, int, int]]) -> tuple[list[dict], Decimal, Decimal]:
        rows, c, p = [], D(0), D(0)
        for nm, lo, hi in spec:
            a = D(r.randint(min(lo, hi), max(lo, hi))) * loc.fx // 1
            b = (a * D(r.randint(80, 120)) / 100) // 1
            c, p = c + a, p + b
            rows.append({"description": nm, "amount": mny(a, loc, 0), "prior_amount": mny(b, loc, 0)})
        return rows, c, p

    op, opc, opp = sec([("Profit before tax", 300000, 900000), ("Depreciation and amortisation", 60000, 180000),
                        ("Increase in trade receivables", -90000, -10000), ("Decrease in inventories", 5000, 60000),
                        ("Increase in trade payables", 8000, 70000), ("Income taxes paid", -150000, -40000)])
    inv, ivc, ivp = sec([("Purchase of property, plant and equipment", -400000, -80000),
                         ("Proceeds from sale of equipment", 2000, 30000), ("Interest received", 1000, 9000)])
    fin, fnc, fnp = sec([("Proceeds from borrowings", 50000, 200000), ("Repayment of borrowings", -260000, -60000),
                         ("Dividends paid", -120000, -20000), ("Lease payments", -60000, -15000)])
    fx = D(r.randint(-8000, 8000)) * loc.fx // 1
    beg = D(r.randint(150000, 600000)) * loc.fx // 1
    chg = opc + ivc + fnc + fx
    m = lambda v: mny(v, loc, 0)  # noqa: E731
    beg_p = (beg * 9) // 10
    chg_p = opp + ivp + fnp
    f = {"company_name": company(r, loc, "client"), "currency": loc.cur, "period_end": end.isoformat(),
         "net_cash_operating": m(opc), "net_cash_investing": m(ivc), "net_cash_financing": m(fnc),
         "fx_effect": m(fx), "net_change_in_cash": m(chg), "cash_beginning": m(beg), "cash_end": m(beg + chg)}
    cols = _fin_cols(loc, end)
    return Doc("cash_flow_statement", loc, "STATEMENT OF CASH FLOWS",
               ["{company_name}", "For the year ended {period_end}", f"Amounts in {loc.cur}"], [],
               [table("operating_activities", "Cash flows from operating activities", cols,
                      [("Net cash from operating activities", "{net_cash_operating}", m(opp))]),
                table("investing_activities", "Cash flows from investing activities", cols,
                      [("Net cash used in investing activities", "{net_cash_investing}", m(ivp))]),
                table("financing_activities", "Cash flows from financing activities", cols,
                      [("Net cash from financing activities", "{net_cash_financing}", m(fnp))]),
                table(None, "", cols, [("Effect of exchange rate changes", "{fx_effect}", m(D(0))),
                                       ("Net change in cash", "{net_change_in_cash}", m(chg_p)),
                                       ("Cash at beginning of year", "{cash_beginning}", m(beg_p)),
                                       ("Cash at end of year", "{cash_end}", m(beg_p + chg_p))])],
               f, {"operating_activities": op, "investing_activities": inv, "financing_activities": fin},
               dp=0, paren=True)


def b_inventory_report(r: random.Random, loc: Loc, size: str) -> Doc:
    trade = r.choice(("industrial", "food", "medical", "office"))
    n = r.randint(46, 52) if size == "multi" else r.randint(8, 14)
    pool = [(d + v, u, lo, hi) for v in _VARIANTS for d, u, lo, hi in _CATALOG[trade]]
    rows, total = [], D(0)
    for i, (desc, unit, lo, hi) in enumerate(r.sample(pool, n)):
        o, rc, iss = D(r.randint(0, 400)), D(r.randint(0, 300)), D(r.randint(0, 250))
        adj = D(r.choice((0, 0, 0, -1, -2, 3)))
        iss = min(iss, o + rc)
        c = o + rc - iss + adj
        if c < 0:
            adj, c = D(0), o + rc - iss
        uc = amt(r, lo * 0.6, hi * 0.6 + 0.5, loc)
        v = r2(c * uc)
        total += v
        rows.append({"sku": f"{trade[:3].upper()}-{1000 + i * 7}", "description": desc, "unit": unit,
                     "opening_qty": qty(o), "received_qty": qty(rc), "issued_qty": qty(iss),
                     "adjustment_qty": qty(adj), "closing_qty": qty(c), "unit_cost": mny(uc, loc),
                     "inventory_value": mny(v, loc)})
    start, end = _period(r)
    f = {"company_name": company(r, loc, trade), "location": f"Warehouse {r.choice('ABCDE')} - {r.choice(loc.cities)}",
         "report_date": end.isoformat(), "period_start": start.isoformat(), "period_end": end.isoformat(),
         "report_number": f"INV-{end:%Y%m}-{r.randint(10, 99)}",
         "valuation_method": r.choice(("Weighted average", "FIFO")), "currency": loc.cur,
         "total_inventory_value": mny(total, loc)}
    return Doc("inventory_report", loc, "STOCK VALUATION REPORT", ["{company_name}"],
               [("Location", "location"), ("Report No", "report_number"), ("Report Date", "report_date"),
                ("Period From", "period_start"), ("Period To", "period_end"),
                ("Valuation", "valuation_method"), ("Currency", "currency")],
               [table("items", "", [("SKU", "sku"), ("Description", "description"), ("UOM", "unit"),
                                    ("Opening", "opening_qty"), ("Received", "received_qty"),
                                    ("Issued", "issued_qty"), ("Adj", "adjustment_qty"),
                                    ("Closing", "closing_qty"), ("Unit Cost", "unit_cost"),
                                    ("Value", "inventory_value")],
                      [("Total inventory value", "{total_inventory_value}")])],
               f, {"items": rows})


def b_delivery_note(r: random.Random, loc: Loc, size: str) -> Doc:
    trade = r.choice(list(_CATALOG))
    n = r.randint(45, 50) if size == "multi" else r.randint(4, 9)
    pool = [(d + v, u) for v in _VARIANTS for d, u, _, _ in _CATALOG[trade]]
    rej = r.random() < 0.5
    rows, tq = [], D(0)
    for i, (desc, unit) in enumerate(r.sample(pool, n)):
        o = D(r.randint(2, 120))
        d = o if r.random() < 0.8 else o - D(r.randint(1, int(o) - 1)) if o > 1 else o
        rj = D(r.choice((0, 0, 0, 1, 2))) if rej else D(0)
        rj = min(rj, d)
        tq += d
        row = {"item_code": f"{trade[:2].upper()}{r.randint(10000, 99999)}", "description": desc, "unit": unit,
               "ordered_qty": qty(o), "delivered_qty": qty(d), "backordered_qty": qty(o - d),
               "batch_number": f"B{r.randint(2600, 2699)}-{r.randint(10, 99)}"}
        if rej:
            row |= {"rejected_qty": qty(rj), "accepted_qty": qty(d - rj)}
        rows.append(row)
    d0 = day(r)
    carriers = {"US": "UPS Ground", "GB": "DPD Local", "IE": "An Post Parcels", "CA": "Purolator",
                "IN": "Blue Dart", "AU": "StarTrack"}
    f = {"supplier_name": company(r, loc, trade), "_addr": address(r, loc),
         "delivery_note_number": f"DN{r.randint(100000, 999999)}", "delivery_date": d0.isoformat(),
         "po_number": f"PO-{r.randint(40000, 79999)}", "customer_name": company(r, loc, "client"),
         "delivery_address": address(r, loc), "carrier": carriers[loc.code],
         "tracking_number": f"{r.choice('JZX')}{r.randint(10 ** 10, 10 ** 11 - 1)}",
         "total_packages": str(r.randint(1, 4) + n // 6), "total_quantity": qty(tq),
         "received_by": person(r, loc)}
    cols = [("Item", "item_code"), ("Description", "description"), ("UOM", "unit"), ("Ordered", "ordered_qty"),
            ("Delivered", "delivered_qty"), ("Backorder", "backordered_qty")]
    cols += [("Rejected", "rejected_qty"), ("Accepted", "accepted_qty")] if rej else []
    cols += [("Batch", "batch_number")]
    return Doc("delivery_note", loc, "DELIVERY NOTE", ["{supplier_name}", "{_addr}"],
               [("Delivery Note", "delivery_note_number"), ("Delivery Date", "delivery_date"),
                ("Your PO", "po_number"), ("Customer", "customer_name"), ("Deliver To", "delivery_address"),
                ("Carrier", "carrier"), ("Tracking", "tracking_number")],
               [table("items", "", cols, [("Total quantity", "{total_quantity}")]),
                kvsec("", [("Packages", "total_packages"), ("Received by", "received_by")])],
               f, {"items": rows})


_EXP = (("Airfare", "Return flight to head office"), ("Hotel", "Hotel - 2 nights"),
        ("Meals", "Client dinner"), ("Taxi", "Airport transfer"), ("Mileage", "Site visit mileage"),
        ("Rail", "Rail fare"), ("Parking", "Airport parking"), ("Conference", "Registration fee"),
        ("Meals", "Team lunch"), ("Supplies", "Presentation materials"), ("Phone", "Roaming data pack"))


def b_expense_report(r: random.Random, loc: Loc, size: str) -> Doc:
    n = r.randint(40, 46) if size == "multi" else r.randint(5, 9)
    start, end = _period(r)
    rows = []
    sub = taxt = nonr = D(0)
    for _ in range(n):
        cat, desc = r.choice(_EXP)
        a = amt(r, 8, 420 if cat in ("Airfare", "Hotel", "Conference") else 90, loc)
        t = D(0) if cat in ("Mileage", "Airfare") else r2(a * loc.rate / 100)
        paid = r.choice(("Personal card", "Personal card", "Cash", "Company card"))
        reimb = "No" if paid == "Company card" else "Yes"
        sub, taxt = sub + a, taxt + t
        nonr += (a + t) if reimb == "No" else 0
        rows.append({"date": (start + timedelta(days=r.randint(0, (end - start).days))).isoformat(),
                     "category": cat, "description": desc, "amount": mny(a, loc), "tax": mny(t, loc),
                     "total": mny(a + t, loc), "reimbursable": reimb, "paid_by": paid})
    rows.sort(key=lambda x: x["date"])
    total = sub + taxt
    adv = r2((total - nonr) * D(r.choice(("0", "0.25", "0.4"))))
    f = {"employee_name": person(r, loc), "company_name": company(r, loc, "client"),
         "employee_id": f"E{r.randint(10000, 99999)}", "report_number": f"EXP-{r.randint(1000, 9999)}",
         "report_date": (end + timedelta(days=3)).isoformat(), "period_start": start.isoformat(),
         "period_end": end.isoformat(), "department": r.choice(("Sales", "Engineering", "Operations", "Finance")),
         "approver": person(r, loc), "purpose": r.choice(("Customer visits", "Trade show", "Project delivery",
                                                         "Quarterly review travel")),
         "currency": loc.cur, "subtotal": mny(sub, loc), "tax_total": mny(taxt, loc),
         "total_expenses": mny(total, loc), "non_reimbursable_total": mny(nonr, loc),
         "advance_amount": mny(adv, loc), "amount_due": mny(total - nonr - adv, loc)}
    return Doc("expense_report", loc, "EXPENSE CLAIM", ["{company_name}"],
               [("Employee", "employee_name"), ("Employee ID", "employee_id"), ("Department", "department"),
                ("Claim No", "report_number"), ("Claim Date", "report_date"), ("Period From", "period_start"),
                ("Period To", "period_end"), ("Purpose", "purpose"), ("Approver", "approver"),
                ("Currency", "currency")],
               [table("expenses", "", [("Date", "date"), ("Category", "category"), ("Description", "description"),
                                       ("Net", "amount"), (loc.tax, "tax"), ("Total", "total"),
                                       ("Reimb.", "reimbursable"), ("Paid By", "paid_by")]),
                kvsec("Summary", [("Subtotal", "subtotal"), (f"Total {loc.tax}", "tax_total"),
                                  ("Total Expenses", "total_expenses"),
                                  ("Less non-reimbursable", "non_reimbursable_total"),
                                  ("Less advance", "advance_amount"), ("Amount Due", "amount_due")])],
               f, {"expenses": rows})


# payroll: (taxes, deductions, employer contributions) rates per locale
_PAY = {
    "US": ([("Federal Income Tax", "0.12"), ("Social Security", "0.062"), ("Medicare", "0.0145"),
            ("State Income Tax", "0.045")], [("401(k)", "0.05"), ("Medical Plan", "0.02")],
           [("401(k) Match", "0.04"), ("Social Security (Employer)", "0.062")], "Direct Deposit", 24),
    "GB": ([("PAYE Tax", "0.17"), ("National Insurance", "0.08")], [("Pension", "0.05"), ("Cycle Scheme", "0.01")],
           [("Employer NI", "0.138"), ("Employer Pension", "0.03")], "BACS", 12),
    "IE": ([("PAYE", "0.2"), ("USC", "0.03"), ("PRSI", "0.041")], [("Pension", "0.05")],
           [("Employer PRSI", "0.1105")], "SEPA", 12),
    "CA": ([("Federal Tax", "0.11"), ("Provincial Tax", "0.05"), ("CPP", "0.0595"), ("EI", "0.0166")],
           [("RRSP", "0.03"), ("Union Dues", "0.01")], [("CPP (Employer)", "0.0595"), ("EI (Employer)", "0.0232")],
           "Direct Deposit", 26),
    "IN": ([("Income Tax (TDS)", "0.1"), ("Professional Tax", "0.002")], [("Provident Fund", "0.06")],
           [("Employer PF", "0.06"), ("Gratuity", "0.0241")], "NEFT", 12),
    "AU": ([("PAYG Withholding", "0.21")], [("Salary Sacrifice Super", "0.03")],
           [("Superannuation Guarantee", "0.115")], "EFT", 26),
}
_PII = {"US": "SSN", "GB": "NI Number", "IE": "PPSN", "CA": "SIN", "IN": "PAN", "AU": "TFN"}


def _pii_full(r: random.Random, loc: Loc) -> str:
    n = lambda k: "".join(str(r.randint(0, 9)) for _ in range(k))  # noqa: E731
    return {"US": f"{n(3)}-{n(2)}-{n(4)}", "GB": f"QQ {n(2)} {n(2)} {n(2)} C", "IE": f"{n(7)}T",
            "CA": f"9{n(2)} {n(3)} {n(3)}", "IN": f"ABCP{r.choice('DEFGH')}{n(4)}K",
            "AU": f"{n(3)} {n(3)} {n(3)}"}[loc.code]


def b_payslip(r: random.Random, loc: Loc, size: str) -> Doc:
    taxes_r, deds_r, er_r, method, per_year = _PAY[loc.code]
    hourly = loc.code in ("US", "CA", "AU")
    start, _ = _period(r)
    if per_year == 26:
        start = start + timedelta(days=r.randint(0, 10))
        end = start + timedelta(days=13)
    elif per_year == 24:
        end = start + timedelta(days=14)
    else:
        end = date(start.year, start.month + 1, 1) - timedelta(days=1)
    periods = max(1, (end.timetuple().tm_yday * per_year) // 365)
    earn = []
    if hourly:
        rate = amt(r, 22, 58, loc)
        h = D({24: 86, 26: 80}[per_year])
        earn.append(("Regular", h, rate))
        earn.append(("Overtime", D(r.randint(2, 12)), r2(rate * D("1.5"))))
        earn.append(("Bonus", None, amt(r, 100, 600, loc)))
    elif loc.code == "IN":
        basic = amt(r, 600, 1400, loc)
        earn += [("Basic", None, basic), ("HRA", None, r2(basic * D("0.4"))),
                 ("Special Allowance", None, r2(basic * D("0.3"))), ("Conveyance", None, D("1600.00"))]
    else:
        earn += [("Basic Salary", None, amt(r, 2800, 5200, loc)),
                 ("Overtime", D(r.randint(3, 10)), amt(r, 25, 40, loc))]
    erows, gross, ygross = [], D(0), D(0)
    for desc, h, p in earn:
        cur = r2(h * p) if h is not None else p
        ytd = cur * periods + amt(r, 0, 300, loc) * (1 if desc != "Basic Salary" else 0)
        gross, ygross = gross + cur, ygross + ytd
        row = {"description": desc, "amount": mny(cur, loc), "ytd_amount": mny(ytd, loc)}
        if h is not None:
            row |= {"hours": qty(h), "rate": mny(p, loc)}
        erows.append(row)

    def lines(spec):
        rows, c, y = [], D(0), D(0)
        for desc, rt in spec:
            a = r2(gross * D(rt))
            ya = a * periods
            c, y = c + a, y + ya
            rows.append({"description": desc, "amount": mny(a, loc), "ytd_amount": mny(ya, loc)})
        return rows, c, y

    trows, tt, yt = lines(taxes_r)
    drows, dd, yd = lines(deds_r)
    crows, cc, yc = lines(er_r)
    acct = f"****{r.randint(1000, 9999)}"
    split = loc.code in ("GB", "IE", "AU")  # "Total deductions" there includes tax
    f = {"employer_name": company(r, loc, "client"), "employee_name": person(r, loc),
         "employee_id": f"{r.randint(1000, 99999)}", "department": r.choice(("Finance", "Warehouse", "Engineering", "Sales")),
         "job_title": r.choice(("Analyst", "Technician", "Coordinator", "Engineer", "Associate")),
         "pay_frequency": {24: "Semi-monthly", 26: "Fortnightly" if loc.code == "AU" else "Bi-weekly", 12: "Monthly"}[per_year],
         "pay_period_start": start.isoformat(), "pay_period_end": end.isoformat(),
         "pay_date": (end + timedelta(days=r.randint(2, 5))).isoformat(), "currency": loc.cur,
         "gross_pay": mny(gross, loc), "net_pay": mny(gross - tt - dd, loc),
         "total_employer_contributions": mny(cc, loc), "ytd_gross": mny(ygross, loc),
         "ytd_net": mny(ygross - yt - yd, loc), "ytd_employer_contributions": mny(yc, loc),
         "ytd_taxes": mny(yt, loc), "ytd_deductions": mny(yd, loc),
         "payment_method": method, "bank_name": f"{r.choice(_STEMS)} Bank", "payment_account": acct,
         "_pii": (f"Deposit to routing {r.randint(10 ** 8, 10 ** 9 - 1)} account {r.randint(10 ** 9, 10 ** 10 - 1)}"
                 if loc.code == "US" else f"{_PII[loc.code]}: {_pii_full(r, loc)}")}
    if loc.code == "GB":
        f["tax_code"] = "1257L"
    if loc.code == "US":
        f["employee_tax_id"] = f"XXX-XX-{r.randint(1000, 9999)}"
    if loc.code == "IE":
        f["_iban"] = f"IBAN: IE{r.randint(10, 99)} BOFI {r.randint(9000, 9099)} {r.randint(1000, 9999)} {r.randint(1000, 9999)} {r.randint(10, 99)}"
    if split:
        f["total_withholdings"] = mny(tt + dd, loc)
        summ = [("Gross Pay", "gross_pay"), ("Total Deductions", "total_withholdings"), ("Net Pay", "net_pay")]
    else:
        f |= {"total_taxes": mny(tt, loc), "total_deductions": mny(dd, loc)}
        summ = [("Gross Pay", "gross_pay"), ("Total Taxes", "total_taxes"),
                ("Total Deductions", "total_deductions"), ("Net Pay", "net_pay")]
    summ += [("Employer Contributions", "total_employer_contributions"), ("YTD Gross", "ytd_gross"),
             ("YTD Taxes", "ytd_taxes"), ("YTD Deductions", "ytd_deductions"), ("YTD Net", "ytd_net"),
             ("YTD Employer Contributions", "ytd_employer_contributions")]
    head = [("Employee", "employee_name"), ("Employee No", "employee_id"), ("Department", "department"),
            ("Job Title", "job_title"), ("Pay Period Start", "pay_period_start"),
            ("Pay Period End", "pay_period_end"), ("Pay Date", "pay_date"), ("Pay Frequency", "pay_frequency"),
            ("Currency", "currency")]
    head += [("Tax Code", "tax_code")] if loc.code == "GB" else []
    head += [("SSN", "employee_tax_id")] if loc.code == "US" else []
    pay = [("Payment Method", "payment_method"), ("Bank", "bank_name"), ("Account", "payment_account")]
    two = [("Description", "description"), ("Current", "amount"), ("YTD", "ytd_amount")]
    party = ["{employer_name}", "{_pii}"] + (["{_iban}"] if loc.code == "IE" else [])
    return Doc("payslip", loc, "PAYSLIP" if loc.code != "US" else "EARNINGS STATEMENT", party, head,
               [table("earnings", "Earnings", [("Description", "description"), ("Hours", "hours"), ("Rate", "rate"),
                                               ("Current", "amount"), ("YTD", "ytd_amount")]),
                table("taxes", "Taxes", two), table("deductions", "Deductions", two),
                table("employer_contributions", "Employer Contributions", two),
                kvsec("Summary", summ), kvsec("Payment", pay)],
               f, {"earnings": erows, "taxes": trows, "deductions": drows, "employer_contributions": crows})


def b_payroll_summary(r: random.Random, loc: Loc, size: str) -> Doc:
    taxes_r, deds_r, er_r, _, per_year = _PAY[loc.code]
    tr = sum(D(x) for _, x in taxes_r)
    dr = sum(D(x) for _, x in deds_r)
    er = sum(D(x) for _, x in er_r)
    n = r.randint(46, 52) if size == "multi" else r.randint(6, 10)
    rows = []
    for i in range(n):
        g = amt(r, 1400, 7800, loc) * (D(2) if per_year == 12 else D(1))
        t = r2(g * tr * D(r.randint(90, 110)) / 100)
        dd = r2(g * dr)
        row = {"employee_id": f"{r.choice('EPW')}{1000 + i * 3}", "employee_name": person(r, loc),
               "department": r.choice(("Engineering", "Operations", "Finance", "Sales", "Support")),
               "gross_pay": mny(g, loc), "taxes": mny(t, loc), "deductions": mny(dd, loc),
               "net_pay": mny(g - t - dd, loc), "employer_contributions": mny(r2(g * er), loc)}
        if loc.code == "US":
            row["employee_tax_id"] = f"XXX-XX-{r.randint(1000, 9999)}"
        elif loc.code in ("GB", "IN"):
            row["_pii"] = _pii_full(r, loc)
        rows.append(row)
    s = lambda k: sum(num(x[k]) for x in rows)  # noqa: E731
    start, end = _period(r)
    f = {"employer_name": company(r, loc, "client"), "payroll_number": f"PR-{end:%Y}-{r.randint(10, 52)}",
         "pay_period_start": start.isoformat(), "pay_period_end": end.isoformat(),
         "pay_date": (end - timedelta(days=2)).isoformat(), "currency": loc.cur, "employee_count": str(n),
         "total_gross": mny(s("gross_pay"), loc), "total_taxes": mny(s("taxes"), loc),
         "total_deductions": mny(s("deductions"), loc), "total_net": mny(s("net_pay"), loc),
         "total_employer_contributions": mny(s("employer_contributions"), loc),
         "total_employer_cost": mny(s("gross_pay") + s("employer_contributions"), loc)}
    cols = [("Emp ID", "employee_id"), ("Name", "employee_name")]
    cols += ([("SSN", "employee_tax_id")] if loc.code == "US" else
             [(_PII[loc.code], "_pii")] if loc.code in ("GB", "IN") else [])
    cols += [("Dept", "department"), ("Gross", "gross_pay"), ("Tax", "taxes"), ("Deductions", "deductions"),
             ("Net", "net_pay"), ("Employer", "employer_contributions")]
    return Doc("payroll_summary", loc, "PAYROLL REGISTER", ["{employer_name}"],
               [("Pay Run", "payroll_number"), ("Period From", "pay_period_start"), ("Period To", "pay_period_end"),
                ("Pay Date", "pay_date"), ("Currency", "currency")],
               [table("employees", "", cols),
                kvsec("Totals", [("Employees paid", "employee_count"), ("Total gross pay", "total_gross"),
                                 ("Total taxes", "total_taxes"), ("Total deductions", "total_deductions"),
                                 ("Total net pay", "total_net"),
                                 ("Total employer contributions", "total_employer_contributions"),
                                 ("Total employer cost", "total_employer_cost")])],
               f, {"employees": rows})


BUILDERS = {k[2:]: v for k, v in globals().items() if k.startswith("b_")}

# ------------------------------------------------------------------ renderers


def kv_lines(doc: Doc, pairs: list[tuple[str, str]]) -> list[str]:
    if doc.loc.colon:
        return [f"{a}: {b}" for a, b in kv_pairs(doc, pairs)]
    return [f"{a.ljust(max(26, len(a) + 2))}{b}" for a, b in kv_pairs(doc, pairs)]


def pdf_runs(doc: Doc) -> list[list[tuple[float, float, str, float]]]:
    pages: list[list] = [[]]
    y = 30.0

    def put(x: float, text: str, size: float) -> None:
        if text:
            pages[-1].append((x, y, text, size))

    def nl(h: float, cont=None) -> None:
        nonlocal y
        y += h
        if y > 752:
            pages.append([])
            y = 44
            if cont:
                cont()

    nl(14)
    put(36, doc.title, 15)
    for p in doc.party:
        nl(13)
        put(36, tpl(doc, p), 9)
    y += 4

    def kv(pairs: list[tuple[str, str]]) -> None:
        for a, b in kv_pairs(doc, pairs):
            nl(12)
            if doc.loc.colon:
                put(36, f"{a}: {b}", 9)
            else:
                put(36, a, 9)
                put(200, b, 9)

    kv(doc.head)
    for sec in doc.sections:
        if sec[0] == "kv":
            nl(18)
            put(36, sec[1], 10)
            kv(sec[2])
            continue
        head, body, full, short = grid(doc, sec)
        n = len(head)
        size = 9.0
        while True:
            w = [max(len(c[i]) for c in [head, *body, *full, *(pad(x, n) for x in short)]) * size * 0.52 + 10
                 for i in range(n)]
            if sum(w) <= 545 or size <= 6:
                break
            size -= 0.5
        xs = [36 + sum(w[:i]) for i in range(n)]
        step = size + 5
        title = sec[2]

        def header() -> None:
            for x, h in zip(xs, head):
                put(x, h, size)

        def cont() -> None:
            nonlocal y
            put(36, f"{doc.title} - {title or 'detail'} (continued)", 8)
            y += 14
            header()
            y += step

        nl(18)
        if title:
            put(36, title, 10)
            nl(14)
        if sec[1]:
            header()
        for row in body:
            nl(step, cont)
            for x, c in zip(xs, row):
                put(x, c, size)
        for row in full + [pad(s, n) for s in short]:
            nl(step + 2)
            for x, c in zip(xs, row):
                put(x, c, size)
    return pages


def write_pdf(doc: Doc, path: Path) -> int:
    pages = pdf_runs(doc)
    _pdf_pages(path, pages)
    return len(pages)


def _raster(pdf: Path, dpi: int) -> list:
    import pypdfium2 as pdfium
    d = pdfium.PdfDocument(str(pdf))
    try:
        return [d[i].render(scale=dpi / 72).to_pil().convert("RGB") for i in range(len(d))]
    finally:
        d.close()


def write_images(doc: Doc, path: Path, fmt: str, mode: str, seed: int) -> int:
    from make_format_fixtures import scanned_look
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "src.pdf"
        n = write_pdf(doc, src)
        if fmt in ("png", "jpeg"):
            assert n == 1, f"{path.name}: single-image format needs a one-page document (got {n})"
            img = _raster(src, 200)[0]
            if fmt == "png":
                img.save(path, "PNG", dpi=(200, 200))
            else:  # phone-photo look
                scanned_look(img, seed).save(path, "JPEG", quality=85, dpi=(200, 200))
        elif fmt == "tiff":  # scanner / fax: grayscale, uncompressed (widest Textract compat)
            imgs = [i.convert("L") for i in _raster(src, 150)]
            imgs[0].save(path, "TIFF", dpi=(150, 150), save_all=True, append_images=imgs[1:])
        else:  # scanned PDF: rasterised pages, no text layer
            imgs = [scanned_look(i, seed + k) for k, i in enumerate(_raster(src, 200))]
            imgs[0].save(path, "PDF", resolution=200, save_all=True, append_images=imgs[1:])
            from pypdf import PdfReader
            assert not "".join(p.extract_text() or "" for p in PdfReader(path).pages).strip()
    return n


def write_docx(doc: Doc, path: Path) -> None:
    from docx import Document
    d = Document()
    _anonymise(d.core_properties)
    d.core_properties.created = d.core_properties.modified = datetime(2026, 12, 9)
    d.add_heading(doc.title, level=1)
    for p in doc.party:
        d.add_paragraph(tpl(doc, p))

    def kv(pairs):
        if doc.loc.colon:
            for ln in kv_lines(doc, pairs):
                d.add_paragraph(ln)
        else:
            tb = d.add_table(rows=0, cols=2)
            for a, b in kv_pairs(doc, pairs):
                c = tb.add_row().cells
                c[0].text, c[1].text = a, b

    kv(doc.head)
    for sec in doc.sections:
        if sec[0] == "kv":
            if sec[1]:
                d.add_heading(sec[1], level=3)
            kv(sec[2])
            continue
        head, body, full, short = grid(doc, sec)
        if sec[2]:
            d.add_heading(sec[2], level=3)
        rows = ([head] if sec[1] else []) + body + full
        if rows:
            tb = d.add_table(rows=0, cols=len(head))
            tb.style = "Table Grid"
            for row in rows:
                for c, v in zip(tb.add_row().cells, row):
                    c.text = v
        if short:
            tb = d.add_table(rows=0, cols=2)
            for a, b in short:
                c = tb.add_row().cells
                c[0].text, c[1].text = a, b
    d.save(str(path))


def _typed(doc: Doc, kind: str, v: str):
    if v == "":
        return None
    if kind == "date":
        return date.fromisoformat(v)
    if kind in ("money", "number", "quantity", "count"):
        x = num(v)
        return int(x) if kind == "count" or (kind != "money" and x == x.to_integral()) else float(x)
    return v


_MONEY_RE = re.compile(r"^\(?-?[\d,]+(\.\d+)?\)?$")


def write_xlsx(doc: Doc, path: Path) -> None:
    from openpyxl import Workbook
    wb = Workbook()
    _anonymise(wb.properties)
    ws = wb.active
    ws.title = re.sub(r"[^A-Za-z ]", "", doc.title)[:31]
    mfmt = "#,##0" if doc.dp == 0 else "#,##0.00"

    def put(row: list, kinds: list[str | None]) -> None:
        ws.append([_typed(doc, k, v) if k else v for v, k in zip(row, kinds)])
        for c, k in zip(ws[ws.max_row], kinds):
            if k == "money":
                c.number_format = mfmt
            elif k == "date":
                c.number_format = "dd mmm yyyy"

    def kv(pairs):
        for label, key in pairs:
            put([label, doc.f[key]], [None, _ftype(doc, key)])

    ws.append([doc.title])
    for p in doc.party:
        ws.append([tpl(doc, p)])
    kv(doc.head)
    for sec in doc.sections:
        ws.append([])
        if sec[0] == "kv":
            if sec[1]:
                ws.append([sec[1]])
            kv(sec[2])
            continue
        _, tname, title, cols, foot = sec
        if title:
            ws.append([title])
        if tname:
            ws.append([h for h, _ in cols])
            for row in doc.t[tname]:
                put([row.get(k, "") for _, k in cols], [_ftype(doc, k, tname) for _, k in cols])
        for fr in foot:
            cells = pad(list(fr), len(cols))
            vals, kinds = [], []
            for c in cells:
                m = re.fullmatch(r"\{(\w+)\}", c)
                if m:
                    vals.append(doc.f[m[1]])
                    kinds.append(_ftype(doc, m[1]))
                else:
                    vals.append(c)
                    kinds.append("money" if c and _MONEY_RE.match(c) else None)
            put(vals, kinds)
    ws.column_dimensions["A"].width = 28
    wb.save(path)


def write_pptx(doc: Doc, path: Path) -> int:
    from pptx import Presentation
    from pptx.util import Inches, Pt
    p = Presentation()
    blank = p.slide_layouts[6]

    def box(slide, y, lines, size=14):
        tf = slide.shapes.add_textbox(Inches(0.5), Inches(y), Inches(9), Inches(0.4 * len(lines))).text_frame
        tf.text = lines[0]
        for ln in lines[1:]:
            tf.add_paragraph().text = ln
        for para in tf.paragraphs:
            for run in para.runs:
                run.font.size = Pt(size)

    s = p.slides.add_slide(blank)
    box(s, 0.3, [doc.title] + [tpl(doc, x) for x in doc.party], 20)
    if doc.head:
        box(s, 2.2, [f"{a}: {b}" for a, b in kv_pairs(doc, doc.head)], 13)
    for sec in doc.sections:
        if sec[0] == "kv":
            box(p.slides.add_slide(blank), 0.4, ([sec[1]] if sec[1] else []) +
                [f"{a}: {b}" for a, b in kv_pairs(doc, sec[2])], 14)
            continue
        head, body, full, short = grid(doc, sec)
        rows = body + full + [pad(x, len(head)) for x in short]
        for k in range(0, max(len(rows), 1), 14):
            chunk = rows[k:k + 14]
            slide = p.slides.add_slide(blank)
            box(slide, 0.2, [(sec[2] or doc.title) + (" (continued)" if k else "")], 18)
            grid_rows = ([head] if sec[1] else []) + chunk
            tb = slide.shapes.add_table(len(grid_rows), len(head), Inches(0.4), Inches(0.9), Inches(9.2),
                                        Inches(0.3 * len(grid_rows))).table
            for i, row in enumerate(grid_rows):
                for j, v in enumerate(row):
                    tb.cell(i, j).text = v
                    for para in tb.cell(i, j).text_frame.paragraphs:
                        for run in para.runs:
                            run.font.size = Pt(10)
    _anonymise(p.core_properties)
    p.save(str(path))
    return len(p.slides)


def csv_rows(doc: Doc) -> list[list[str]]:
    out = [[doc.title], *[[tpl(doc, p)] for p in doc.party], *[list(x) for x in kv_pairs(doc, doc.head)]]
    for sec in doc.sections:
        out.append([])
        if sec[0] == "kv":
            out += ([[sec[1]]] if sec[1] else []) + [list(x) for x in kv_pairs(doc, sec[2])]
            continue
        head, body, full, short = grid(doc, sec)
        out += ([[sec[2]]] if sec[2] else []) + ([head] if sec[1] else []) + body + full
        out += [[]] + short if short else []
    return out


def write_csv(doc: Doc, path: Path) -> None:
    buf = io.StringIO()
    csv.writer(buf, lineterminator="\n").writerows(csv_rows(doc))
    path.write_text(buf.getvalue(), encoding="utf-8", newline="")


def txt_lines(doc: Doc) -> list[str]:
    out = [doc.title, *[tpl(doc, p) for p in doc.party], "", *kv_lines(doc, doc.head)]
    for sec in doc.sections:
        out.append("")
        if sec[0] == "kv":
            out += ([sec[1]] if sec[1] else []) + kv_lines(doc, sec[2])
            continue
        head, body, full, short = grid(doc, sec)
        if sec[2]:
            out.append(sec[2])
        rows = ([head] if sec[1] else []) + body + full
        if doc.txt_fixed:
            w = [max(len(r[i]) for r in rows) for i in range(len(head))] if rows else []
            out += ["  ".join(c.ljust(w[i]) for i, c in enumerate(r)).rstrip() for r in rows]
        elif rows:
            fmt = lambda r: "| " + " | ".join(r) + " |"  # noqa: E731
            out += [fmt(rows[0])] + (["|" + "---|" * len(head)] if sec[1] else []) + [fmt(r) for r in rows[1:]]
        out += [f"{a}: {b}" if doc.loc.colon else f"{a.ljust(max(26, len(a) + 2))}{b}" for a, b in short]
    return out


def write_txt(doc: Doc, path: Path) -> None:
    path.write_text("\n".join(txt_lines(doc)) + "\n", encoding="utf-8", newline="\n")


def write_html(doc: Doc, path: Path) -> None:
    e = escape

    def kv(pairs):
        return "<table class='kv'>" + "".join(f"<tr><th>{e(a)}</th><td>{e(b)}</td></tr>"
                                              for a, b in kv_pairs(doc, pairs)) + "</table>"

    parts = [f"<h1>{e(doc.title)}</h1>", "<p>" + "<br>".join(e(tpl(doc, p)) for p in doc.party) + "</p>",
             kv(doc.head)]
    for sec in doc.sections:
        if sec[0] == "kv":
            parts += ([f"<h3>{e(sec[1])}</h3>"] if sec[1] else []) + [kv(sec[2])]
            continue
        head, body, full, short = grid(doc, sec)
        tr = lambda r, t="td": "<tr>" + "".join(f"<{t}>{e(c)}</{t}>" for c in r) + "</tr>"  # noqa: E731
        parts += [f"<h3>{e(sec[2])}</h3>"] if sec[2] else []
        parts.append("<table>" + (f"<thead>{tr(head, 'th')}</thead>" if sec[1] else "")
                     + "<tbody>" + "".join(tr(r) for r in body) + "</tbody><tfoot>"
                     + "".join(tr(r) for r in full + [pad(s, len(head)) for s in short]) + "</tfoot></table>")
    path.write_text(
        "<!DOCTYPE html>\n<html lang='en'><head><meta charset='utf-8'>"
        f"<title>{e(doc.title)}</title><style>body{{font-family:sans-serif}}td,th{{padding:3px 10px;text-align:left}}"
        "</style></head><body>\n" + "\n".join(parts) + "\n</body></html>\n", encoding="utf-8", newline="\n")


def _issuer(doc: Doc) -> str:
    return tpl(doc, doc.party[0])


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:30]


def _subject(doc: Doc) -> str:
    ident = kv_pairs(doc, doc.head[:1])[0][1] if doc.head else ""
    return f"{doc.title.title()} {ident}".strip()


def _when(doc: Doc) -> datetime:
    iso = next((v for k, v in doc.f.items() if _ftype(doc, k) == "date"), "2026-11-02")
    return datetime.fromisoformat(iso).replace(hour=9, tzinfo=UTC)


def _cover(doc: Doc, att: str) -> str:
    return (f"Hello,\n\nPlease find attached {att} ({_subject(doc)}).\n\n"
            f"Kind regards,\n{_issuer(doc)}\n")


def write_eml(doc: Doc, path: Path, mode: str, attach: bytes | None) -> None:
    m = EmailMessage(policy=SMTP)
    m["From"] = f"{_issuer(doc)} <noreply@{_slug(_issuer(doc))}.example>"
    m["To"] = "accounts@recipient.example"
    m["Subject"] = _subject(doc)
    m["Date"] = _when(doc).strftime("%a, %d %b %Y %H:%M:%S +0000")
    m["Message-ID"] = f"<{_slug(_subject(doc))}@fixtures.example>"
    if mode == "body":
        m.set_content("\n".join(txt_lines(doc)) + "\n")
    else:
        name = f"{_slug(_subject(doc))}.pdf"
        m.set_content(_cover(doc, name))
        m.add_attachment(attach, maintype="application", subtype="pdf", filename=name)
    m.set_boundary(f"=={_slug(_subject(doc))}==")
    path.write_bytes(m.as_bytes())


def write_msg(doc: Doc, path: Path, attach: tuple[str, bytes, str] | None) -> None:
    from make_office_fixtures import _props, _substg, _u, write_cfb
    sender = f"noreply@{_slug(_issuer(doc))}.example"
    to = "accounts@recipient.example"
    ft = (int(_when(doc).timestamp()) + 11644473600) * 10_000_000
    body = "\n".join(txt_lines(doc)) if attach is None else _cover(doc, attach[0])
    msg_var = {0x001A001F: _u("IPM.Note"), 0x0037001F: _u(_subject(doc)),
               0x1000001F: _u(body.replace("\n", "\r\n")), 0x0C1A001F: _u(_issuer(doc)),
               0x0C1F001F: _u(sender), 0x0E04001F: _u("Accounts")}
    recip = {0x3001001F: _u("Accounts"), 0x3002001F: _u("SMTP"), 0x3003001F: _u(to), 0x39FE001F: _u(to)}
    tree = {"__nameid_version1.0": {"__substg1.0_00020102": b"", "__substg1.0_00030102": b"",
                                    "__substg1.0_00040102": b""},
            "__recip_version1.0_#00000000": {
                "__properties_version1.0": _props(b"\0" * 8, [(0x0C150003, 1)], recip), **_substg(recip)}}
    if attach:
        name, data, mime = attach
        av = {0x37010102: data, 0x3707001F: _u(name), 0x3704001F: _u("ATTACH~1" + Path(name).suffix[:4].upper()),
              0x3703001F: _u(Path(name).suffix), 0x370E001F: _u(mime)}
        tree["__attach_version1.0_#00000000"] = {
            "__properties_version1.0": _props(b"\0" * 8, [(0x37050003, 1), (0x0E210003, 0),
                                                          (0x370B0003, 0xFFFFFFFF)], av), **_substg(av)}
    tree["__properties_version1.0"] = _props(
        struct.pack("<8sIIII8s", b"", 1, 1 if attach else 0, 1, 1 if attach else 0, b""),
        [(0x340D0003, 0x00040000), (0x00390040, ft), (0x0E060040, ft), (0x0E070003, 0)],
        msg_var)
    tree.update(_substg(msg_var))
    path.write_bytes(write_cfb(tree))


# ------------------------------------------------------------------ matrix

FORMATS = ("pdf", "png", "jpeg", "tiff", "docx", "doc", "xlsx", "xls", "pptx", "csv", "txt", "html", "eml", "msg")
EXT = {"jpeg": ".jpg"}

_WHY = {
    "pdf": "primary issued format; native text layer and scanned (rasterised) copy",
    "png": "screenshot / phone capture of a one-page document (Textract async, image/png)",
    "jpeg": "phone photo of a one-page document (Textract async, image/jpeg)",
    "tiff": "scanner / fax output; multi-page TIFF goes to Textract StartDocumentAnalysis (async)",
    "docx": "Word template issued by smaller organisations (native parse, tables keep row/col)",
    "doc": "legacy Word 97-2003 template (native piece-table parse; table cells lose row/col refs)",
    "xlsx": "spreadsheet export / template (native grid parse)",
    "xls": "legacy Excel 97-2003 export (native BIFF parse)",
    "pptx": "board / sales deck slide (native slide + table parse)",
    "csv": "system export (native delimited-table parse)",
    "txt": "plain-text print-out / export (native text + pipe-table parse)",
    "html": "web portal / online view saved as HTML (native visible-text parse)",
    "eml": "emailed document (RFC 5322; body text and native attachments are parsed)",
    "msg": "Outlook-saved message (body text and native attachments are parsed)",
}
_IMP_OFFICE = "not a realistic issuing format for this document type"


@dataclass(frozen=True)
class Spec:
    long: bool  # has long tables: multi-page / >= 40-row variants
    body: bool  # realistic as an email body (else attachment only)
    attach: str  # msg attachment format
    imp: dict[str, str]


KINDS = {
    "invoice": Spec(True, True, "docx", {"pptx": "invoices are not issued as slide decks (quotation covers decks)"}),
    "purchase_order": Spec(True, True, "xlsx", {"pptx": "purchase orders are not issued as slide decks"}),
    "receipt": Spec(False, True, "docx", {
        "docx": "receipts come from POS / e-commerce systems, not Word", "doc": "as docx",
        "xlsx": "a single receipt is not issued as a spreadsheet", "xls": "as xlsx",
        "pptx": "receipts are never slide decks",
        "csv": "a single receipt is not a CSV export (statement / POS exports are separate kinds)"}),
    "credit_note": Spec(False, True, "docx", {"pptx": "credit notes are not issued as slide decks"}),
    "debit_note": Spec(False, True, "docx", {"pptx": "debit notes are not issued as slide decks"}),
    "quotation": Spec(False, True, "docx", {}),
    "pos_sales_report": Spec(False, True, "xlsx", {
        "docx": "POS back-office exports PDF / spreadsheet / print, not Word", "doc": "as docx",
        "pptx": "Z reports are not slide decks"}),
    "pos_transaction_report": Spec(True, False, "xlsx", {
        "docx": "transaction journals are system exports, not Word", "doc": "as docx",
        "pptx": "a transaction journal is not a slide deck"}),
    "pos_refund_report": Spec(False, True, "xlsx", {
        "docx": "refund reports are system exports, not Word", "doc": "as docx",
        "pptx": "a refund report is not a slide deck"}),
    "bank_statement": Spec(True, False, "xlsx", {
        "docx": "banks do not issue statements as Word documents", "doc": "as docx",
        "pptx": "statements are not slide decks"}),
    "credit_card_statement": Spec(True, False, "xlsx", {
        "docx": "issuers do not issue statements as Word documents", "doc": "as docx",
        "pptx": "statements are not slide decks"}),
    "balance_sheet": Spec(True, False, "xlsx", {}),
    "income_statement": Spec(True, False, "xlsx", {}),
    "cash_flow_statement": Spec(False, False, "xlsx", {}),
    "inventory_report": Spec(True, False, "xlsx", {
        "docx": "stock reports come from WMS / ERP exports, not Word", "doc": "as docx",
        "pptx": "a stock valuation listing is not a slide deck"}),
    "delivery_note": Spec(True, True, "docx", {"pptx": "delivery notes are not slide decks"}),
    "expense_report": Spec(True, False, "xlsx", {
        "pptx": "expense claims are not slide decks",
        "txt": "expense tools export PDF / CSV / XLSX; a plain-text claim is not realistic"}),
    "payslip": Spec(False, False, "docx", {
        "pptx": "payslips are never slide decks",
        "csv": "a single payslip is not a CSV export (payroll_summary covers register exports)"}),
    "payroll_summary": Spec(True, False, "xlsx", {
        "docx": "payroll registers are system exports, not Word", "doc": "as docx",
        "pptx": "a payroll register is not a slide deck"}),
}
_KIND_WHY = {
    ("receipt", "txt"): "thermal-printer / POS text dump",
    ("receipt", "html"): "e-commerce web receipt",
    ("payslip", "eml"): "emailed payslip as a PDF attachment only (pay details in an email body are not realistic)",
    ("payslip", "msg"): "Outlook-saved payslip email, DOCX attachment only (body variant not realistic)",
    ("quotation", "pptx"): "sales-proposal deck with a pricing table",
}


def variants(kind: str, fmt: str) -> list[tuple[str, str]]:
    s = KINDS[kind]
    if fmt in s.imp:
        return []
    size = "multi" if s.long else "single"
    return {
        "pdf": [("native", "single"), ("scanned", "single")] + ([("native", "multi"), ("scanned", "multi")] if s.long else []),
        "png": [("image", "single")], "jpeg": [("image", "single")], "tiff": [("image", size)],
        "xlsx": [("native", size)], "csv": [("native", size)],
        "eml": ([("body", "single")] if s.body else []) + [("attach-pdf", size)],
        "msg": ([("body", "single")] if s.body else []) + [(f"attach-{s.attach}", "single")],
    }.get(fmt, [("native", "single")])


def write_matrix(rows: list[dict]) -> None:
    files = {}
    for r in rows:
        files.setdefault((r["kind"], r["format"]), []).append(r)
    n_app = sum(1 for k in KINDS for f in FORMATS if f not in KINDS[k].imp)
    n_imp = 19 * 14 - n_app
    abbr = {"pdf": "pdf", "png": "png", "jpeg": "jpg", "tiff": "tif", "docx": "docx", "doc": "doc", "xlsx": "xlsx",
            "xls": "xls", "pptx": "pptx", "csv": "csv", "txt": "txt", "html": "html", "eml": "eml", "msg": "msg"}
    out = [
        "# Regression matrix: 19 document kinds x 14 file formats",
        "",
        "Generated by `scripts/make_regression_fixtures.py` (do not edit by hand; re-run the script).",
        "Fixtures: `tests/fixtures/regression/<kind>/`, run list: `tests/fixtures/regression/manifest.csv`",
        "(`scripts/test-e2e.ps1 -Manifest tests/fixtures/regression/manifest.csv`).",
        "",
        "## Format count: 13 vs 14",
        "",
        "The request quoted 13 supported formats (247 combinations). The code supports **14** canonical",
        "formats: `praj/engines/native_formats.py` `MIME_BY_EXT` lists pdf, png, jpeg, tiff, docx, doc, xlsx,",
        "xls, pptx, csv, txt, html, eml, msg (`.htm`, `.jpg`, `.tif` are aliases), and IngestLambda",
        "`_ASYNC_MIME` + `_SYNC_MIME` (infra/cloudformation/main.yaml) route the same set. 19 x 14 =",
        "**266** cells. The Phase 0 book entry counted 15 by treating scanned PDF as its own format; here",
        "native vs scanned PDF, and single- vs multi-page, are **variants** inside the pdf cell.",
        "",
        "## Totals",
        "",
        f"- APPLICABLE: **{n_app}**",
        f"- IMPRACTICAL: **{n_imp}** (the pipeline would accept the file; the document type is not issued that way)",
        "- UNSUPPORTED: **0**. No kind x format cell is rejected by the code: every format route",
        "  (Textract async for pdf/png/jpeg/tiff, native parse for the rest) is kind-agnostic, and the",
        "  kind is classified from content. Code-based limits apply to *variants* only (below).",
        f"- Fixture documents generated: **{len(rows)}**",
        "",
        "## Unsupported variants (from the code)",
        "",
        "- Multi-page PNG / JPEG: a PNG/JPEG carries one image = one Textract page; long documents are",
        "  generated as multi-page PDF / TIFF instead, and PNG/JPEG fixtures are always one page.",
        "- Email (eml / msg) with an image or scanned-PDF attachment: `native_formats._parse_into` raises",
        "  `image needs OCR (Textract route)` and `_pdf` raises `PDF has no text layer` for attachments, so",
        "  the attachment is recorded in notes and not parsed. Email attachments are generated as native",
        "  PDF / DOCX / XLSX only.",
        "- msg with an RTF-only body: `_msg_message` notes `body is RTF only; not parsed`. Generated msg",
        "  files carry a plain-text body (PR_BODY).",
        "- doc tables: `_doc` keeps cell text but loses row/col refs (code `shortcut:` comment) - degraded,",
        "  not unsupported; doc fixtures are still generated.",
        "- Multi-page TIFF is supported: tiff goes to Textract StartDocumentAnalysis (async) and",
        "  `textract_completion_handler.py` keeps each block's Page.",
        "",
        "## Variant legend",
        "",
        "`<mode>_<size>` in file names and the manifest `variant` column:",
        "",
        "- `native` = text-bearing file; `scanned` = rasterised PDF, no text layer (200 dpi, skew, blur,",
        "  speckle, JPEG artefacts as `make_format_fixtures.scanned_look`); `image` = png (clean render),",
        "  jpeg (photo look), tiff (150 dpi grayscale, every page).",
        "- `body` = document in the email body; `attach-pdf|docx|xlsx` = cover note + native attachment.",
        "- `single` = one page / short table; `multi` = multi-page PDF/TIFF or a >= 40-row table",
        "  (spreadsheets, CSV, email attachments) for kinds with long tables.",
        "",
        "## Grid",
        "",
        "A = APPLICABLE (number of fixture files), I = IMPRACTICAL, U = UNSUPPORTED",
        "",
        "| kind | " + " | ".join(abbr[f] for f in FORMATS) + " |",
        "|---|" + "---|" * len(FORMATS),
    ]
    for k in KINDS:
        cells = [("I" if f in KINDS[k].imp else f"A{len(files.get((k, f), []))}") for f in FORMATS]
        out.append(f"| {k} | " + " | ".join(cells) + " |")
    out += ["", "## Cells", ""]
    for k in KINDS:
        out += [f"### {k}", "", "| format | status | reason | variants generated |", "|---|---|---|---|"]
        for f in FORMATS:
            if f in KINDS[k].imp:
                out.append(f"| {f} | IMPRACTICAL | {KINDS[k].imp[f]} | - |")
                continue
            vs = ", ".join(f"{r['variant']} ({r['pages']}p, {r['currency']})" for r in files.get((k, f), []))
            out.append(f"| {f} | APPLICABLE | {_KIND_WHY.get((k, f), _WHY[f])} | {vs} |")
        out.append("")
    MATRIX.parent.mkdir(parents=True, exist_ok=True)
    MATRIX.write_text("\n".join(out), encoding="utf-8", newline="\n")


# ------------------------------------------------------------------ generation

_OFFICE_MIME = {".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}


def generate() -> list[dict]:
    if OUT.exists():
        shutil.rmtree(OUT)  # generated output only; regenerated in full every run
    rows: list[dict] = []
    convert: list[tuple[Path, Path]] = []
    tmp = Path(tempfile.mkdtemp(prefix="praj-regression-"))
    try:
        for ki, kind in enumerate(KINDS):
            kdir = OUT / kind
            kdir.mkdir(parents=True)
            cells = [(f, m, s) for f in FORMATS for m, s in variants(kind, f)]
            for ci, (fmt, mode, size) in enumerate(cells):
                loc = LOCS[LOC_ORDER[(ki + ci) % len(LOC_ORDER)]]
                name = f"{kind}_{fmt}_{mode.replace('-', '')}_{size}"
                seed = zlib.crc32(name.encode()) ^ SEED
                doc = BUILDERS[kind](random.Random(seed), loc, size)
                t = truth(doc)
                bad = _rule_violations(t)
                assert not bad, f"{name}: rule violations {bad}"
                path = kdir / (name + EXT.get(fmt, "." + fmt))
                pages = 1
                if fmt == "pdf" and mode == "native":
                    pages = write_pdf(doc, path)
                elif fmt == "pdf" or fmt in ("png", "jpeg", "tiff"):
                    pages = write_images(doc, path, fmt, mode, seed & 0xFFFF)
                elif fmt in ("docx", "doc"):
                    write_docx(doc, path if fmt == "docx" else tmp / f"{name}.docx")
                    if fmt == "doc":
                        convert.append((tmp / f"{name}.docx", path))
                elif fmt in ("xlsx", "xls"):
                    write_xlsx(doc, path if fmt == "xlsx" else tmp / f"{name}.xlsx")
                    if fmt == "xls":
                        convert.append((tmp / f"{name}.xlsx", path))
                elif fmt == "pptx":
                    pages = write_pptx(doc, path)
                elif fmt == "csv":
                    write_csv(doc, path)
                elif fmt == "txt":
                    write_txt(doc, path)
                elif fmt == "html":
                    write_html(doc, path)
                elif fmt == "eml":
                    data = None
                    if mode != "body":
                        pages = write_pdf(doc, tmp / "att.pdf")
                        data = (tmp / "att.pdf").read_bytes()
                    write_eml(doc, path, mode, data)
                elif fmt == "msg":
                    att = None
                    if mode != "body":
                        ext = "." + mode.split("-")[1]
                        src = tmp / f"att{ext}"
                        (write_docx if ext == ".docx" else write_xlsx)(doc, src)
                        att = (f"{_slug(_subject(doc))}{ext}", src.read_bytes(), _OFFICE_MIME[ext])
                    write_msg(doc, path, att)
                if size == "multi" and fmt in ("pdf", "tiff"):
                    assert pages > 1, f"{name}: multi variant rendered on {pages} page"
                path.with_name(name + ".expected.json").write_text(
                    json.dumps(t, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
                rows.append({"file": f"{kind}/{path.name}", "kind": kind, "format": fmt, "variant": f"{mode}-{size}",
                             "pages": pages, "currency": loc.cur, "expected_fields": field_count(t)})
            print(f"  {kind}: {len(cells)} documents")
        if convert:
            _office(convert, rows)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    with (OUT / "manifest.csv").open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]), lineterminator="\n")
        w.writeheader()
        w.writerows(rows)
    write_matrix(rows)
    return rows


def _office(pairs: list[tuple[Path, Path]], rows: list[dict]) -> None:
    from make_office_fixtures import _powershell, _q
    words = [(s, d) for s, d in pairs if d.suffix == ".doc"]
    books = [(s, d) for s, d in pairs if d.suffix == ".xls"]
    w = "\n".join(f"  $d = $w.Documents.Open('{_q(s)}', $false, $true); $d.RemoveDocumentInformation(99); "
                  f"$d.SaveAs2('{_q(d)}', 0); $d.Close($false)" for s, d in words)
    x = "\n".join(f"  $b = $x.Workbooks.Open('{_q(s)}'); $b.RemoveDocumentInformation(99); "
                  f"$b.SaveAs('{_q(d)}', 56); $b.Close($false)" for s, d in books)
    script = f"""
$ErrorActionPreference = 'Stop'
$w = New-Object -ComObject Word.Application; $w.Visible = $false; $w.DisplayAlerts = 0
try {{
{w}
}} finally {{ $w.Quit() }}
$x = New-Object -ComObject Excel.Application; $x.Visible = $false; $x.DisplayAlerts = $false
try {{
{x}
}} finally {{ $x.Quit() }}
"""
    ok = _powershell(script)
    missing = {f"{d.parent.name}/{d.name}" for _, d in pairs if not d.exists()}
    print(f"  .doc/.xls via Office: {'ok' if ok and not missing else 'FAILED for ' + str(len(missing))}")
    for r in [r for r in rows if r["file"] in missing]:  # no Office: drop the cell, keep the rest
        (OUT / r["file"]).with_suffix(".expected.json").unlink(missing_ok=True)
        rows.remove(r)


# ------------------------------------------------------------------ local validation

_NUM = re.compile(r"(?<![A-Za-z])\(?-?\d[\d,]*(?:\.\d+)?\)?")
_IMAGE = ("png", "jpeg", "tiff")


def check(row: dict) -> list[str]:
    """Local (no Textract) validation of one manifest row; returns problems."""
    import compare_extraction as cx
    from praj.engines.native_formats import MIME_BY_EXT, parse_document
    from praj.engines.normalize import normalize, normalize_money
    path = OUT / row["file"]
    sidecar = path.with_suffix(".expected.json")
    if not path.exists() or not sidecar.exists():
        return [f"{row['file']}: file or sidecar missing"]
    t = json.loads(sidecar.read_text("utf-8"))
    if row["format"] in _IMAGE or row["variant"].startswith("scanned"):
        from PIL import Image
        if row["format"] == "pdf":
            from pypdf import PdfReader
            pages = PdfReader(path).pages
            n = len(pages)
            if "".join(p.extract_text() or "" for p in pages).strip():
                return [f"{row['file']}: scanned PDF has a text layer"]
        else:
            with Image.open(path) as im:
                n = getattr(im, "n_frames", 1)
        return [] if n == int(row["pages"]) else [f"{row['file']}: {n} pages, manifest says {row['pages']}"]
    blocks, _ = parse_document(path.read_bytes(), mime_type=MIME_BY_EXT[path.suffix], filename=path.name)
    text = "\n".join(b["text"] for b in blocks)
    low = " ".join(text.split()).lower()
    nums = {D(n.value) for tok in _NUM.findall(text) if (n := normalize_money(tok.rstrip(","))).ok}
    s = schema(t["kind"])
    want = dict(t["fields"])
    for tname, trows in {"line_items": t.get("line_items", []), **t.get("tables", {})}.items():
        for i, r in enumerate(trows):
            for c, v in r.items():
                want[cx.table_key(tname, i, c)] = v
    bad = []
    for name, v in want.items():
        k = cx._field_kind(s, name)
        if k in ("money", "number", "quantity", "count", "percent"):
            ok = D(normalize(k, v).value) in nums
        elif k == "date":
            ok = any(c.lower() in low for c in {v, *(fdate(v, L) for L in LOCS.values())})
        else:
            ok = " ".join(v.split()).lower() in low
        if not ok:
            bad.append(f"{row['file']}: {name}={v!r} not found in parsed text")
    return bad


def manifest() -> list[dict]:
    with (OUT / "manifest.csv").open(encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def main(argv: list[str]) -> int:
    rows = manifest() if "--check" in argv else generate()
    problems = [p for r in rows for p in check(r)]
    for p in problems:
        print("  FAIL", p)
    print(f"{len(rows)} fixtures, {len(problems)} local validation problems")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
