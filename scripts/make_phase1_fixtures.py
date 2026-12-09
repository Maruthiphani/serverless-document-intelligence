"""Phase 1 (doc-type expansion) fixtures: receipts, credit/debit notes,
quotation, purchase order -- each in its own vendor layout and file format.

Usage (local only; needs requirements-fixtures.txt):
    .venv\\Scripts\\python.exe scripts/make_phase1_fixtures.py

Writes tests/fixtures/phase1/<name>.<ext> and <name>.expected.json (the
ground truth test-e2e.ps1 scores against). All parties, numbers and
addresses are synthetic. Every truth below is arithmetically consistent
except where a layout is deliberately tax-inclusive (receipt_eshop).
"""
from __future__ import annotations

import html
import json
import sys
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import format_datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "tests" / "fixtures" / "phase1"


def _items(*rows: tuple[str, str, str | None, str]) -> list[dict]:
    """None = not printed on the document (so not in the ground truth)."""
    return [{k: v for k, v in zip(("description", "quantity", "unit_price", "amount"), r)
             if v is not None} for r in rows]


TRUTH: dict[str, dict] = {
    "receipt_grocery": {"kind": "receipt", "fields": {
        "merchant_name": "FRESHWAY MARKET", "transaction_date": "2026-11-18",
        "receipt_number": "0217-03-58841", "subtotal": "23.84", "discount_amount": "-1.50",
        "tax_amount": "1.79", "total_amount": "24.13", "amount_tendered": "30.00",
        "change_due": "5.87", "payment_method": "CASH"},
        "line_items": _items(("WHOLE MILK 1GAL", "1", "4.29", "4.29"),
                             ("SOURDOUGH LOAF", "1", "5.49", "5.49"),
                             ("EGGS LARGE 12CT", "2", "3.79", "7.58"),
                             ("BANANAS", "2", "1.49", "2.98"),
                             ("GROUND COFFEE", "1", "3.50", "3.50"))},
    "receipt_cafe": {"kind": "receipt", "fields": {
        "merchant_name": "Blue Heron Coffee Co.", "transaction_date": "2026-12-02",
        "receipt_number": "A-1093", "subtotal": "16.75", "tax_amount": "1.51",
        "tip_amount": "3.00", "total_amount": "21.26", "payment_method": "VISA"},
        "line_items": _items(("Oat Latte (L)", "1", "5.75", "5.75"),
                             ("Blueberry Scone", "2", "3.25", "6.50"),
                             ("Cold Brew", "1", "4.50", "4.50"))},
    "receipt_eshop": {"kind": "receipt", "fields": {
        "merchant_name": "Kestrel Gadgets Ltd", "transaction_date": "2026-11-27",
        "receipt_number": "KG-448120", "subtotal": "29.99", "tax_amount": "5.00",
        "total_amount": "29.99", "payment_method": "Mastercard", "currency": "GBP"},
        "line_items": _items(("Slim phone case", "1", None, "12.99"),
                             ("USB-C cable 2m", "2", None, "17.00"))},
    "credit_note_a": {"kind": "credit_note", "fields": {
        "vendor_name": "Northwind Office Supplies Ltd", "credit_note_number": "CN-2026-0142",
        "credit_note_date": "2026-11-25", "original_invoice_number": "INV-2026-0981",
        "customer_name": "Harbor Dental Clinic", "reason": "Goods returned damaged in transit",
        "subtotal": "238.00", "tax_amount": "47.60",
        "total_amount": "285.60", "currency": "GBP"},
        "line_items": _items(("Ergonomic office chair", "1", "189.00", "189.00"),
                             ("LED desk lamp", "2", "24.50", "49.00"))},
    "credit_note_b": {"kind": "credit_note", "fields": {
        "vendor_name": "Pinecrest Software, Inc.", "credit_note_number": "CM-88417",
        "credit_note_date": "2026-11-30", "original_invoice_number": "55120",
        "customer_name": "Lakeside Logistics LLC", "subtotal": "510.00", "tax_amount": "40.80",
        "total_amount": "-550.80"},
        "line_items": _items(("Annual licence - unused seats", "3", "120.00", "360.00"),
                             ("Onboarding workshop (cancelled)", "1", "150.00", "150.00"))},
    "debit_note_a": {"kind": "debit_note", "fields": {
        "issuer_name": "Greenfield Foods Pvt Ltd", "debit_note_number": "DN/26-27/037",
        "debit_note_date": "2026-12-05", "recipient_name": "Sunrise Packaging Co.",
        "original_invoice_number": "SP-7731", "reason": "Short supply and price difference",
        "subtotal": "1070.00", "tax_amount": "192.60",
        "total_amount": "1262.60", "currency": "INR"},
        "line_items": _items(("Corrugated boxes - short supply", "200", "4.75", "950.00"),
                             ("Price difference on stretch film", "1", "120.00", "120.00"))},
    "quotation_a": {"kind": "quotation", "fields": {
        "vendor_name": "Brightline Electrical Services LLC", "quote_number": "Q-30518",
        "quote_date": "2026-12-03", "valid_until": "2027-01-02",
        "customer_name": "Maple Ridge Apartments", "subtotal": "3142.00",
        "discount_amount": "-157.10", "tax_amount": "186.56", "total_amount": "3171.46"},
        "line_items": _items(("LED panel light 2x4", "24", "68.00", "1632.00"),
                             ("Installation labour (hours)", "16", "85.00", "1360.00"),
                             ("Disposal of old fixtures", "1", "150.00", "150.00"))},
    "purchase_order_a": {"kind": "purchase_order", "fields": {
        "buyer_name": "Cobalt Manufacturing Corp", "po_number": "PO-77310",
        "order_date": "2026-11-20", "supplier_name": "Allied Fasteners Inc.",
        "delivery_date": "2026-12-15", "subtotal": "1412.50", "shipping_amount": "85.00",
        "tax_amount": "98.88", "total_amount": "1596.38"},
        "line_items": _items(("Hex bolt M10x40 (box of 100)", "40", "18.50", "740.00"),
                             ("Flat washer M10 (box of 200)", "25", "9.20", "230.00"),
                             ("Lock nut M10 (box of 100)", "30", "14.75", "442.50"))},
}


# ------------------------------------------------------------------ PDF


def _pdf(path: Path, runs: list[tuple[float, float, str, int]]) -> None:
    """Minimal text PDF (Helvetica, US Letter). runs = (x, y-from-top, text, size)."""
    def esc(s: str) -> str:
        return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    ops = ["BT"]
    for x, y, text, size in runs:
        ops.append(f"/F1 {size} Tf 1 0 0 1 {x:.1f} {792 - y:.1f} Tm ({esc(text)}) Tj")
    ops.append("ET")
    stream = "\n".join(ops).encode("latin-1")
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
         b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>"),
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
    ]
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for i, body in enumerate(objs, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    path.write_bytes(bytes(out))


def _table(runs: list, y: float, cols: list[float], header: list[str], rows: list[list[str]],
           size: int = 10) -> float:
    for x, h in zip(cols, header):
        runs.append((x, y, h, size))
    for r in rows:
        y += 16
        for x, v in zip(cols, r):
            runs.append((x, y, v, size))
    return y + 24


def _rows(t: dict) -> list[list[str]]:
    return [[i["description"], i["quantity"], i["unit_price"], i["amount"]] for i in t["line_items"]]


def receipt_cafe(t: dict, base: Path) -> None:
    f = t["fields"]
    r = [(200, 60, f["merchant_name"], 16), (210, 80, "77 Mill Street, Burlington, VT 05401", 9),
         (60, 120, f"Order #{f['receipt_number']}", 10), (330, 120, "Dec 02, 2026  08:41 AM", 10)]
    y = _table(r, 160, [60, 300, 380, 470], ["Item", "Qty", "Price", "Total"], _rows(t))
    for label, val in (("Subtotal", f["subtotal"]), ("Tax (9%)", f["tax_amount"]),
                       ("Tip", f["tip_amount"]), ("TOTAL", f["total_amount"])):
        r += [(300, y, label, 11), (470, y, val, 11)]
        y += 18
    r += [(60, y + 10, "Paid by: VISA ****4417   Auth 08812Z", 10),
          (200, y + 40, "Thank you - see you tomorrow!", 10)]
    _pdf(base.with_suffix(".pdf"), r)
    _png_from_pdf(base.with_suffix(".pdf"))


def credit_note_b(t: dict, base: Path) -> None:
    f = t["fields"]
    r = [(60, 60, f["vendor_name"], 16), (60, 78, "2200 Ridgeview Parkway, Suite 400", 9),
         (60, 90, "Boulder, CO 80301", 9), (430, 60, "CREDIT MEMO", 14),
         (380, 120, f"Credit Memo #: {f['credit_note_number']}", 10),
         (380, 136, "Issue Date: November 30, 2026", 10),
         (380, 152, f"Invoice Reference: {f['original_invoice_number']}", 10),
         (60, 120, "Customer:", 10), (60, 136, f["customer_name"], 10),
         (60, 152, "90 Dockside Ave, Duluth, MN 55802", 9)]
    y = _table(r, 200, [60, 330, 400, 480], ["Description", "Qty", "Unit Price", "Amount"],
               _rows(t))
    for label, val in (("Subtotal", f["subtotal"]), ("Sales Tax (8%)", f["tax_amount"]),
                       ("Total Credit", "(550.80)")):
        r += [(330, y, label, 11), (480, y, val, 11)]
        y += 18
    r.append((60, y + 20, "This credit will be applied to your next invoice.", 9))
    _pdf(base.with_suffix(".pdf"), r)


def purchase_order_a(t: dict, base: Path) -> None:
    f = t["fields"]
    r = [(60, 60, "PURCHASE ORDER", 18), (60, 90, f["buyer_name"], 12),
         (60, 104, "1450 Foundry Lane, Akron, OH 44308", 9),
         (380, 90, f"PO Number: {f['po_number']}", 10), (380, 106, "Order Date: 2026-11-20", 10),
         (380, 122, "Delivery Date: 2026-12-15", 10),
         (60, 140, "Vendor:", 10), (60, 154, f["supplier_name"], 10),
         (60, 168, "38 Rivet Road, Toledo, OH 43604", 9),
         (320, 140, "Ship To:", 10), (320, 154, "Cobalt Manufacturing Corp - Plant 2", 10)]
    y = _table(r, 210, [60, 330, 400, 480], ["Item Description", "Qty", "Unit Price", "Amount"],
               _rows(t))
    for label, val in (("Subtotal", f["subtotal"]), ("Freight", f["shipping_amount"]),
                       ("Tax (7%)", f["tax_amount"]), ("Total", f["total_amount"])):
        r += [(330, y, label, 11), (480, y, val, 11)]
        y += 18
    r.append((60, y + 20, "Terms: Net 30. Quote PO number on all shipping documents.", 9))
    _pdf(base.with_suffix(".pdf"), r)


def _png_from_pdf(pdf: Path) -> None:
    sys.path.insert(0, str(ROOT / "scripts"))
    from make_format_fixtures import render_first_page, scanned_look  # local fixture deps
    scanned_look(render_first_page(pdf), seed=len(pdf.name)).save(
        pdf.with_suffix(".png"), "PNG", dpi=(200, 200))
    pdf.unlink()  # the receipt is delivered as a phone/scanner image only


# ------------------------------------------------------------- text / eml


def receipt_grocery(t: dict, base: Path) -> None:
    f = t["fields"]
    w = 42
    items = [f"{i['description']:<20}{i['quantity'] + ' @ ' + i['unit_price']:>12}{i['amount']:>10}"
             for i in t["line_items"]]
    lines = [
        f["merchant_name"].center(w), "418 Harbor Road".center(w), "Portland, OR 97205".center(w),
        "Tel (503) 555-0142".center(w), "",
        "Store 0217   Reg 03   Cashier: Dana", f"2026-11-18 14:32   Rcpt {f['receipt_number']}",
        "-" * w, *items, "-" * w,
        f"{'SUBTOTAL':<32}{f['subtotal']:>10}",
        f"{'MEMBER SAVINGS':<32}{f['discount_amount']:>10}",
        f"{'TAX 7.5%':<32}{f['tax_amount']:>10}", f"{'TOTAL':<32}{f['total_amount']:>10}", "",
        f"{'CASH':<32}{f['amount_tendered']:>10}", f"{'CHANGE':<32}{f['change_due']:>10}", "",
        "THANK YOU FOR SHOPPING".center(w), "Returns within 14 days with receipt".center(w),
    ]
    base.with_suffix(".txt").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


def receipt_eshop(t: dict, base: Path) -> None:
    f = t["fields"]
    rows = "\n".join(f"  {i['description']:<24}x{i['quantity']:<4}GBP {i['amount']:>7}"
                     for i in t["line_items"])
    body = (
        "Hi Sam,\n\nThanks for your order - here is your receipt.\n\n"
        f"{f['merchant_name']}\nUnit 4, Wharf Street, Leeds LS2 7EQ\n\n"
        f"Receipt no: {f['receipt_number']}\nOrder date: 27 November 2026\n"
        f"Currency: {f['currency']}\n\n{rows}\n\n"
        f"  Subtotal:          GBP {f['subtotal']}\n  Delivery:          FREE\n"
        f"  Total paid:        GBP {f['total_amount']}\n"
        f"  (includes VAT 20%: GBP {f['tax_amount']})\n\n"
        f"Paid with {f['payment_method']} ending 2291\n\n"
        "Questions? Reply to this email.\n"
    )
    msg = EmailMessage()
    msg["From"] = "Kestrel Gadgets <receipts@kestrel-gadgets.example>"
    msg["To"] = "customer@example.invalid"
    msg["Subject"] = f"Your Kestrel Gadgets receipt {f['receipt_number']}"
    msg["Date"] = format_datetime(datetime(2026, 11, 27, 10, 5, tzinfo=UTC))
    msg.set_content(body)
    base.with_suffix(".eml").write_bytes(bytes(msg))


# ---------------------------------------------------------- office / html


def _anonymise(props: object) -> None:
    for attr in ("author", "creator", "last_modified_by", "lastModifiedBy"):
        if hasattr(props, attr):
            setattr(props, attr, "praj-fixtures")


def credit_note_a(t: dict, base: Path) -> None:
    from docx import Document
    f = t["fields"]
    d = Document()
    _anonymise(d.core_properties)
    d.add_heading(f["vendor_name"], level=1)
    d.add_paragraph("12 Canal Row, Manchester M1 3HE  |  VAT Reg GB 284 1937 55")
    d.add_heading("CREDIT NOTE", level=2)
    for line in (f"Credit Note No: {f['credit_note_number']}", "Date: 25/11/2026",
                 f"Original Invoice: {f['original_invoice_number']}", "",
                 "Credit To:", f["customer_name"], "4 Quay Street, Salford M5 3XT", "",
                 f"Reason: {f['reason']}"):
        d.add_paragraph(line)
    tab = d.add_table(rows=1, cols=4)
    for c, h in zip(tab.rows[0].cells, ("Description", "Qty", "Unit Price (GBP)", "Amount (GBP)")):
        c.text = h
    for row in _rows(t):
        for c, v in zip(tab.add_row().cells, row):
            c.text = v
    for line in (f"Subtotal: {f['subtotal']}", f"VAT @ 20%: {f['tax_amount']}",
                 f"Total Credit: {f['total_amount']}", f"Currency: {f['currency']}"):
        d.add_paragraph(line)
    d.save(base.with_suffix(".docx"))


def debit_note_a(t: dict, base: Path) -> None:
    from openpyxl import Workbook
    f = t["fields"]
    wb = Workbook()
    _anonymise(wb.properties)
    ws = wb.active
    ws.title = "Debit Note"
    rows = [
        [f["issuer_name"]], ["Plot 14, MIDC Industrial Area, Pune 411019"], [],
        ["DEBIT NOTE"], ["Debit Note No.", f["debit_note_number"]],
        ["Debit Note Date", "2026-12-05"], ["Debit To", f["recipient_name"]],
        ["Against Invoice", f["original_invoice_number"]],
        ["Reason", f["reason"]], ["Currency", f["currency"]], [],
        ["Particulars", "Qty", "Rate", "Amount"],
        *[[r[0], int(r[1]), float(r[2]), float(r[3])] for r in _rows(t)], [],
        ["", "", "Sub Total", float(f["subtotal"])], ["", "", "GST 18%", float(f["tax_amount"])],
        ["", "", "Total Debit", float(f["total_amount"])],
    ]
    for r in rows:
        ws.append(r)
    for row in ws.iter_rows():
        for c in row:
            if isinstance(c.value, float):
                c.number_format = "#,##0.00"
    wb.save(base.with_suffix(".xlsx"))


def quotation_a(t: dict, base: Path) -> None:
    f = t["fields"]
    e = html.escape
    rows = "".join(
        "<tr>" + "".join(f"<td>{e(v)}</td>" for v in r) + "</tr>" for r in _rows(t))
    doc = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>Quotation {e(f['quote_number'])}</title></head>
<body>
<h1>{e(f['vendor_name'])}</h1>
<p>905 Copper Street, Lansing, MI 48906 &middot; Licensed electrical contractor</p>
<h2>QUOTATION</h2>
<p>Quote #: {e(f['quote_number'])}<br>Date: 2026-12-03<br>Valid Until: 2027-01-02</p>
<p>Prepared For:<br>{e(f['customer_name'])}<br>300 Ridge Road, Okemos, MI 48864</p>
<table border="1">
<tr><th>Description</th><th>Qty</th><th>Rate</th><th>Amount</th></tr>
{rows}
</table>
<p>Subtotal: {f['subtotal']}<br>Discount (5%): {f['discount_amount']}<br>
Sales Tax (6.25%): {f['tax_amount']}<br><b>Total: {f['total_amount']}</b></p>
<p>Prices valid for 30 days. Work scheduled on acceptance.</p>
</body></html>
"""
    base.with_suffix(".html").write_text(doc, encoding="utf-8", newline="\n")


WRITERS = {
    "receipt_grocery": receipt_grocery, "receipt_cafe": receipt_cafe,
    "receipt_eshop": receipt_eshop, "credit_note_a": credit_note_a,
    "credit_note_b": credit_note_b, "debit_note_a": debit_note_a,
    "quotation_a": quotation_a, "purchase_order_a": purchase_order_a,
}


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    for name, truth in TRUTH.items():
        base = OUT / name
        WRITERS[name](truth, base)
        (OUT / f"{name}.expected.json").write_text(
            json.dumps(truth, indent=2) + "\n", encoding="utf-8", newline="\n")
        print(f"  {name}: written")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
