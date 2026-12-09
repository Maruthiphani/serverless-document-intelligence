"""Phase 3 (doc-type expansion) fixtures: bank and credit card statements --
a two-page US bank statement (PDF, debit / credit / balance columns), an
Indian current-account statement (TXT, Cr / Dr balance markers, lakh
grouping, an overdraft), a long credit-union export (XLSX, 130 signed rows,
read in parts), a card statement (PDF, payments marked CR) and a card
activity export (CSV, signed amounts).

Usage (local only; needs requirements-fixtures.txt):
    .venv\\Scripts\\python.exe scripts/make_phase3_fixtures.py

Writes tests/fixtures/phase3/<name>.<ext> and <name>.expected.json. All
banks, people, account numbers and transactions are synthetic; every
balance below is computed, so each truth is arithmetically consistent.
Truth amounts are signed plain numbers ("-350.00"), whatever marker the
document prints ("350.00 Dr").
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
OUT = ROOT / "tests" / "fixtures" / "phase3"
sys.path.insert(0, str(ROOT / "scripts"))
from make_phase1_fixtures import _anonymise

D = Decimal


def fmt(v: Decimal) -> str:
    """-1234.5 -> "-1,234.50"."""
    return f"{v:,.2f}"


def fmt_in(v: Decimal) -> str:
    """Indian grouping, unsigned: 170210 -> "1,70,210.00"."""
    whole, frac = f"{abs(v):.2f}".split(".")
    head, tail = whole[:-3], whole[-3:]
    groups = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    if head:
        groups.insert(0, head)
    return ",".join([*groups, tail]) + "." + frac


def _pdf_pages(path: Path, pages: list[list[tuple[float, float, str, int]]]) -> None:
    """Minimal multi-page text PDF (Helvetica, US Letter); runs = (x, y-from-top, text, size)."""
    def esc(s: str) -> str:
        return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    n = len(pages)
    objs: list[bytes] = [b"<< /Type /Catalog /Pages 2 0 R >>", b""]
    font = 3 + 2 * n
    kids = []
    for runs in pages:
        ops = ["BT"] + [f"/F1 {size} Tf 1 0 0 1 {x:.1f} {792 - y:.1f} Tm ({esc(t)}) Tj"
                        for x, y, t, size in runs] + ["ET"]
        stream = "\n".join(ops).encode("latin-1")
        page_no = len(objs) + 1
        kids.append(f"{page_no} 0 R")
        objs.append(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                    b"/Resources << /Font << /F1 %d 0 R >> >> /Contents %d 0 R >>"
                    % (font, page_no + 1))
        objs.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    objs[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {n} >>".encode()
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for i, body in enumerate(objs, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    path.write_bytes(bytes(out))


def _ledger(opening: Decimal, moves: list[tuple[str, str, str, Decimal]]) -> list[dict]:
    """(date, description, reference, signed amount) -> rows with running balances."""
    bal, rows = opening, []
    for date, desc, ref, amt in moves:
        bal += amt
        rows.append({"date": date, "description": desc, "reference": ref, "amt": amt, "bal": bal})
    return rows


# ---- bank_statement_a: US bank, two pages, debit / credit columns ------------

def _moves_a() -> list[tuple[str, str, str, Decimal]]:
    rng = random.Random(31)
    payees = ["Office Depot", "Comcast Business", "Adobe Systems", "Shell Oil 4471",
              "City Water Utility", "FedEx Shipping", "Staples Store 112", "AT&T Wireless",
              "Uber Business", "Delta Air Lines"]
    payers = ["Client Payment Hollis Inc", "Stripe Transfer", "Client Payment Orion Labs",
              "Mobile Deposit"]
    out = []
    for i in range(34):
        day = f"2026-11-{1 + i * 29 // 34:02d}"
        if i % 5 == 2:
            out.append((day, payers[i % 4], f"DEP{40210 + i}", D(rng.randint(80000, 450000)) / 100))
        else:
            out.append((day, payees[i % 10], f"TRN{88100 + i}", -D(rng.randint(1500, 98000)) / 100))
    return out


def bank_a_truth() -> dict:
    opening = D("12480.55")
    rows = _ledger(opening, _moves_a())
    credits = sum((r["amt"] for r in rows if r["amt"] > 0), D(0))
    debits = -sum((r["amt"] for r in rows if r["amt"] < 0), D(0))
    return {"kind": "bank_statement", "fields": {
        "bank_name": "Riverside Federal Bank", "account_holder": "Maple Leaf Studio LLC",
        "account_number": "****6721", "statement_date": "2026-12-01",
        "period_start": "2026-11-01", "period_end": "2026-11-30",
        "opening_balance": fmt(opening), "total_credits": fmt(credits),
        "total_debits": fmt(debits), "closing_balance": fmt(rows[-1]["bal"]), "currency": "USD"},
        "tables": {"transactions": [
            {"date": r["date"], "description": r["description"], "reference": r["reference"],
             **({"credit": fmt(r["amt"])} if r["amt"] > 0 else {"debit": fmt(-r["amt"])}),
             "balance": fmt(r["bal"])} for r in rows]}}


def bank_statement_a(t: dict, base: Path) -> None:
    f, rows = t["fields"], t["tables"]["transactions"]
    cols = [50, 120, 290, 370, 440, 515]
    head = ["Date", "Description", "Reference", "Debit", "Credit", "Balance"]

    def table(runs: list, y: float, part: list[dict]) -> None:
        runs += [(x, y, h, 9) for x, h in zip(cols, head)]
        for r in part:
            y += 15
            for x, k in zip(cols, ("date", "description", "reference", "debit", "credit",
                                   "balance")):
                if k in r:
                    runs.append((x, y, r[k], 9))

    p1 = [(50, 50, f["bank_name"], 16), (400, 30, "ACCOUNT STATEMENT", 14),
          (50, 68, "400 Market Street, Springfield, IL 62701", 9),
          (50, 100, f"Account Holder: {f['account_holder']}", 10),
          (50, 116, f"Account Number: {f['account_number']}", 10),
          (340, 100, f"Statement Date: {f['statement_date']}", 10),
          (340, 116, f"Statement Period: {f['period_start']} to {f['period_end']}", 10),
          (340, 132, f"Currency: {f['currency']}", 10),
          (50, 160, "Opening Balance", 10), (200, 160, f["opening_balance"], 10),
          (50, 176, "Total Credits", 10), (200, 176, f["total_credits"], 10),
          (50, 192, "Total Debits", 10), (200, 192, f["total_debits"], 10),
          (50, 208, "Closing Balance", 10), (200, 208, f["closing_balance"], 10)]
    table(p1, 240, rows[:20])
    p1.append((470, 760, "Page 1 of 2", 8))
    p2 = [(50, 50, f"{f['bank_name']} - Account {f['account_number']} (continued)", 9)]
    table(p2, 80, rows[20:])
    p2 += [(50, 80 + 15 * (len(rows) - 20) + 40, "Thank you for banking with us.", 9),
           (470, 760, "Page 2 of 2", 8)]
    _pdf_pages(base.with_suffix(".pdf"), [p1, p2])


# ---- bank_statement_b: Indian current account, Cr / Dr markers, overdraft ----

def bank_b_truth() -> dict:
    opening = D("45210.00")
    moves = [
        ("01-Nov-2026", "NEFT IN SHAH ENTERPRISES", "NEFT88120", D("125000.00")),
        ("03-Nov-2026", "RTGS OUT MAHALAXMI STEEL", "RTGS55102", D("-148500.00")),
        ("05-Nov-2026", "UPI ELECTRICITY BOARD", "UPI331870", D("-6420.00")),
        ("08-Nov-2026", "CHQ PAID VENDOR 104522", "CHQ104522", D("-18250.00")),
        ("11-Nov-2026", "NEFT IN PATIL DISTRIBUTORS", "NEFT88311", D("32000.00")),
        ("15-Nov-2026", "GST PAYMENT", "GST77120", D("-41760.50")),
        ("18-Nov-2026", "CASH DEPOSIT BRANCH", "CSH20118", D("50000.00")),
        ("22-Nov-2026", "SALARY TRANSFER BATCH", "SAL11202", D("-38400.00")),
        ("26-Nov-2026", "NEFT IN KULKARNI AND SONS", "NEFT88602", D("61875.25")),
        ("29-Nov-2026", "BANK CHARGES", "CHG00291", D("-354.00")),
    ]
    rows = _ledger(opening, moves)
    credits = sum((r["amt"] for r in rows if r["amt"] > 0), D(0))
    debits = -sum((r["amt"] for r in rows if r["amt"] < 0), D(0))
    assert any(r["bal"] < 0 for r in rows)  # the overdraft the Dr markers exist for
    return {"kind": "bank_statement", "fields": {
        "bank_name": "Sahyadri Co-operative Bank Ltd", "account_holder": "Kavya Traders",
        "account_number": "XXXXXX4417", "period_start": "2026-11-01", "period_end": "2026-11-30",
        "opening_balance": fmt(opening), "total_credits": fmt(credits),
        "total_debits": fmt(debits), "closing_balance": fmt(rows[-1]["bal"]), "currency": "INR"},
        "tables": {"transactions": [
            {"date": r["date"], "description": r["description"], "reference": r["reference"],
             **({"credit": fmt(r["amt"])} if r["amt"] > 0 else {"debit": fmt(-r["amt"])}),
             "balance": fmt(r["bal"])} for r in rows]}}


def bank_statement_b(t: dict, base: Path) -> None:
    f, rows = t["fields"], t["tables"]["transactions"]

    def crdr(s: str) -> str:
        v = D(s.replace(",", ""))
        return f"{fmt_in(v)} {'Cr' if v >= 0 else 'Dr'}"

    def plain(s: str | None) -> str:
        return fmt_in(D(s.replace(",", ""))) if s else ""

    lines = [
        "SAHYADRI CO-OPERATIVE BANK LTD",
        "Shivaji Nagar Branch, Pune 411005",
        "Statement of Account",
        "",
        f"Account Name: {f['account_holder']}",
        f"Account No: {f['account_number']}",
        "Statement Period: 01-Nov-2026 to 30-Nov-2026",
        f"Currency: {f['currency']}",
        f"Opening Balance: {crdr(f['opening_balance'])}",
        "",
        "Date | Narration | Chq/Ref No | Withdrawal | Deposit | Balance",
        *[f"{r['date']} | {r['description']} | {r['reference']} | {plain(r.get('debit'))} | "
          f"{plain(r.get('credit'))} | {crdr(r['balance'])}" for r in rows],
        "",
        f"Total Withdrawals: {plain(f['total_debits'])}",
        f"Total Deposits: {plain(f['total_credits'])}",
        f"Closing Balance: {crdr(f['closing_balance'])}",
        "",
        "This is a computer generated statement and does not require a signature.",
    ]
    base.with_suffix(".txt").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


# ---- bank_statement_long: 130 signed rows, read in parts ---------------------

def bank_long_truth() -> dict:
    rng = random.Random(77)
    opening = D("3120.40")
    moves = []
    for i in range(130):
        day = f"2026-{10 + i // 65:02d}-{1 + (i % 65) * 28 // 65:02d}"
        if i % 7 == 0:
            moves.append((day, f"Payroll Deposit {i // 7 + 1:02d}", "", D(rng.randint(90000, 160000)) / 100))
        else:
            moves.append((day, ["Grocery Mart", "Fuel Stop", "Pharmacy Plus", "Coffee Corner",
                                "Online Retail", "Transit Card"][i % 6], "",
                          -D(rng.randint(250, 14000)) / 100))
    rows = _ledger(opening, moves)
    return {"kind": "bank_statement", "fields": {
        "bank_name": "Coastline Credit Union", "account_number": "****0932",
        "period_start": "2026-10-01", "period_end": "2026-11-28",
        "opening_balance": fmt(opening), "closing_balance": fmt(rows[-1]["bal"]),
        "currency": "USD"},
        "tables": {"transactions": [
            {"date": r["date"], "description": r["description"], "amount": fmt(r["amt"]),
             "balance": fmt(r["bal"])} for r in rows]}}


def bank_statement_long(t: dict, base: Path) -> None:
    from openpyxl import Workbook
    f = t["fields"]
    wb = Workbook()
    _anonymise(wb.properties)
    ws = wb.active
    ws.title = "Transactions"

    def money(s: str) -> float:
        return float(s.replace(",", ""))

    for r in [[f["bank_name"]], ["Account Activity Export"], ["Account", f["account_number"]],
              ["From", f["period_start"]], ["To", f["period_end"]], ["Currency", f["currency"]],
              ["Opening Balance", money(f["opening_balance"])],
              ["Closing Balance", money(f["closing_balance"])], [],
              ["Date", "Description", "Amount", "Balance"],
              *[[x["date"], x["description"], money(x["amount"]), money(x["balance"])]
                for x in t["tables"]["transactions"]]]:
        ws.append(r)
    for row in ws.iter_rows():
        for c in row:
            if isinstance(c.value, float):
                c.number_format = "#,##0.00"
    wb.save(base.with_suffix(".xlsx"))


# ---- card_statement_a: card statement, payments marked CR --------------------

def card_a_truth() -> dict:
    previous = D("1245.60")
    moves = [
        ("2026-10-30", "2026-10-31", "Whole Harvest Market", "7420118", D("86.42")),
        ("2026-11-02", "2026-11-03", "Payment - Thank You", "PMT55810", D("-1000.00")),
        ("2026-11-04", "2026-11-05", "Pinecrest Hardware", "7420377", D("142.19")),
        ("2026-11-07", "2026-11-08", "Skyline Airways", "7420502", D("318.60")),
        ("2026-11-10", "2026-11-11", "Bayside Pharmacy", "7420688", D("23.75")),
        ("2026-11-14", "2026-11-15", "Return - Pinecrest Hardware", "7420911", D("-42.19")),
        ("2026-11-17", "2026-11-18", "Lumen Streaming", "7421044", D("15.99")),
        ("2026-11-20", "2026-11-21", "Harbor Grill", "7421230", D("74.30")),
        ("2026-11-24", "2026-11-25", "Metro Fuel 22", "7421397", D("58.11")),
        ("2026-11-26", "2026-11-26", "Annual Fee", "FEE00112", D("95.00")),
        ("2026-11-28", "2026-11-28", "Interest Charge on Purchases", "INT00281", D("18.42")),
    ]
    amounts = [m[4] for m in moves]
    new = previous + sum(amounts, D(0))
    payments = -sum((a for a in amounts if a < 0), D(0))
    purchases = sum(amounts[i] for i in (0, 2, 3, 4, 6, 7, 8))
    limit = D("5000.00")
    return {"kind": "credit_card_statement", "fields": {
        "issuer_name": "Evergreen Card Services", "cardholder_name": "Priya Raman",
        "card_number": "XXXX XXXX XXXX 4821", "statement_date": "2026-11-28",
        "payment_due_date": "2026-12-23", "previous_balance": fmt(previous),
        "payments_credits": fmt(-payments), "purchases_total": fmt(purchases),
        "fees_total": "95.00", "interest_total": "18.42", "new_balance": fmt(new),
        "minimum_payment": "35.00", "credit_limit": fmt(limit),
        "available_credit": fmt(limit - new)},
        "tables": {"transactions": [
            {"date": d, "posting_date": p, "description": desc, "reference": ref,
             "amount": fmt(a)} for d, p, desc, ref, a in moves]}}


def card_statement_a(t: dict, base: Path) -> None:
    f, rows = t["fields"], t["tables"]["transactions"]

    def cr(s: str) -> str:  # credits print unsigned with a CR marker
        return f"{s.lstrip('-')} CR" if s.startswith("-") else s

    r = [(50, 50, f["issuer_name"], 16), (380, 30, "CREDIT CARD STATEMENT", 13),
         (50, 68, "PO Box 4410, Wilmington, DE 19801", 9),
         (50, 100, f"Cardholder: {f['cardholder_name']}", 10),
         (50, 116, f"Card Number: {f['card_number']}", 10),
         (340, 100, f"Statement Date: {f['statement_date']}", 10),
         (340, 116, f"Payment Due Date: {f['payment_due_date']}", 10)]
    summary = [("Previous Balance", f["previous_balance"]),
               ("Payments and Credits", f["payments_credits"]),
               ("Purchases", f["purchases_total"]), ("Fees Charged", f["fees_total"]),
               ("Interest Charged", f["interest_total"]), ("New Balance", f["new_balance"])]
    y = 150
    for label, v in summary:
        r += [(50, y, label, 10), (220, y, v, 10)]
        y += 16
    r += [(340, 150, "Minimum Payment Due", 10), (490, 150, f["minimum_payment"], 10),
          (340, 166, "Credit Limit", 10), (490, 166, f["credit_limit"], 10),
          (340, 182, "Available Credit", 10), (490, 182, f["available_credit"], 10)]
    y = 270
    cols = [50, 120, 190, 400, 490]
    r += [(x, y, h, 9) for x, h in zip(cols, ["Trans Date", "Post Date", "Description",
                                              "Reference", "Amount"])]
    for row in rows:
        y += 15
        for x, k in zip(cols, ("date", "posting_date", "description", "reference")):
            r.append((x, y, row[k], 9))
        r.append((cols[4], y, cr(row["amount"]), 9))
    r.append((50, y + 40, "Pay at least the minimum payment by the due date to avoid a late fee.", 8))
    _pdf_pages(base.with_suffix(".pdf"), [r])


# ---- card_statement_b: activity export, signed amounts -----------------------

def card_b_truth() -> dict:
    previous = D("2310.00")
    moves = [
        ("2026-10-16", "Payment Received", D("-2310.00")),
        ("2026-10-18", "Northwind Groceries", D("112.48")),
        ("2026-10-21", "Cinema Plaza", D("36.00")),
        ("2026-10-25", "Rail Pass Monthly", D("129.00")),
        ("2026-10-29", "Garden Bistro", D("64.25")),
        ("2026-11-02", "Bookhaven Online", D("27.90")),
        ("2026-11-06", "Foreign Transaction Fee", D("2.85")),
        ("2026-11-09", "Alpine Outfitters", D("188.00")),
        ("2026-11-12", "Northwind Groceries", D("97.14")),
    ]
    amounts = [m[2] for m in moves]
    new = previous + sum(amounts, D(0))
    return {"kind": "credit_card_statement", "fields": {
        "issuer_name": "Northstar Bank Card Services", "card_number": "**** 3390",
        "statement_date": "2026-11-15", "payment_due_date": "2026-12-10",
        "previous_balance": fmt(previous), "payments_credits": "-2,310.00",
        "purchases_total": fmt(sum(amounts[1:6] + amounts[7:], D(0))),
        "fees_total": "2.85", "new_balance": fmt(new), "minimum_payment": "25.00",
        "currency": "USD"},
        "tables": {"transactions": [
            {"date": d, "description": desc, "amount": fmt(a)} for d, desc, a in moves]}}


def card_statement_b(t: dict, base: Path) -> None:
    f = t["fields"]
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    for row in [[f["issuer_name"]], ["Card Activity Statement"],
                ["Card Number", f["card_number"]], ["Statement Date", f["statement_date"]],
                ["Payment Due Date", f["payment_due_date"]], ["Currency", f["currency"]],
                ["Previous Balance", f["previous_balance"]],
                ["Payments", f["payments_credits"]],
                ["Purchases", f["purchases_total"]], ["Fees", f["fees_total"]],
                ["New Balance", f["new_balance"]], ["Minimum Payment", f["minimum_payment"]],
                [], ["Date", "Description", "Amount"],
                *[[x["date"], x["description"], x["amount"]]
                  for x in t["tables"]["transactions"]]]:
        w.writerow(row)
    base.with_suffix(".csv").write_text(buf.getvalue(), encoding="utf-8", newline="\n")


# ---- shared fixes ---------------------------------------------------------------
#
# bank_statement_c (CSV): "Paid out" / "Paid in" columns where every row leaves
# one of them empty -- the layout where a dropped empty cell made a debit
# indistinguishable from a credit. bank_statement_d (PDF): numeric references
# printed right after the date, the layout the card-number masker used to
# run across.

def _debit_credit(rows: list[dict]) -> list[dict]:
    return [{"date": r["date"], **({"reference": r["reference"]} if r["reference"] else {}),
             "description": r["description"],
             **({"credit": fmt(r["amt"])} if r["amt"] > 0 else {"debit": fmt(-r["amt"])}),
             "balance": fmt(r["bal"])} for r in rows]


def bank_c_truth() -> dict:
    opening = D("1820.40")
    rows = _ledger(opening, [
        ("2026-11-02", "Flour Mill Supplies", "", D("-412.75")),
        ("2026-11-03", "Card Takings", "", D("1268.40")),
        ("2026-11-06", "Business Rates", "", D("-310.00")),
        ("2026-11-09", "Card Takings", "", D("1104.95")),
        ("2026-11-12", "Dairy Direct", "", D("-268.30")),
        ("2026-11-16", "Electricity", "", D("-189.62")),
        ("2026-11-20", "Card Takings", "", D("1377.10")),
        ("2026-11-24", "Wages", "", D("-2150.00")),
        ("2026-11-27", "Refund Dairy Direct", "", D("42.00")),
    ])
    credits = sum((r["amt"] for r in rows if r["amt"] > 0), D(0))
    debits = -sum((r["amt"] for r in rows if r["amt"] < 0), D(0))
    return {"kind": "bank_statement", "fields": {
        "bank_name": "Harbourside Building Society", "account_holder": "Elm Street Bakery Ltd",
        "account_number": "****4417", "period_start": "2026-11-01", "period_end": "2026-11-30",
        "opening_balance": fmt(opening), "total_debits": fmt(debits),
        "total_credits": fmt(credits), "closing_balance": fmt(rows[-1]["bal"]),
        "currency": "GBP"},
        "tables": {"transactions": _debit_credit(rows)}}


def bank_statement_c(t: dict, base: Path) -> None:
    f = t["fields"]
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    for row in [[f["bank_name"]], ["Current Account Statement"],
                ["Account Name", f["account_holder"]], ["Account Number", f["account_number"]],
                ["From", f["period_start"]], ["To", f["period_end"]], ["Currency", f["currency"]],
                ["Opening Balance", f["opening_balance"]], [],
                ["Date", "Description", "Paid out", "Paid in", "Balance"],
                *[[x["date"], x["description"], x.get("debit", ""), x.get("credit", ""),
                   x["balance"]] for x in t["tables"]["transactions"]],
                [], ["Total paid out", f["total_debits"]], ["Total paid in", f["total_credits"]],
                ["Closing Balance", f["closing_balance"]]]:
        w.writerow(row)
    base.with_suffix(".csv").write_text(buf.getvalue(), encoding="utf-8", newline="\n")


# The reference printed beside each date; one description carries a full card
# number (a refund to a card), which masking must still hide.
CARD_IN_DESCRIPTION = "4532 7781 2290 4821"


def bank_d_truth() -> dict:
    opening = D("2410.00")
    rows = _ledger(opening, [
        ("2026-11-03", "Fuel Station 118", "45002177", D("-54.20")),
        ("2026-11-05", "Client Transfer Ives", "45002310", D("1800.00")),
        ("2026-11-09", f"Refund to card {CARD_IN_DESCRIPTION}", "45002586", D("-129.99")),
        ("2026-11-14", "Office Rent", "45002934", D("-950.00")),
        ("2026-11-21", "Client Transfer Moreau", "45003301", D("640.50")),
        ("2026-11-28", "Bank Fee", "45003617", D("-12.00")),
    ])
    credits = sum((r["amt"] for r in rows if r["amt"] > 0), D(0))
    debits = -sum((r["amt"] for r in rows if r["amt"] < 0), D(0))
    return {"kind": "bank_statement", "fields": {
        "bank_name": "Granite State Savings Bank", "account_holder": "Ives & Moreau LLP",
        "account_number": "****2290", "statement_date": "2026-11-30",
        "opening_balance": fmt(opening), "total_credits": fmt(credits),
        "total_debits": fmt(debits), "closing_balance": fmt(rows[-1]["bal"])},
        "tables": {"transactions": _debit_credit(rows)}}


def bank_statement_d(t: dict, base: Path) -> None:
    f, rows = t["fields"], t["tables"]["transactions"]
    cols = [50, 115, 175, 370, 435, 505]
    r = [(400, 30, "ACCOUNT STATEMENT", 13), (50, 50, f["bank_name"], 16),
         (50, 68, "12 Elm Plaza, Concord, NH 03301", 9),
         (50, 100, f"Account Holder: {f['account_holder']}", 10),
         (50, 116, f"Account Number: {f['account_number']}", 10),
         (340, 100, f"Statement Date: {f['statement_date']}", 10),
         (50, 150, "Opening Balance", 10), (200, 150, f["opening_balance"], 10),
         (50, 166, "Total Credits", 10), (200, 166, f["total_credits"], 10),
         (50, 182, "Total Debits", 10), (200, 182, f["total_debits"], 10),
         (50, 198, "Closing Balance", 10), (200, 198, f["closing_balance"], 10)]
    y = 235
    r += [(x, y, h, 9) for x, h in zip(cols, ["Date", "Ref", "Description", "Debit", "Credit",
                                              "Balance"])]
    for row in rows:
        y += 15
        for x, k in zip(cols, ("date", "reference", "description", "debit", "credit",
                               "balance")):
            if k in row:
                r.append((x, y, row[k], 9))
    _pdf_pages(base.with_suffix(".pdf"), [r])


FIXTURES = {
    "bank_statement_a": (bank_a_truth, bank_statement_a),
    "bank_statement_c": (bank_c_truth, bank_statement_c),
    "bank_statement_d": (bank_d_truth, bank_statement_d),
    "bank_statement_b": (bank_b_truth, bank_statement_b),
    "bank_statement_long": (bank_long_truth, bank_statement_long),
    "card_statement_a": (card_a_truth, card_statement_a),
    "card_statement_b": (card_b_truth, card_statement_b),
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
