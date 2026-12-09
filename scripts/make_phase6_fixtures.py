"""Phase 6 (payroll) fixtures: a US earnings statement with hours x rate,
overtime, bonus, a YTD-only line, taxes, pre-tax deductions, employer
contributions and current / YTD columns (PDF); a UK monthly payslip whose
"Total deductions" includes PAYE and NI, with a full NI number and bank
details that masking must remove (DOCX); a Canadian bi-weekly pay stub with
a full SIN (TXT); a two-page US payroll register (PDF); a UK payroll summary
with an NI-number column (XLSX); and a weekly US register with masked SSNs and
full deposit-account numbers (CSV).

Usage (local only; needs requirements-fixtures.txt):
    .venv\\Scripts\\python.exe scripts/make_phase6_fixtures.py

Writes tests/fixtures/phase6/<name>.<ext> and <name>.expected.json. All
people, employers, identifiers and figures are synthetic; every total is
computed below. Identifiers that masking removes are not in the truth (the
pipeline never sees them); identifiers printed already masked are.
"""
from __future__ import annotations

import csv
import io
import json
import random
import sys
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "tests" / "fixtures" / "phase6"
sys.path.insert(0, str(ROOT / "scripts"))
from make_phase1_fixtures import _anonymise
from make_phase3_fixtures import _pdf_pages

D = Decimal
CENT = D("0.01")


def r2(v: Decimal) -> Decimal:
    return v.quantize(CENT, rounding=ROUND_HALF_UP)


def money(v: Decimal) -> str:
    return f"{v:,.2f}"


def _lines(rows: list[tuple[str, Decimal, Decimal | None]]) -> list[dict]:
    """(description, current, ytd) -> table rows; a None value is not printed."""
    out = []
    for desc, cur, ytd in rows:
        row = {"description": desc}
        if cur is not None:
            row["amount"] = money(cur)
        if ytd is not None:
            row["ytd_amount"] = money(ytd)
        out.append(row)
    return out


def _sum(rows: list[tuple], i: int) -> Decimal:
    return sum((r[i] for r in rows if r[i] is not None), D(0))


# ---- payslip_a (PDF): US semi-monthly earnings statement -----------------------

def payslip_a_truth() -> dict:
    reg_h, reg_r, ot_h, ot_r = D("88.00"), D("45.50"), D("6.50"), D("68.25")
    earn = [("Regular", reg_h, reg_r, r2(reg_h * reg_r), D("80080.00")),
            ("Overtime", ot_h, ot_r, r2(ot_h * ot_r), D("5323.50")),
            ("Bonus", None, None, D("500.00"), D("2500.00")),
            ("Phone Allowance", None, None, D("50.00"), D("1100.00")),
            ("Holiday Pay", None, None, None, D("1820.00"))]
    gross = sum(e[3] for e in earn if e[3] is not None)
    taxes = [("Federal Income Tax", r2(gross * D("0.14")), D("12486.20")),
             ("Social Security", r2(gross * D("0.062")), D("5521.81")),
             ("Medicare", r2(gross * D("0.0145")), D("1291.39")),
             ("CA State Income Tax", r2(gross * D("0.052")), D("4632.11"))]
    deds = [("401(k)", r2(gross * D("0.06")), D("5343.65")),
            ("Medical Insurance", D("142.50"), D("3135.00")),
            ("Dental Insurance", D("18.75"), D("412.50"))]
    er = [("401(k) Match", r2(gross * D("0.04")), D("3562.43")),
          ("Social Security (Employer)", taxes[1][1], D("5521.81")),
          ("Medicare (Employer)", taxes[2][1], D("1291.39"))]
    t_tax, t_ded = _sum(taxes, 1), _sum(deds, 1)
    y_gross = sum(e[4] for e in earn)
    y_tax, y_ded = _sum(taxes, 2), _sum(deds, 2)
    earnings = []
    for desc, h, rate, cur, ytd in earn:
        row = {"description": desc}
        if h is not None:
            row |= {"hours": f"{h}", "rate": money(rate)}
        if cur is not None:
            row["amount"] = money(cur)
        row["ytd_amount"] = money(ytd)
        earnings.append(row)
    return {"kind": "payslip", "fields": {
        "employer_name": "Brookfield Analytics Inc.", "employee_name": "Jordan A. Mercer",
        "employee_id": "100482", "employee_tax_id": "XXX-XX-4821",
        "department": "Data Engineering", "tax_code": "Single",
        "pay_frequency": "Semi-monthly", "pay_period_start": "2026-11-01",
        "pay_period_end": "2026-11-15", "pay_date": "2026-11-20",
        "gross_pay": money(gross), "total_taxes": money(t_tax),
        "total_deductions": money(t_ded), "net_pay": money(gross - t_tax - t_ded),
        "total_employer_contributions": money(_sum(er, 1)),
        "ytd_gross": money(y_gross), "ytd_taxes": money(y_tax), "ytd_deductions": money(y_ded),
        "ytd_net": money(y_gross - y_tax - y_ded),
        "ytd_employer_contributions": money(_sum(er, 2)),
        "payment_method": "Direct Deposit", "bank_name": "Northshore Credit Union",
        "payment_account": "****6612"},
        "tables": {"earnings": earnings, "taxes": _lines(taxes), "deductions": _lines(deds),
                   "employer_contributions": _lines(er)}}


def payslip_a(t: dict, base: Path) -> None:
    f, tb = t["fields"], t["tables"]
    r = [(40, 40, f["employer_name"], 15), (40, 58, "Earnings Statement", 12)]
    y = 64
    for text in ("Employer EIN: 84-2917765", f"Employee: {f['employee_name']}",
                 f"Employee ID: {f['employee_id']}", f"SSN: {f['employee_tax_id']}",
                 f"Department: {f['department']}", f"Filing Status: {f['tax_code']}",
                 "Pay Period: Nov 1, 2026 to Nov 15, 2026", "Pay Date: Nov 20, 2026",
                 f"Pay Frequency: {f['pay_frequency']}"):
        y += 12
        r.append((40, y, text, 9))

    def table(head: list[tuple[str, int]], rows: list[list[str]]) -> None:
        nonlocal y
        y += 22
        r.extend((x, y, h, 9) for h, x in head)
        for row in rows:
            y += 13
            r.extend((x, y, v, 9) for (_, x), v in zip(head, row, strict=True))

    table([("Earnings", 40), ("Hours", 220), ("Rate", 290), ("Current", 370), ("YTD", 460)],
          [[e["description"], e.get("hours", "-"), e.get("rate", "-"), e.get("amount", "-"),
            e["ytd_amount"]] for e in tb["earnings"]]
          + [["Gross Pay", "-", "-", f["gross_pay"], f["ytd_gross"]]])
    for title, key, total_label, cur, ytd in (
            ("Taxes", "taxes", "Total Taxes", "total_taxes", "ytd_taxes"),
            ("Deductions", "deductions", "Total Deductions", "total_deductions",
             "ytd_deductions")):
        table([(title, 40), ("Current", 370), ("YTD", 460)],
              [[x["description"], x["amount"], x["ytd_amount"]] for x in tb[key]]
              + [[total_label, f[cur], f[ytd]]])
    table([("Net Pay", 40), ("Current", 370), ("YTD", 460)],
          [["Net Pay", f["net_pay"], f["ytd_net"]]])
    table([("Employer Contributions", 40), ("Current", 370), ("YTD", 460)],
          [[x["description"], x["amount"], x["ytd_amount"]] for x in tb["employer_contributions"]]
          + [["Total Employer Contributions", f["total_employer_contributions"],
              f["ytd_employer_contributions"]]])
    y += 10
    for text in (f"Payment Method: {f['payment_method']}", f"Bank: {f['bank_name']}",
                 f"Account: {f['payment_account']}"):
        y += 14
        r.append((40, y, text, 9))
    _pdf_pages(base.with_suffix(".pdf"), [r])


# ---- payslip_b (DOCX): UK monthly; "Total deductions" includes PAYE and NI ------

def payslip_b_truth() -> dict:
    basic, ot_u, ot_r, car = D("3750.00"), D("10"), D("32.45"), D("250.00")
    earnings = [{"description": "Basic Salary", "amount": money(basic)},
                {"description": "Overtime", "hours": "10", "rate": money(ot_r),
                 "amount": money(ot_u * ot_r)},
                {"description": "Car Allowance", "amount": money(car)}]
    gross = basic + ot_u * ot_r + car
    paye, ni = D("644.40"), D("266.96")
    pension, loan = r2(gross * D("0.05")), D("212.00")
    er = [("Employer NI", D("484.37")), ("Employer Pension", r2(gross * D("0.03")))]
    withheld = paye + ni + pension + loan
    return {"kind": "payslip", "fields": {
        "employer_name": "Harrow & Lane Architects Ltd", "employee_name": "Sophie Clarke",
        "employee_id": "0457", "tax_code": "1257L", "pay_period_start": "2026-11-01",
        "pay_period_end": "2026-11-30", "pay_date": "2026-11-28", "currency": "GBP",
        "gross_pay": money(gross), "total_withholdings": money(withheld),
        "net_pay": money(gross - withheld),
        "total_employer_contributions": money(sum(a for _, a in er)),
        "ytd_gross": "34,596.00", "payment_method": "BACS"},
        "tables": {"earnings": earnings,
                   "taxes": _lines([("PAYE Tax", paye, None), ("National Insurance", ni, None)]),
                   "deductions": _lines([("Pension (5%)", pension, None),
                                         ("Student Loan", loan, None)]),
                   "employer_contributions": _lines([(d, a, None) for d, a in er])}}


def payslip_b(t: dict, base: Path) -> None:
    from docx import Document
    f, tb = t["fields"], t["tables"]
    d = Document()
    _anonymise(d.core_properties)
    d.add_heading(f["employer_name"], level=1)
    d.add_heading("Payslip", level=2)
    for line in (f"Employee: {f['employee_name']}", f"Employee No: {f['employee_id']}",
                 "NI Number: QQ 12 34 56 C", f"Tax Code: {f['tax_code']}",
                 "Pay Period: 1 Nov 2026 to 30 Nov 2026", "Pay Date: 28 November 2026",
                 "Currency: GBP"):
        d.add_paragraph(line)

    def table(head: list[str], rows: list[list[str]]) -> None:
        tbl = d.add_table(rows=1, cols=len(head))
        for c, h in zip(tbl.rows[0].cells, head, strict=True):
            c.text = h
        for row in rows:
            for c, v in zip(tbl.add_row().cells, row, strict=True):
                c.text = v

    table(["Payments", "Units", "Rate", "Amount"],
          [[e["description"], e.get("hours", ""), e.get("rate", ""), e["amount"]]
           for e in tb["earnings"]])
    d.add_paragraph(f"Total Payments: {f['gross_pay']}")
    table(["Deductions", "Amount"],
          [[x["description"], x["amount"]] for x in tb["taxes"] + tb["deductions"]])
    d.add_paragraph(f"Total Deductions: {f['total_withholdings']}")
    d.add_paragraph(f"Net Pay: {f['net_pay']}")
    table(["Employer Contributions", "Amount"],
          [[x["description"], x["amount"]] for x in tb["employer_contributions"]])
    d.add_paragraph(f"Total Employer Contributions: {f['total_employer_contributions']}")
    d.add_paragraph(f"Gross Pay to Date: {f['ytd_gross']}")
    d.add_paragraph(f"Paid by {f['payment_method']} to account 41234567, sort code 20-45-77")
    d.save(str(base.with_suffix(".docx")))


# ---- payslip_c (TXT): Canadian bi-weekly pay stub, full SIN ---------------------

def payslip_c_truth() -> dict:
    rate = D("38.50")
    earn = [("Regular", D("80"), rate, D("77000.00")),
            ("Stat Holiday", D("8"), rate, D("2464.00")),
            ("Overtime", D("4"), D("57.75"), D("1617.00"))]
    gross = sum(r2(h * p) for _, h, p, _ in earn)
    taxes = [("Federal Tax", r2(gross * D("0.11")), D("8960.42")),
             ("Ontario Tax", r2(gross * D("0.0505")), D("4113.69")),
             ("CPP", r2(gross * D("0.0595")), D("3867.50")),
             ("EI", r2(gross * D("0.0164")), D("1049.36"))]
    deds = [("RRSP", D("150.00"), D("3450.00")), ("Union Dues", D("42.80"), D("984.40"))]
    er = [("CPP (Employer)", taxes[2][1], D("3867.50")),
          ("EI (Employer)", r2(taxes[3][1] * D("1.4")), D("1469.10"))]
    y_gross = sum(e[3] for e in earn)
    earnings = [{"description": d, "hours": f"{h}", "rate": money(p),
                 "amount": money(r2(h * p)), "ytd_amount": money(y)} for d, h, p, y in earn]
    t_tax, t_ded = _sum(taxes, 1), _sum(deds, 1)
    return {"kind": "payslip", "fields": {
        "employer_name": "Maple Ridge Logistics Ltd", "employee_name": "Daniel Tremblay",
        "employee_id": "MRL-2291", "pay_period_start": "2026-11-09",
        "pay_period_end": "2026-11-22", "pay_date": "2026-11-27", "currency": "CAD",
        "gross_pay": money(gross), "total_taxes": money(t_tax),
        "total_deductions": money(t_ded), "net_pay": money(gross - t_tax - t_ded),
        "total_employer_contributions": money(_sum(er, 1)), "ytd_gross": money(y_gross),
        "ytd_taxes": money(_sum(taxes, 2)), "ytd_deductions": money(_sum(deds, 2)),
        "ytd_net": money(y_gross - _sum(taxes, 2) - _sum(deds, 2))},
        "tables": {"earnings": earnings, "taxes": _lines(taxes), "deductions": _lines(deds),
                   "employer_contributions": _lines(er)}}


def payslip_c(t: dict, base: Path) -> None:
    f, tb = t["fields"], t["tables"]

    def pipe(head: list[str], rows: list[list[str]]) -> list[str]:
        return ["| " + " | ".join(head) + " |", "|" + "---|" * len(head),
                *["| " + " | ".join(r) + " |" for r in rows], ""]

    lines = [f["employer_name"], "PAY STUB", "", f"Employee: {f['employee_name']}",
             f"Employee ID: {f['employee_id']}", "SIN: 046 454 286",
             "Pay Period: 9 Nov 2026 to 22 Nov 2026", "Pay Date: 27 Nov 2026",
             "All amounts in CAD", ""]
    lines += pipe(["Earnings", "Hours", "Rate", "Current", "YTD"],
                  [[e["description"], e["hours"], e["rate"], e["amount"], e["ytd_amount"]]
                   for e in tb["earnings"]])
    lines += pipe(["Statutory Deductions", "Current", "YTD"],
                  [[x["description"], x["amount"], x["ytd_amount"]] for x in tb["taxes"]])
    lines += pipe(["Other Deductions", "Current", "YTD"],
                  [[x["description"], x["amount"], x["ytd_amount"]] for x in tb["deductions"]])
    lines += pipe(["Employer Contributions", "Current", "YTD"],
                  [[x["description"], x["amount"], x["ytd_amount"]]
                   for x in tb["employer_contributions"]])
    lines += pipe(["Summary", "Current", "YTD"],
                  [["Gross Pay", f["gross_pay"], f["ytd_gross"]],
                   ["Total Taxes", f["total_taxes"], f["ytd_taxes"]],
                   ["Total Deductions", f["total_deductions"], f["ytd_deductions"]],
                   ["Net Pay", f["net_pay"], f["ytd_net"]],
                   ["Total Employer Contributions", f["total_employer_contributions"], "-"]])
    base.with_suffix(".txt").write_text("\n".join(lines), encoding="utf-8", newline="\n")


# ---- payroll summaries ------------------------------------------------------------

_FIRST = ["Avery", "Blake", "Casey", "Dana", "Emerson", "Finley", "Gray", "Harper", "Indy",
          "Jamie", "Kendall", "Logan", "Morgan", "Noel", "Oakley", "Parker", "Quinn", "Reese",
          "Sawyer", "Taylor", "Umber", "Val", "Wren", "Yael"]
_LAST = ["Abbott", "Barnes", "Chen", "Duarte", "Ellis", "Fischer", "Garza", "Holt", "Iqbal",
         "Jensen", "Kowalski", "Lindqvist", "Moreau", "Novak", "Okafor", "Patel"]
_DEPTS = ["Engineering", "Operations", "Finance", "Sales", "Support"]


def _register(n: int, seed: int, *, tax_rate: str, ded: tuple[int, int], er_rate: str,
              id_fmt: str) -> list[dict]:
    rnd = random.Random(seed)
    rows = []
    for i in range(n):
        gross = D(rnd.randint(180000, 820000)) / 100
        tax = r2(gross * D(tax_rate) * D(rnd.randint(90, 110)) / 100)
        dd = D(rnd.randint(*ded)) / 100
        rows.append({"employee_id": id_fmt.format(1001 + i),
                     "employee_name": f"{_FIRST[i % len(_FIRST)]} {_LAST[(i * 7) % len(_LAST)]}",
                     "department": _DEPTS[(i * 3) % len(_DEPTS)], "gross_pay": money(gross),
                     "taxes": money(tax), "deductions": money(dd),
                     "net_pay": money(gross - tax - dd),
                     "employer_contributions": money(r2(gross * D(er_rate)))})
    return rows


def _totals(rows: list[dict]) -> dict[str, str]:
    def s(k: str) -> Decimal:
        return sum(D(r[k].replace(",", "")) for r in rows)
    return {"employee_count": str(len(rows)), "total_gross": money(s("gross_pay")),
            "total_taxes": money(s("taxes")), "total_deductions": money(s("deductions")),
            "total_net": money(s("net_pay")),
            "total_employer_contributions": money(s("employer_contributions")),
            "total_employer_cost": money(s("gross_pay") + s("employer_contributions"))}


def payroll_summary_a_truth() -> dict:
    rows = _register(46, 61, tax_rate="0.22", ded=(5000, 60000), er_rate="0.0765",
                     id_fmt="E{}")
    return {"kind": "payroll_summary", "fields": {
        "employer_name": "Cobalt Ridge Manufacturing Inc.", "payroll_number": "PR-2026-22",
        "pay_period_start": "2026-11-01", "pay_period_end": "2026-11-15",
        "pay_date": "2026-11-20", "currency": "USD", **_totals(rows)},
        "tables": {"employees": rows}}


_COLS_PA = [("Emp ID", 30, "employee_id"), ("Employee", 78, "employee_name"),
            ("Department", 180, "department"), ("Gross Pay", 262, "gross_pay"),
            ("Taxes", 330, "taxes"), ("Deductions", 390, "deductions"),
            ("Net Pay", 456, "net_pay"), ("Employer", 520, "employer_contributions")]


def payroll_summary_a(t: dict, base: Path) -> None:
    f, rows = t["fields"], t["tables"]["employees"]
    head = [(30, 40, f["employer_name"], 14), (30, 58, "Payroll Register", 12),
            *[(30, 76 + 12 * i, text, 9) for i, text in enumerate((
                f"Pay Run: {f['payroll_number']}", "Pay Period: Nov 1, 2026 to Nov 15, 2026",
                "Pay Date: Nov 20, 2026", "Currency: USD"))]]
    pages, per_page, y = [], 30, 0
    for p in range(0, len(rows), per_page):
        runs = head[:] if p == 0 else [
            (30, 40, f"{f['employer_name']} - Payroll Register (continued)", 10)]
        y = 140 if p == 0 else 60
        runs.extend((x, y, h, 8) for h, x, _ in _COLS_PA)
        for row in rows[p:p + per_page]:
            y += 14
            runs.extend((x, y, row[k], 8) for _, x, k in _COLS_PA)
        pages.append(runs)
    y += 10
    for label, key in (("Employees paid", "employee_count"), ("Total gross pay", "total_gross"),
                       ("Total employee taxes", "total_taxes"),
                       ("Total deductions", "total_deductions"), ("Total net pay", "total_net"),
                       ("Total employer contributions", "total_employer_contributions"),
                       ("Total employer cost", "total_employer_cost")):
        y += 16
        pages[-1].extend([(300, y, label, 9), (480, y, f[key], 9)])
    _pdf_pages(base.with_suffix(".pdf"), pages)


def payroll_summary_b_truth() -> dict:
    rows = _register(9, 62, tax_rate="0.29", ded=(8000, 30000), er_rate="0.138", id_fmt="{}")
    return {"kind": "payroll_summary", "fields": {
        "employer_name": "Fenwick Hart Ltd", "pay_period_start": "2026-11-01",
        "pay_period_end": "2026-11-30", "pay_date": "2026-11-27", "currency": "GBP",
        **_totals(rows)},
        "tables": {"employees": rows}}


def payroll_summary_b(t: dict, base: Path) -> None:
    from openpyxl import Workbook
    f, rows = t["fields"], t["tables"]["employees"]
    wb = Workbook()
    _anonymise(wb.properties)
    ws = wb.active
    ws.title = "Payroll summary"

    def n(s: str) -> float:
        return float(s.replace(",", ""))

    for row in [[f["employer_name"]], ["Payroll Summary"], ["Pay Date", "27 November 2026"],
                ["Period From", "1 November 2026"], ["Period To", "30 November 2026"],
                ["Currency", "GBP"], [],
                ["Employee No", "Name", "NI Number", "Department", "Gross Pay", "Tax & NI",
                 "Pension", "Net Pay", "Employer Costs"]]:
        ws.append(row)
    for i, r in enumerate(rows):
        ws.append([r["employee_id"], r["employee_name"], f"QQ{123456 + 7 * i}{'ABCD'[i % 4]}",
                   r["department"], n(r["gross_pay"]), n(r["taxes"]), n(r["deductions"]),
                   n(r["net_pay"]), n(r["employer_contributions"])])
        for c in ws[ws.max_row][4:9]:
            c.number_format = "#,##0.00"
    ws.append([])
    for label, key in (("Employees", "employee_count"), ("Total Gross", "total_gross"),
                       ("Total Tax & NI", "total_taxes"), ("Total Pension", "total_deductions"),
                       ("Total Net Pay", "total_net"),
                       ("Total Employer Contributions", "total_employer_contributions"),
                       ("Total Employer Cost", "total_employer_cost")):
        ws.append([label, n(f[key]) if key != "employee_count" else int(f[key])])
        if key != "employee_count":
            ws[ws.max_row][1].number_format = "#,##0.00"
    wb.save(base.with_suffix(".xlsx"))


def payroll_summary_c_truth() -> dict:
    rows = _register(6, 63, tax_rate="0.18", ded=(2000, 9000), er_rate="0.0765", id_fmt="W{}")
    rows = [{"employee_id": r.pop("employee_id"), "employee_name": r.pop("employee_name"),
             "employee_tax_id": f"XXX-XX-{3071 + 113 * i}", **r} for i, r in enumerate(rows)]
    return {"kind": "payroll_summary", "fields": {
        "employer_name": "Sunline Hospitality Group", "payroll_number": "WK-48",
        "pay_period_start": "2026-11-23", "pay_period_end": "2026-11-29",
        "pay_date": "2026-12-04", "currency": "USD", **_totals(rows)},
        "tables": {"employees": rows}}


def payroll_summary_c(t: dict, base: Path) -> None:
    f, rows = t["fields"], t["tables"]["employees"]
    out = [["Weekly Payroll Register"], ["Employer", f["employer_name"]],
           ["Pay Run", f["payroll_number"]], ["Period From", "Nov 23, 2026"],
           ["Period To", "Nov 29, 2026"], ["Pay Date", "Dec 4, 2026"], ["Currency", "USD"], [],
           ["Employee ID", "Employee", "SSN", "Department", "Gross Pay", "Taxes", "Deductions",
            "Net Pay", "Employer Taxes", "Deposit Account"]]
    out += [[r["employee_id"], r["employee_name"], r["employee_tax_id"], r["department"],
             r["gross_pay"], r["taxes"], r["deductions"], r["net_pay"],
             r["employer_contributions"], f"{40871234 + 977 * i}" if i % 2 else "****5531"]
            for i, r in enumerate(rows)]
    out += [[], ["Employees", f["employee_count"]], ["Total Gross Pay", f["total_gross"]],
            ["Total Taxes", f["total_taxes"]], ["Total Deductions", f["total_deductions"]],
            ["Total Net Pay", f["total_net"]],
            ["Total Employer Taxes", f["total_employer_contributions"]],
            ["Total Employer Cost", f["total_employer_cost"]]]
    buf = io.StringIO()
    csv.writer(buf, lineterminator="\n").writerows(out)
    base.with_suffix(".csv").write_text(buf.getvalue(), encoding="utf-8", newline="\n")


FIXTURES = {
    "payslip_a": (payslip_a_truth, payslip_a),
    "payslip_b": (payslip_b_truth, payslip_b),
    "payslip_c": (payslip_c_truth, payslip_c),
    "payroll_summary_a": (payroll_summary_a_truth, payroll_summary_a),
    "payroll_summary_b": (payroll_summary_b_truth, payroll_summary_b),
    "payroll_summary_c": (payroll_summary_c_truth, payroll_summary_c),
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
