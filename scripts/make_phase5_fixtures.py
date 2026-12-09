"""Phase 5 (inventory and operations) fixtures: a two-page stock movement
report with returns, negative adjustments and mixed units (PDF), a stock
valuation with decimal kilogram quantities (XLSX), a delivery note with
back-orders (DOCX), a packing slip with rejected goods in mixed units (TXT),
a US expense report with a refund, company-card items and a cash advance
(CSV) and a UK expense claim with VAT (PDF).

Usage (local only; needs requirements-fixtures.txt):
    .venv\\Scripts\\python.exe scripts/make_phase5_fixtures.py

Writes tests/fixtures/phase5/<name>.<ext> and <name>.expected.json. All
names and figures are synthetic; every derived quantity, value and total is
computed below, so each truth is arithmetically consistent.
"""
from __future__ import annotations

import csv
import io
import json
import random
import sys
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "tests" / "fixtures" / "phase5"
sys.path.insert(0, str(ROOT / "scripts"))
from make_phase1_fixtures import _anonymise
from make_phase3_fixtures import _pdf_pages

D = Decimal
CENT = D("0.01")


def money(v: Decimal) -> str:
    return f"{v:,.2f}"


def acct(v: Decimal) -> str:
    """Accounting style: -18 -> "(18.00)"."""
    return f"({-v:,.2f})" if v < 0 else f"{v:,.2f}"


def qty(v: Decimal) -> str:
    """Stock-report style: negatives in parentheses, no trailing ".0"."""
    s = f"{abs(v).normalize():f}"
    return f"({s})" if v < 0 else s


# ---- inventory_report_a (PDF): two-page stock movement report -----------------

_ITEMS_A = [
    ("HB-M8", "Hex bolt M8x40", "EA"), ("HB-M10", "Hex bolt M10x50", "EA"),
    ("WS-M8", "Flat washer M8", "BOX"), ("NT-M8", "Nyloc nut M8", "BOX"),
    ("CB-25", "Cable tie 250mm", "PK"), ("GR-LT", "Lithium grease", "KG"),
    ("HO-12", "Hydraulic hose 12mm", "M"), ("OL-15", "Gear oil 15W40", "L"),
    ("BR-62", "Ball bearing 6204", "EA"), ("BR-63", "Ball bearing 6305", "EA"),
    ("VB-A3", "V-belt A38", "EA"), ("FL-01", "Oil filter OF-01", "EA"),
    ("FL-02", "Air filter AF-22", "EA"), ("GL-NT", "Nitrile gloves L", "BOX"),
    ("TP-48", "Duct tape 48mm", "ROLL"), ("SL-RD", "Silicone sealant", "EA"),
    ("WD-SS", "Welding rod 3.2mm", "KG"), ("PT-GY", "Primer grey", "L"),
    ("CH-08", "Roller chain 08B", "M"), ("SP-12", "Spring pin 12mm", "BOX"),
    ("FU-10", "Fuse 10A", "PK"), ("LB-55", "LED bulb 5W", "EA"),
    ("CL-50", "Hose clamp 50mm", "EA"), ("AB-80", "Abrasive disc P80", "PK"),
    ("RG-OR", "O-ring kit", "EA"), ("CP-22", "Copper pipe 22mm", "M"),
    ("SL-12", "Shaft seal 12x22", "EA"), ("ET-BL", "Electrical tape", "ROLL"),
    ("DG-WD", "Degreaser", "L"), ("AN-90", "Anchor bolt M10", "EA"),
    ("GS-SF", "Safety glasses", "EA"), ("MS-FP", "Dust mask FFP2", "BOX"),
    ("ZT-BR", "Zinc anode 50mm", "EA"), ("CW-M6", "Cap screw M6x20", "BOX"),
]


def inventory_report_a_truth() -> dict:
    rnd = random.Random(5)
    rows, total = [], D(0)
    for i, (sku, desc, unit) in enumerate(_ITEMS_A):
        dec = unit in ("KG", "L", "M")

        def q(lo: int, hi: int, *, _dec: bool = dec) -> Decimal:
            v = D(rnd.randint(lo, hi))
            return v + D("0.5") if _dec and rnd.random() < 0.5 else v

        opening, received, issued = q(20, 400), q(0, 300), q(10, 250)
        returned = D(rnd.randint(1, 6)) if i % 5 == 2 else None
        adj = (D(-rnd.randint(1, 4)) if i % 4 == 1
               else D(rnd.randint(1, 3)) if i % 9 == 0 else None)
        issued = min(issued, opening + received)
        closing = opening + received + (returned or 0) - issued + (adj or 0)
        cost = D(rnd.randint(15, 9000)) / 100
        value = (closing * cost).quantize(CENT)
        total += value
        row = {"sku": sku, "description": desc, "unit": unit, "opening_qty": qty(opening)}
        if received:
            row["received_qty"] = qty(received)
        if returned is not None:
            row["returned_qty"] = qty(returned)
        row["issued_qty"] = qty(issued)
        if adj is not None:
            row["adjustment_qty"] = qty(adj)
        row.update(closing_qty=qty(closing), unit_cost=money(cost), inventory_value=money(value))
        rows.append(row)
    return {"kind": "inventory_report", "fields": {
        "company_name": "Northgate Industrial Supply", "location": "Riverside Warehouse",
        "report_date": "2026-11-30", "period_start": "2026-11-01", "period_end": "2026-11-30",
        "report_number": "SMR-2026-11", "valuation_method": "Weighted average",
        "total_inventory_value": money(total), "currency": "USD"},
        "tables": {"items": rows}}


_COLS_A = [("SKU", 30, "sku"), ("Description", 72, "description"), ("UOM", 178, "unit"),
           ("Opening", 210, "opening_qty"), ("Received", 255, "received_qty"),
           ("Returns", 302, "returned_qty"), ("Issued", 345, "issued_qty"),
           ("Adj", 388, "adjustment_qty"), ("Closing", 420, "closing_qty"),
           ("Unit Cost", 465, "unit_cost"), ("Value", 528, "inventory_value")]


def inventory_report_a(t: dict, base: Path) -> None:
    f, rows = t["fields"], t["tables"]["items"]
    head = [(30, 40, f["company_name"], 15), (30, 58, "Stock Movement Report", 12),
            *[(30, 76 + 12 * i, text, 9) for i, text in enumerate((
                f"Location: {f['location']}", f"Report No: {f['report_number']}",
                "Period: 01 Nov 2026 to 30 Nov 2026", "As at: 30 November 2026",
                f"Valuation method: {f['valuation_method']}", "Currency: USD"))]]
    pages, per_page, y = [], 22, 0
    for p in range(0, len(rows), per_page):
        runs = head[:] if p == 0 else [
            (30, 40, f"{f['company_name']} - Stock Movement Report (continued)", 10)]
        y = 160 if p == 0 else 60
        runs.extend((x, y, title, 8) for title, x, _ in _COLS_A)
        for row in rows[p:p + per_page]:
            y += 14
            runs.extend((x, y, row.get(key, "-"), 8) for _, x, key in _COLS_A)
        runs.append((30, 760, f"Page {p // per_page + 1} of {-(-len(rows) // per_page)}", 7))
        pages.append(runs)
    pages[-1].extend([(345, y + 24, "Total inventory value", 9),
                      (520, y + 24, f["total_inventory_value"], 9)])
    _pdf_pages(base.with_suffix(".pdf"), pages)


# ---- inventory_report_b (XLSX): stock valuation, decimal kilograms ------------

_ITEMS_B = [("RM-1001", "Wheat flour T55", "kg", "1245.5", "0.62"),
            ("RM-1002", "Caster sugar", "kg", "380.25", "1.14"),
            ("RM-1003", "Unsalted butter", "kg", "96.4", "7.85"),
            ("RM-1004", "Free-range eggs", "tray", "42", "6.90"),
            ("RM-1005", "Dark chocolate 70%", "kg", "58.75", "12.40"),
            ("RM-1006", "Vanilla extract", "l", "3.5", "64.00"),
            ("PK-2001", "Cake box 10in", "ea", "640", "0.38"),
            ("PK-2002", "Greaseproof sheets", "pack", "35", "4.25"),
            ("PK-2003", "Paper bags medium", "ea", "2200", "0.06"),
            ("RM-1007", "Ground almonds", "kg", "22.8", "11.30")]


def inventory_report_b_truth() -> dict:
    rows, total = [], D(0)
    for code, desc, unit, on_hand, cost in _ITEMS_B:
        value = (D(on_hand) * D(cost)).quantize(CENT)
        total += value
        rows.append({"sku": code, "description": desc, "unit": unit, "closing_qty": on_hand,
                     "unit_cost": cost, "inventory_value": money(value)})
    return {"kind": "inventory_report", "fields": {
        "company_name": "Larkspur Bakehouse", "location": "Central Kitchen",
        "report_date": "2026-12-31", "valuation_method": "FIFO",
        "total_inventory_value": money(total), "currency": "EUR"},
        "tables": {"items": rows}}


def inventory_report_b(t: dict, base: Path) -> None:
    from openpyxl import Workbook
    f = t["fields"]
    wb = Workbook()
    _anonymise(wb.properties)
    ws = wb.active
    ws.title = "Stock valuation"
    for row in [[f["company_name"]], ["Inventory Valuation"], ["Location", f["location"]],
                ["As at", "31 December 2026"], ["Valuation method", f["valuation_method"]],
                ["Currency", "EUR"], [],
                ["Item Code", "Description", "UOM", "Qty on Hand", "Unit Cost", "Value"]]:
        ws.append(row)
    for r in t["tables"]["items"]:
        ws.append([r["sku"], r["description"], r["unit"], float(r["closing_qty"]),
                   float(r["unit_cost"]), float(r["inventory_value"].replace(",", ""))])
        for c in ws[ws.max_row][4:6]:
            c.number_format = "#,##0.00"
    ws.append([])
    ws.append(["Total inventory value", "", "", "", "",
               float(f["total_inventory_value"].replace(",", ""))])
    ws[ws.max_row][5].number_format = "#,##0.00"
    wb.save(base.with_suffix(".xlsx"))


# ---- delivery_note_a (DOCX): back-ordered lines -------------------------------

_DN_A = [("FX-2210", "Socket head screw M6x16", 500, 500),
         ("FX-2214", "Socket head screw M8x25", 400, 250),
         ("FX-3105", "Spring washer M8", 400, 400), ("FX-4120", "Threaded rod M10 1m", 60, 36),
         ("FX-5002", "Wall plug 8mm", 1000, 1000), ("FX-6311", "Eye bolt M12", 24, 0),
         ("FX-7009", "Turnbuckle M10", 30, 30)]


def delivery_note_a_truth() -> dict:
    rows = [{"item_code": code, "description": desc, "unit": "EA", "ordered_qty": str(o),
             "delivered_qty": str(d), "backordered_qty": str(o - d)}
            for code, desc, o, d in _DN_A]
    return {"kind": "delivery_note", "fields": {
        "supplier_name": "Halden Fasteners Ltd", "delivery_note_number": "DN-40817",
        "delivery_date": "2026-11-14", "po_number": "PO-22591",
        "customer_name": "Brightwater Engineering", "carrier": "Swiftline Freight",
        "tracking_number": "SWL7730019", "total_packages": "6",
        "total_quantity": str(sum(d for *_, d in _DN_A))},
        "tables": {"items": rows}}


def delivery_note_a(t: dict, base: Path) -> None:
    from docx import Document
    f = t["fields"]
    d = Document()
    _anonymise(d.core_properties)
    d.add_heading(f["supplier_name"], level=1)
    d.add_paragraph("Unit 4, Mill Lane Trading Estate, Sheffield S9 2RT")
    d.add_heading("DELIVERY NOTE", level=2)
    for line in (f"Delivery Note No: {f['delivery_note_number']}",
                 "Delivery Date: 14 November 2026", f"Your Order: {f['po_number']}",
                 f"Deliver to: {f['customer_name']}", "Site: 18 Harbour Road, Hull HU1 4LP",
                 f"Carrier: {f['carrier']}", f"Tracking No: {f['tracking_number']}",
                 f"Packages: {f['total_packages']}"):
        d.add_paragraph(line)
    cols = ["Item Code", "Description", "Unit", "Ordered", "Delivered", "Backordered"]
    keys = ["item_code", "description", "unit", "ordered_qty", "delivered_qty", "backordered_qty"]
    table = d.add_table(rows=1, cols=len(cols))
    for c, title in zip(table.rows[0].cells, cols, strict=True):
        c.text = title
    for r in t["tables"]["items"]:
        for c, k in zip(table.add_row().cells, keys, strict=True):
            c.text = r[k]
    d.add_paragraph(f"Total quantity delivered: {f['total_quantity']}")
    d.add_paragraph("Back-ordered items will follow in a separate delivery.")
    d.save(str(base.with_suffix(".docx")))


# ---- delivery_note_b (TXT): packing slip, rejected goods, mixed units ---------

_DN_B = [("VEG-014", "Vine tomatoes", "kg", "24.5", "1.5"),
         ("VEG-022", "Red onions", "kg", "40", None), ("FRU-101", "Lemons", "box", "6", "1"),
         ("HRB-007", "Flat-leaf parsley", "bunch", "30", None),
         ("DRY-310", "Arborio rice", "kg", "25", None),
         ("DAI-045", "Double cream 1L", "each", "18", "2"),
         ("FRU-118", "Avocados", "tray", "4", None)]


def delivery_note_b_truth() -> dict:
    rows = []
    for code, desc, unit, delivered, rejected in _DN_B:
        row = {"item_code": code, "description": desc, "unit": unit, "delivered_qty": delivered}
        if rejected:
            row["rejected_qty"] = rejected
        row["accepted_qty"] = qty(D(delivered) - D(rejected or 0))
        rows.append(row)
    return {"kind": "delivery_note", "fields": {
        "supplier_name": "Marlow Fresh Produce", "delivery_note_number": "PS-118204",
        "delivery_date": "2026-12-03", "po_number": "4471",
        "customer_name": "The Copper Kettle Bistro", "total_packages": "11"},
        "tables": {"items": rows}}


def delivery_note_b(t: dict, base: Path) -> None:
    f = t["fields"]
    lines = [f["supplier_name"], "PACKING SLIP", "",
             f"Packing Slip No: {f['delivery_note_number']}", "Dispatch Date: 03 Dec 2026",
             f"Order No: {f['po_number']}", f"Ship To: {f['customer_name']}",
             f"Cartons: {f['total_packages']}", "",
             "| Code | Description | Unit | Delivered | Rejected | Accepted |",
             "|---|---|---|---|---|---|"]
    lines += [f"| {r['item_code']} | {r['description']} | {r['unit']} | {r['delivered_qty']} | "
              f"{r.get('rejected_qty', '-')} | {r['accepted_qty']} |"
              for r in t["tables"]["items"]]
    lines += ["", "Rejected items returned with the driver (damaged in transit).",
              "Received by: ____________", ""]
    base.with_suffix(".txt").write_text("\n".join(lines), encoding="utf-8", newline="\n")


# ---- expense_report_a (CSV): refund, company card, cash advance ----------------

_EXP_A = [("02-Nov-2026", "Airfare", "Delta Air Lines", "412.60", "0.00", "No", "Company card"),
          ("03-Nov-2026", "Lodging", "Harbor View Hotel", "537.00", "64.44", "Yes",
           "Personal card"),
          ("03-Nov-2026", "Meals", "Blue Fin Grill", "86.40", "7.56", "Yes", "Personal card"),
          ("04-Nov-2026", "Ground transport", "Metro Cab Co", "38.50", "0.00", "Yes", "Cash"),
          ("04-Nov-2026", "Meals", "Corner Deli", "21.75", "1.90", "Yes", "Cash"),
          ("05-Nov-2026", "Conference fee", "DevSummit 2026", "695.00", "0.00", "No",
           "Company card"),
          ("06-Nov-2026", "Lodging", "Harbor View Hotel refund", "-89.50", "-10.74", "Yes",
           "Personal card"),
          ("06-Nov-2026", "Parking", "Airport parking", "54.00", "0.00", "Yes", "Personal card")]


def expense_report_a_truth() -> dict:
    rows, sub, tax, non_reimb = [], D(0), D(0), D(0)
    for date, cat, desc, amount, t, reimb, paid in _EXP_A:
        a, tx = D(amount), D(t)
        sub, tax = sub + a, tax + tx
        if reimb == "No":
            non_reimb += a + tx
        rows.append({"date": f"2026-11-{date[:2]}", "category": cat, "description": desc,
                     "amount": money(a), "tax": money(tx), "total": money(a + tx),
                     "reimbursable": reimb, "paid_by": paid})
    total, advance = sub + tax, D("300.00")
    return {"kind": "expense_report", "fields": {
        "employee_name": "Dana Whitfield", "employee_id": "E-10482",
        "report_number": "EXP-2026-0381", "report_date": "2026-11-09",
        "period_start": "2026-11-02", "period_end": "2026-11-06",
        "department": "Solutions Engineering", "approver": "Marcus Lee", "currency": "USD",
        "subtotal": money(sub), "tax_total": money(tax), "total_expenses": money(total),
        "non_reimbursable_total": money(non_reimb), "advance_amount": money(advance),
        "amount_due": money(total - non_reimb - advance)},
        "tables": {"expenses": rows}}


def expense_report_a(t: dict, base: Path) -> None:
    f = t["fields"]
    rows = [["Expense Report"], ["Employee", f["employee_name"]],
            ["Employee ID", f["employee_id"]], ["Report No", f["report_number"]],
            ["Date Submitted", "Nov 9, 2026"], ["Period From", "Nov 2, 2026"],
            ["Period To", "Nov 6, 2026"],
            ["Department", f["department"]], ["Approved By", f["approver"]],
            ["Currency", "USD"], [],
            ["Date", "Category", "Description", "Amount", "Tax", "Total", "Reimbursable",
             "Paid By"]]
    rows += [[d, r["category"], r["description"], r["amount"], r["tax"], r["total"],
              r["reimbursable"], r["paid_by"]]
             for (d, *_), r in zip(_EXP_A, t["tables"]["expenses"], strict=True)]
    rows += [[], ["Subtotal", "", "", f["subtotal"]], ["Tax", "", "", f["tax_total"]],
             ["Total Expenses", "", "", f["total_expenses"]],
             ["Less company paid", "", "", f["non_reimbursable_total"]],
             ["Less cash advance", "", "", f["advance_amount"]],
             ["Amount Due to Employee", "", "", f["amount_due"]]]
    buf = io.StringIO()
    csv.writer(buf, lineterminator="\n").writerows(rows)
    base.with_suffix(".csv").write_text(buf.getvalue(), encoding="utf-8", newline="\n")


# ---- expense_report_b (PDF): UK claim with VAT, a refund line ------------------

_EXP_B = [("12 Oct 2026", "Rail travel", "Great Western Railway", "86.40", None),
          ("12 Oct 2026", "Subsistence", "Pret A Manger", "9.13", "1.82"),
          ("13 Oct 2026", "Hotel", "Premier Inn Bristol", "95.00", "19.00"),
          ("13 Oct 2026", "Mileage", "142 miles at 0.45", "63.90", None),
          ("14 Oct 2026", "Client meal", "The Olive Tree", "118.75", "23.75"),
          ("15 Oct 2026", "Stationery", "Rymans refund", "(18.00)", "(3.60)")]


def expense_report_b_truth() -> dict:
    def amt(s: str) -> Decimal:
        return -D(s.strip("()")) if s.startswith("(") else D(s)

    rows, net, vat = [], D(0), D(0)
    for date, cat, desc, n, v in _EXP_B:
        a, tx = amt(n), amt(v) if v else D(0)
        net, vat = net + a, vat + tx
        row = {"date": f"2026-10-{date[:2]}", "category": cat, "description": desc, "amount": n}
        if v:
            row["tax"] = v
        row["total"] = acct(a + tx)
        rows.append(row)
    total, advance = net + vat, D("150.00")
    return {"kind": "expense_report", "fields": {
        "employee_name": "Priya Raman", "company_name": "Ashdown Consulting Ltd",
        "report_number": "EC-0917", "report_date": "2026-10-19", "department": "Advisory",
        "purpose": "Client workshop, Bristol", "currency": "GBP", "subtotal": acct(net),
        "tax_total": acct(vat), "total_expenses": acct(total), "advance_amount": money(advance),
        "amount_due": acct(total - advance)},
        "tables": {"expenses": rows}}


_COLS_B = [("Date", 40, "date"), ("Type", 98, "category"), ("Details", 175, "description"),
           ("Net", 350, "amount"), ("VAT", 410, "tax"), ("Gross", 470, "total")]


def expense_report_b(t: dict, base: Path) -> None:
    f = t["fields"]
    r = [(40, 40, f["company_name"], 14), (40, 60, "Employee Expense Claim", 12),
         *[(40, 82 + 13 * i, text, 9) for i, text in enumerate((
             f"Employee: {f['employee_name']}", f"Claim No: {f['report_number']}",
             f"Department: {f['department']}", "Date Submitted: 19 Oct 2026",
             f"Purpose: {f['purpose']}", "All amounts in GBP"))]]
    y = 175
    r.extend((x, y, title, 9) for title, x, _ in _COLS_B)
    for (date, *_), row in zip(_EXP_B, t["tables"]["expenses"], strict=True):
        y += 15
        r.extend((x, y, date if key == "date" else row.get(key, "-"), 9)
                 for _, x, key in _COLS_B)
    for label, key in (("Net total", "subtotal"), ("VAT total", "tax_total"),
                       ("Total claimed", "total_expenses"),
                       ("Less cash advance", "advance_amount"), ("Amount due", "amount_due")):
        y += 16
        r.extend([(300, y, label, 9), (470, y, f[key], 9)])
    r.append((40, y + 30, "I confirm these expenses were incurred for business purposes.", 8))
    _pdf_pages(base.with_suffix(".pdf"), [r])


FIXTURES = {
    "inventory_report_a": (inventory_report_a_truth, inventory_report_a),
    "inventory_report_b": (inventory_report_b_truth, inventory_report_b),
    "delivery_note_a": (delivery_note_a_truth, delivery_note_a),
    "delivery_note_b": (delivery_note_b_truth, delivery_note_b),
    "expense_report_a": (expense_report_a_truth, expense_report_a),
    "expense_report_b": (expense_report_b_truth, expense_report_b),
}


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    for name, (truth_fn, writer) in FIXTURES.items():
        truth = truth_fn()
        writer(truth, OUT / name)
        (OUT / f"{name}.expected.json").write_text(
            json.dumps(truth, indent=2) + "\n", encoding="utf-8", newline="\n")
        print(f"  {name}: written")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
