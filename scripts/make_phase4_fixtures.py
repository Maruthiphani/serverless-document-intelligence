"""Phase 4 (doc-type expansion) fixtures: financial statements -- a US
balance sheet with a comparative column and parenthesised contra accounts
(PDF), a statement of operations (XLSX), a UK statement of cash flows (CSV,
negatives in parentheses) and a UK service-company profit and loss account
with no gross-profit line (TXT).

Usage (local only; needs requirements-fixtures.txt):
    .venv\\Scripts\\python.exe scripts/make_phase4_fixtures.py

Writes tests/fixtures/phase4/<name>.<ext> and <name>.expected.json. All
companies and figures are synthetic; every subtotal and total below is
computed from its lines, so each truth is arithmetically consistent.
"""
from __future__ import annotations

import csv
import io
import json
import sys
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "tests" / "fixtures" / "phase4"
sys.path.insert(0, str(ROOT / "scripts"))
from make_phase1_fixtures import _anonymise
from make_phase3_fixtures import _pdf_pages

D = Decimal


def fmt(v: Decimal) -> str:
    """Accounting style: 1234 -> "1,234", -1234 -> "(1,234)"."""
    return f"({-v:,})" if v < 0 else f"{v:,}"


def _sec(rows: list[tuple[str, int, int]]) -> tuple[list[dict], Decimal, Decimal]:
    lines = [{"description": d, "amount": fmt(D(a)), "prior_amount": fmt(D(p))} for d, a, p in rows]
    return lines, D(sum(a for _, a, _ in rows)), D(sum(p for _, _, p in rows))


# ---- balance_sheet_a (PDF) ----------------------------------------------------

def balance_sheet_truth() -> dict:
    ca, tca, tca0 = _sec([("Cash and cash equivalents", 18420, 15100),
                          ("Accounts receivable, net", 24310, 21880),
                          ("Inventories", 16950, 17420), ("Prepaid expenses", 2120, 1980)])
    nca, tnca, tnca0 = _sec([("Property, plant and equipment", 72400, 68900),
                             ("Accumulated depreciation", -21650, -18200),
                             ("Intangible assets", 9300, 10100),
                             ("Deferred tax assets", 1450, 1320)])
    cl, tcl, tcl0 = _sec([("Accounts payable", 14280, 13120), ("Accrued liabilities", 6940, 6310),
                          ("Short-term borrowings", 5000, 6500),
                          ("Income taxes payable", 1880, 1490)])
    ncl, tncl, tncl0 = _sec([("Long-term debt", 32500, 35000), ("Lease liabilities", 6200, 6800),
                             ("Deferred tax liabilities", 2700, 2410)])
    tl, tl0 = tcl + tncl, tcl0 + tncl0
    ta, ta0 = tca + tnca, tca0 + tnca0
    eq_rows = [("Common stock", 10000, 10000), ("Additional paid-in capital", 14200, 13800),
               ("Retained earnings", 0, 0), ("Treasury stock", -3000, -2000)]
    # retained earnings balances the sheet (assets = liabilities + equity)
    other, other0 = sum(a for _, a, _ in eq_rows), sum(p for _, _, p in eq_rows)
    eq_rows[2] = ("Retained earnings", int(ta - tl - other), int(ta0 - tl0 - other0))
    eq, te, te0 = _sec(eq_rows)
    assert ta == tl + te and ta0 == tl0 + te0
    return {"kind": "balance_sheet", "fields": {
        "company_name": "Northwind Components Inc.", "statement_date": "2026-12-31",
        "total_current_assets": fmt(tca), "total_non_current_assets": fmt(tnca),
        "total_assets": fmt(ta), "total_current_liabilities": fmt(tcl),
        "total_non_current_liabilities": fmt(tncl), "total_liabilities": fmt(tl),
        "total_equity": fmt(te), "total_liabilities_and_equity": fmt(tl + te)},
        "tables": {"current_assets": ca, "non_current_assets": nca, "current_liabilities": cl,
                   "non_current_liabilities": ncl, "equity": eq},
        "_prior": {"total_current_assets": fmt(tca0), "total_non_current_assets": fmt(tnca0),
                   "total_assets": fmt(ta0), "total_current_liabilities": fmt(tcl0),
                   "total_non_current_liabilities": fmt(tncl0), "total_liabilities": fmt(tl0),
                   "total_equity": fmt(te0), "total_liabilities_and_equity": fmt(tl0 + te0)}}


def balance_sheet_a(t: dict, base: Path) -> None:
    f, tb, pr = t["fields"], t["tables"], t.pop("_prior")
    r = [(60, 40, f["company_name"], 16), (60, 60, "Consolidated Balance Sheet", 12),
         (60, 76, "As at December 31, 2026", 10), (60, 92, "(In thousands of US dollars)", 9),
         (400, 120, "2026", 10), (480, 120, "2025", 10)]
    y = 120

    def line(text: str, cur: str = "", prior: str = "", x: int = 60, size: int = 10) -> None:
        nonlocal y
        y += 15
        r.append((x, y, text, size))
        if cur:
            r.extend([(400, y, cur, size), (480, y, prior, size)])

    def section(title: str, rows: list[dict], total_label: str, key: str) -> None:
        line(title)
        for row in rows:
            line(row["description"], row["amount"], row["prior_amount"], x=72)
        line(total_label, f[key], pr[key])

    line("ASSETS")
    section("Current assets", tb["current_assets"], "Total current assets", "total_current_assets")
    section("Non-current assets", tb["non_current_assets"], "Total non-current assets",
            "total_non_current_assets")
    line("Total assets", f["total_assets"], pr["total_assets"])
    y += 10
    line("LIABILITIES AND EQUITY")
    section("Current liabilities", tb["current_liabilities"], "Total current liabilities",
            "total_current_liabilities")
    section("Non-current liabilities", tb["non_current_liabilities"],
            "Total non-current liabilities", "total_non_current_liabilities")
    line("Total liabilities", f["total_liabilities"], pr["total_liabilities"])
    section("Equity", tb["equity"], "Total equity", "total_equity")
    line("Total liabilities and equity", f["total_liabilities_and_equity"],
         pr["total_liabilities_and_equity"])
    line("The accompanying notes are an integral part of these financial statements.", size=8)
    _pdf_pages(base.with_suffix(".pdf"), [r])


# ---- income_statement_a (XLSX) ------------------------------------------------

_IS_A = {
    "revenue_lines": [("Product revenue", 148200, 139750), ("Service revenue", 36450, 31200)],
    "cost_of_sales": (112300, 105400),
    "operating_expenses": [("Research and development", 14800, 13900),
                           ("Selling, general and administrative", 27950, 26300),
                           ("Depreciation and amortization", 6400, 6050)],
    "other_income": (640, 410), "interest_expense": (-2150, -2480), "income_tax": (4770, 3900),
}


def income_statement_a_truth() -> dict:
    d = _IS_A
    rev, revenue, _ = _sec(d["revenue_lines"])
    opex, total_opex, _ = _sec(d["operating_expenses"])
    gross = revenue - d["cost_of_sales"][0]
    op_income = gross - total_opex
    pbt = op_income + d["other_income"][0] + d["interest_expense"][0]
    return {"kind": "income_statement", "fields": {
        "company_name": "Northwind Components Inc.", "period_end": "2026-12-31",
        "revenue": fmt(revenue), "cost_of_sales": fmt(D(d["cost_of_sales"][0])),
        "gross_profit": fmt(gross), "total_operating_expenses": fmt(total_opex),
        "operating_income": fmt(op_income), "other_income": fmt(D(d["other_income"][0])),
        "interest_expense": fmt(D(d["interest_expense"][0])), "income_before_tax": fmt(pbt),
        "income_tax": fmt(D(d["income_tax"][0])), "net_income": fmt(pbt - d["income_tax"][0])},
        "tables": {"revenue_lines": rev, "operating_expenses": opex}}


def income_statement_a(t: dict, base: Path) -> None:
    from openpyxl import Workbook
    d = _IS_A
    f = t["fields"]
    wb = Workbook()
    _anonymise(wb.properties)
    ws = wb.active
    ws.title = "Operations"
    rev0 = sum(p for _, _, p in d["revenue_lines"])
    opex0 = sum(p for _, _, p in d["operating_expenses"])
    gross0 = rev0 - d["cost_of_sales"][1]
    op0 = gross0 - opex0
    pbt0 = op0 + d["other_income"][1] + d["interest_expense"][1]

    def n(s: str) -> int:
        return int(s.replace(",", "").replace("(", "-").replace(")", ""))

    rows = [[f["company_name"]], ["Consolidated Statement of Operations"],
            ["For the year ended December 31, 2026"], ["(In thousands of US dollars)"], [],
            ["", 2026, 2025], ["Revenue"],
            *[[x, a, p] for x, a, p in d["revenue_lines"]],
            ["Total revenue", n(f["revenue"]), rev0],
            ["Cost of sales", n(f["cost_of_sales"]), d["cost_of_sales"][1]],
            ["Gross profit", n(f["gross_profit"]), gross0], ["Operating expenses"],
            *[[x, a, p] for x, a, p in d["operating_expenses"]],
            ["Total operating expenses", n(f["total_operating_expenses"]), opex0],
            ["Operating income", n(f["operating_income"]), op0],
            ["Other income", n(f["other_income"]), d["other_income"][1]],
            ["Interest expense", n(f["interest_expense"]), d["interest_expense"][1]],
            ["Income before income taxes", n(f["income_before_tax"]), pbt0],
            ["Income tax expense", n(f["income_tax"]), d["income_tax"][1]],
            ["Net income", n(f["net_income"]), pbt0 - d["income_tax"][1]]]
    for row in rows:
        ws.append(row)
    for row in ws.iter_rows(min_row=7):
        for c in row:
            if isinstance(c.value, int):
                c.number_format = "#,##0;(#,##0)"
    wb.save(base.with_suffix(".xlsx"))


# ---- cash_flow_a (CSV) ----------------------------------------------------------

def cash_flow_truth() -> dict:
    op, cfo, _ = _sec([("Profit for the year", 12480, 10950), ("Depreciation", 5320, 5010),
                       ("Increase in trade receivables", -2140, -1310),
                       ("Decrease in inventories", 860, -420),
                       ("Increase in trade payables", 1470, 990),
                       ("Income taxes paid", -3110, -2760)])
    inv, cfi, _ = _sec([("Purchase of property, plant and equipment", -9650, -7200),
                        ("Proceeds from sale of equipment", 420, 150),
                        ("Purchase of intangible assets", -1100, -800)])
    fin, cff, _ = _sec([("Repayment of borrowings", -4000, -3000),
                        ("Dividends paid", -2500, -2200),
                        ("Proceeds from issue of shares", 1800, 0)])
    fx = D(-150)
    change = cfo + cfi + cff + fx
    begin = D(8940)
    return {"kind": "cash_flow_statement", "fields": {
        "company_name": "Halcyon Foods plc", "period_end": "2026-12-31",
        "net_cash_operating": fmt(cfo), "net_cash_investing": fmt(cfi),
        "net_cash_financing": fmt(cff), "fx_effect": fmt(fx),
        "net_change_in_cash": fmt(change), "cash_beginning": fmt(begin),
        "cash_end": fmt(begin + change)},
        "tables": {"operating_activities": op, "investing_activities": inv,
                   "financing_activities": fin}}


def cash_flow_a(t: dict, base: Path) -> None:
    f, tb = t["fields"], t["tables"]

    def sec(title: str, rows: list[dict], total: str, key: str) -> list[list[str]]:
        return [[title], *[[x["description"], x["amount"], x["prior_amount"]] for x in rows],
                [total, f[key], ""]]

    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    for row in [[f["company_name"]], ["Consolidated Statement of Cash Flows"],
                ["For the year ended 31 December 2026"], ["(Amounts in pounds sterling)"], [],
                ["", "2026", "2025"],
                *sec("Cash flows from operating activities", tb["operating_activities"],
                     "Net cash from operating activities", "net_cash_operating"),
                *sec("Cash flows from investing activities", tb["investing_activities"],
                     "Net cash used in investing activities", "net_cash_investing"),
                *sec("Cash flows from financing activities", tb["financing_activities"],
                     "Net cash used in financing activities", "net_cash_financing"),
                ["Effect of exchange rate changes", f["fx_effect"], ""],
                ["Net decrease in cash and cash equivalents", f["net_change_in_cash"], ""],
                ["Cash and cash equivalents at beginning of year", f["cash_beginning"], ""],
                ["Cash and cash equivalents at end of year", f["cash_end"], ""]]:
        w.writerow(row)
    base.with_suffix(".csv").write_text(buf.getvalue(), encoding="utf-8", newline="\n")


# ---- income_statement_b (TXT): service company, no gross profit ----------------

def income_statement_b_truth() -> dict:
    opex, total, _ = _sec([("Staff costs", 251400, 0), ("Premises costs", 38900, 0),
                           ("Travel and subsistence", 12650, 0), ("Professional fees", 18300, 0),
                           ("Depreciation", 9750, 0)])
    for row in opex:
        row.pop("prior_amount")  # single-year accounts
    turnover = D(486200)
    op = turnover - total
    pbt = op - 4200
    tax = D(28690)
    return {"kind": "income_statement", "fields": {
        "company_name": "Brightwater Consulting Ltd", "period_end": "2026-03-31",
        "revenue": fmt(turnover), "total_operating_expenses": fmt(total),
        "operating_income": fmt(op), "interest_expense": "4,200",
        "income_before_tax": fmt(pbt), "income_tax": fmt(tax), "net_income": fmt(pbt - tax)},
        "tables": {"operating_expenses": opex}}


def income_statement_b(t: dict, base: Path) -> None:
    f = t["fields"]

    def row(label: str, value: str, indent: int = 0) -> str:
        return f"{' ' * indent}{label:<44}{value:>12}"

    lines = [f["company_name"], "Profit and Loss Account", "For the year ended 31 March 2026",
             "(Amounts in pounds sterling)", "", row("Turnover", f["revenue"]), "",
             "Administrative expenses",
             *[row(x["description"], x["amount"], 2) for x in t["tables"]["operating_expenses"]],
             row("Total administrative expenses", f["total_operating_expenses"]), "",
             row("Operating profit", f["operating_income"]),
             row("Interest payable", f["interest_expense"]),
             row("Profit before tax", f["income_before_tax"]),
             row("Taxation", f["income_tax"]),
             row("Profit for the year", f["net_income"]), "",
             "The company's turnover arises wholly within the United Kingdom."]
    base.with_suffix(".txt").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


# ---- shared fix: signed tax charges and credits ---------------------------------
#
# income_statement_c (PDF): a loss-making company, expenses printed positive,
# so its income tax BENEFIT is printed "(1,640)" and reduces the net loss.
# income_statement_d (TXT): every expense printed in parentheses, so the tax
# CHARGE is the parenthesised "(1,400)".

def income_statement_c_truth() -> dict:
    opex, total, _ = _sec([("Research and development", 9840, 0), ("Sales and marketing", 5210, 0),
                           ("General and administrative", 3150, 0)])
    for row in opex:
        row.pop("prior_amount")
    revenue, cogs = D(18450), D(7920)
    gross = revenue - cogs
    op = gross - total
    pbt = op + 260 - 410
    tax = D(-1640)  # benefit
    return {"kind": "income_statement", "fields": {
        "company_name": "Lumen Analytics Inc.", "period_end": "2026-12-31",
        "revenue": fmt(revenue), "cost_of_sales": fmt(cogs), "gross_profit": fmt(gross),
        "total_operating_expenses": fmt(total), "operating_income": fmt(op),
        "other_income": "260", "interest_expense": "410", "income_before_tax": fmt(pbt),
        "income_tax": fmt(tax), "net_income": fmt(pbt - tax)},
        "tables": {"operating_expenses": opex}}


def income_statement_c(t: dict, base: Path) -> None:
    f = t["fields"]
    r = [(60, 40, f["company_name"], 16), (60, 60, "Consolidated Statement of Operations", 12),
         (60, 76, "For the year ended December 31, 2026", 10),
         (60, 92, "(In thousands of US dollars)", 9)]
    y = 110

    def line(text: str, value: str = "", x: int = 60) -> None:
        nonlocal y
        y += 16
        r.append((x, y, text, 10))
        if value:
            r.append((420, y, value, 10))

    line("Revenue", f["revenue"])
    line("Cost of revenue", f["cost_of_sales"])
    line("Gross profit", f["gross_profit"])
    line("Operating expenses")
    for row in t["tables"]["operating_expenses"]:
        line(row["description"], row["amount"], x=72)
    line("Total operating expenses", f["total_operating_expenses"])
    line("Operating loss", f["operating_income"])
    line("Other income", f["other_income"])
    line("Interest expense", f["interest_expense"])
    line("Loss before income taxes", f["income_before_tax"])
    line("Income tax benefit", f["income_tax"])
    line("Net loss", f["net_income"])
    _pdf_pages(base.with_suffix(".pdf"), [r])


def income_statement_d_truth() -> dict:
    opex, total, _ = _sec([("Distribution costs", -5900, 0), ("Administrative expenses", -8400, 0)])
    for row in opex:
        row.pop("prior_amount")
    revenue, cogs = D(52000), D(-31200)
    gross = revenue + cogs
    op = gross + total
    pbt = op - 900
    tax = D(-1400)  # charge, in parentheses like every expense here
    return {"kind": "income_statement", "fields": {
        "company_name": "Calder & Finch Ltd", "period_end": "2026-06-30",
        "revenue": fmt(revenue), "cost_of_sales": fmt(cogs), "gross_profit": fmt(gross),
        "total_operating_expenses": fmt(total), "operating_income": fmt(op),
        "interest_expense": "(900)", "income_before_tax": fmt(pbt), "income_tax": fmt(tax),
        "net_income": fmt(pbt + tax)},
        "tables": {"operating_expenses": opex}}


def income_statement_d(t: dict, base: Path) -> None:
    f = t["fields"]

    def row(label: str, value: str, indent: int = 0) -> str:
        return f"{' ' * indent}{label:<44}{value:>12}"

    lines = [f["company_name"], "Income Statement", "For the year ended 30 June 2026",
             "(Amounts in pounds sterling)", "", row("Revenue", f["revenue"]),
             row("Cost of sales", f["cost_of_sales"]), row("Gross profit", f["gross_profit"]),
             "",
             *[row(x["description"], x["amount"], 2) for x in t["tables"]["operating_expenses"]],
             row("Total operating expenses", f["total_operating_expenses"]),
             row("Operating profit", f["operating_income"]),
             row("Finance costs", f["interest_expense"]),
             row("Profit before tax", f["income_before_tax"]),
             row("Income tax", f["income_tax"]),
             row("Profit for the year", f["net_income"]), ""]
    base.with_suffix(".txt").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


FIXTURES = {
    "income_statement_c": (income_statement_c_truth, income_statement_c),
    "income_statement_d": (income_statement_d_truth, income_statement_d),
    "balance_sheet_a": (balance_sheet_truth, balance_sheet_a),
    "income_statement_a": (income_statement_a_truth, income_statement_a),
    "cash_flow_a": (cash_flow_truth, cash_flow_a),
    "income_statement_b": (income_statement_b_truth, income_statement_b),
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
