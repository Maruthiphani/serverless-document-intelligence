"""Phase 2 (doc-type expansion) fixtures: point-of-sale reports -- a thermal
Z report, a retail daily sales summary, a transaction journal and a refund
report, each in its own layout and file format.

Usage (local only; needs requirements-fixtures.txt):
    .venv\\Scripts\\python.exe scripts/make_phase2_fixtures.py

Writes tests/fixtures/phase2/<name>.<ext> and <name>.expected.json (the
ground truth test-e2e.ps1 scores against). All stores, numbers and receipt
numbers are synthetic; every truth below is arithmetically consistent.
"""
from __future__ import annotations

import csv
import io
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "tests" / "fixtures" / "phase2"
sys.path.insert(0, str(ROOT / "scripts"))
from make_phase1_fixtures import _anonymise, _pdf, _table


def _rows(cols: tuple[str, ...], *rows: tuple) -> list[dict]:
    return [{k: v for k, v in zip(cols, r) if v is not None} for r in rows]


TRUTH: dict[str, dict] = {
    "pos_zreport_a": {"kind": "pos_sales_report", "fields": {
        "store_name": "Harbor Bean Coffee Co.", "report_date": "2026-12-05",
        "report_number": "Z-0412", "terminal_id": "REG-02",
        "gross_sales": "2,486.50", "discounts_total": "-112.40", "refunds_total": "-38.00",
        "net_sales": "2,336.10", "tax_total": "186.89", "total_collected": "2,522.99",
        "transaction_count": "135"},
        "tables": {
            "sales_categories": _rows(("category", "quantity", "amount"),
                                      ("Coffee", "412", "1,240.00"), ("Tea", "98", "312.50"),
                                      ("Pastry", "233", "698.00"), ("Merchandise", "12", "236.00")),
            "payments": _rows(("method", "count", "amount"),
                              ("Cash", "18", "412.35"), ("Card", "96", "1,845.64"),
                              ("Mobile", "21", "265.00")),
        }},
    "pos_daily_sales_b": {"kind": "pos_sales_report", "fields": {
        "store_name": "Summit Outfitters", "report_date": "2026-12-06",
        "gross_sales": "18,940.00", "discounts_total": "640.00", "refunds_total": "315.75",
        "net_sales": "17,984.25", "tax_total": "1,438.74", "total_collected": "19,422.99",
        "transaction_count": "348", "currency": "USD"},
        "tables": {
            "sales_categories": _rows(("category", "quantity", "amount"),
                                      ("Apparel", "214", "9,850.00"),
                                      ("Footwear", "83", "6,120.00"),
                                      ("Accessories", "141", "2,970.00")),
            "payments": _rows(("method", "count", "amount"),
                              ("Cash", "61", "3,120.40"), ("Credit Card", "204", "12,876.59"),
                              ("Debit Card", "77", "2,926.00"), ("Gift Card", "6", "500.00")),
        }},
    "pos_transactions_a": {"kind": "pos_transaction_report", "fields": {
        "store_name": "Northgate Books", "report_date": "2026-12-04",
        "total_sales": "425.93", "total_refunds": "-31.49", "net_total": "394.44",
        "transaction_count": "10"},
        "tables": {"transactions": _rows(
            ("time", "receipt_number", "type", "payment_method", "amount"),
            ("09:14", "R-50211", "Sale", "Card", "42.50"),
            ("09:31", "R-50212", "Sale", "Cash", "12.99"),
            ("10:02", "R-50213", "Sale", "Card", "89.97"),
            ("10:45", "R-50214", "Refund", "Card", "-18.99"),
            ("11:20", "R-50215", "Sale", "Card", "24.00"),
            ("12:05", "R-50216", "Sale", "Mobile", "56.48"),
            ("13:40", "R-50217", "Refund", "Cash", "-12.50"),
            ("14:12", "R-50218", "Sale", "Card", "130.25"),
            ("15:33", "R-50219", "Sale", "Cash", "7.99"),
            ("16:50", "R-50220", "Sale", "Card", "61.75"),
        )}},
    "pos_refunds_a": {"kind": "pos_refund_report", "fields": {
        "store_name": "Lakeview Home & Garden", "report_date": "2026-12-01",
        "total_refunds": "186.45", "refund_count": "5"},
        "tables": {"refunds": _rows(
            ("date", "receipt_number", "item", "reason", "amount"),
            ("2026-12-01", "R-48810", "Wool Scarf", "Damaged", "24.99"),
            ("2026-12-01", "R-48802", "Desk Lamp", "Wrong item", "39.00"),
            ("2026-12-02", "R-48931", "Phone Case", "Changed mind", "14.50"),
            ("2026-12-03", "R-49007", "Hiking Boots", "Wrong size", "89.96"),
            ("2026-12-04", "R-49120", "Water Bottle", "Defective", "18.00"),
        )}},
}


def pos_zreport_a(t: dict, base: Path) -> None:
    f, tb = t["fields"], t["tables"]
    w = 40

    def row(label: str, value: str) -> str:
        return f"{label:<{w - len(value)}}{value}"

    lines = [
        f["store_name"].center(w), "12 Wharf Street, Halifax NS".center(w), "",
        "*** Z REPORT ***".center(w), f"Z #: {f['report_number']}",
        f"Business Date: {f['report_date']}", f"Register: {f['terminal_id']}", "-" * w,
        "SALES BY CATEGORY", *(f"{c['category']:<16}{c['quantity']:>6}{c['amount']:>18}"
                               for c in tb["sales_categories"]),
        "-" * w,
        row("GROSS SALES", f["gross_sales"]), row("DISCOUNTS", f["discounts_total"]),
        row("REFUNDS", f["refunds_total"]), row("NET SALES", f["net_sales"]),
        row("TAX 8%", f["tax_total"]), "-" * w,
        "PAYMENTS", *(f"{p['method']:<16}{p['count']:>6}{p['amount']:>18}" for p in tb["payments"]),
        row("TOTAL COLLECTED", f["total_collected"]),
        row("TRANSACTIONS", f["transaction_count"]), "-" * w,
        "Closed by: Manager 07   22:14".center(w),
    ]
    base.with_suffix(".txt").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


def pos_daily_sales_b(t: dict, base: Path) -> None:
    from openpyxl import Workbook
    f, tb = t["fields"], t["tables"]
    wb = Workbook()
    _anonymise(wb.properties)
    ws = wb.active
    ws.title = "Daily Sales"

    def money(s: str) -> float:
        return float(s.replace(",", ""))

    rows = [
        [f["store_name"]], ["Daily Sales Summary"], ["Sales Date", f["report_date"]],
        ["Currency", f["currency"]], [],
        ["Department", "Units", "Sales"],
        *[[c["category"], int(c["quantity"]), money(c["amount"])] for c in tb["sales_categories"]],
        [],
        ["Gross Sales", money(f["gross_sales"])], ["Discounts", money(f["discounts_total"])],
        ["Returns", money(f["refunds_total"])], ["Net Sales", money(f["net_sales"])],
        ["Sales Tax", money(f["tax_total"])], [],
        ["Tender", "Count", "Amount"],
        *[[p["method"], int(p["count"]), money(p["amount"])] for p in tb["payments"]],
        ["Total Tendered", int(f["transaction_count"]), money(f["total_collected"])],
    ]
    for r in rows:
        ws.append(r)
    for row in ws.iter_rows():
        for c in row:
            if isinstance(c.value, float):
                c.number_format = "#,##0.00"
    wb.save(base.with_suffix(".xlsx"))


def pos_transactions_a(t: dict, base: Path) -> None:
    f = t["fields"]
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow([f"Store: {f['store_name']}"])
    w.writerow([f"Transaction Report {f['report_date']}"])
    w.writerow(["Time", "Receipt", "Type", "Tender", "Amount"])
    for r in t["tables"]["transactions"]:
        w.writerow([r["time"], r["receipt_number"], r["type"], r["payment_method"], r["amount"]])
    w.writerow(["Total Sales", f["total_sales"]])
    w.writerow(["Total Refunds", f["total_refunds"]])
    w.writerow(["Net Total", f["net_total"]])
    w.writerow(["Transactions", f["transaction_count"]])
    base.with_suffix(".csv").write_text(buf.getvalue(), encoding="utf-8", newline="")


def pos_refunds_a(t: dict, base: Path) -> None:
    f = t["fields"]
    r = [(60, 60, f["store_name"], 16), (60, 78, "880 Lakeshore Drive, Madison, WI 53703", 9),
         (400, 60, "REFUND REPORT", 14),
         (400, 80, "Period: 2026-12-01 to 2026-12-04", 9),
         (60, 110, f"Report Date: {f['report_date']}", 10)]
    rows = [[x["date"], x["receipt_number"], x["item"], x["reason"], x["amount"]]
            for x in t["tables"]["refunds"]]
    y = _table(r, 150, [60, 140, 230, 350, 480],
               ["Date", "Orig. Receipt", "Item", "Reason", "Amount"], rows)
    r += [(330, y, "Refunds:", 11), (480, y, f["refund_count"], 11),
          (330, y + 18, "Total Refunded:", 11), (480, y + 18, f["total_refunds"], 11),
          (60, y + 50, "Approved refunds only. Exchanges are not included.", 9)]
    _pdf(base.with_suffix(".pdf"), r)


WRITERS = {
    "pos_zreport_a": pos_zreport_a, "pos_daily_sales_b": pos_daily_sales_b,
    "pos_transactions_a": pos_transactions_a, "pos_refunds_a": pos_refunds_a,
}


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    for name, truth in TRUTH.items():
        WRITERS[name](truth, OUT / name)
        (OUT / f"{name}.expected.json").write_text(
            json.dumps(truth, indent=2) + "\n", encoding="utf-8", newline="\n")
        print(f"  {name}: written")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
