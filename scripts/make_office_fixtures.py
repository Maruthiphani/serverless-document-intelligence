"""Generate office / text / email E2E fixtures from the invoice ground truth.

Usage (Windows, from the repo root):
    .venv\\Scripts\\python.exe -m pip install -r requirements-fixtures.txt
    .venv\\Scripts\\python.exe scripts/make_office_fixtures.py   (Word/Excel steps take ~1 min)

Source of truth is ``tests/fixtures/<name>.expected.json`` (written by hand from
the original PDFs, never from extraction output). For each invoice it writes,
next to the sidecar:

    <name>.docx  python-docx (paragraphs + line-item and totals tables)
    <name>.xlsx  openpyxl with live formulas, recalculated and re-saved by Excel
                 so the file carries Excel's cached values
    <name>.pptx  python-pptx (two slides: header + line-item table, totals)
    <name>.csv   UTF-8 key/value block + line-item table
    <name>.txt   plain-text invoice
    <name>.html  HTML invoice with tables
    <name>.eml   RFC 5322 email, cover note + <name>.pdf attachment
    <name>.doc   Word 97-2003, saved by Microsoft Word from <name>.docx
    <name>.xls   Excel 97-2003, saved by Microsoft Excel from <name>.xlsx
    <name>.msg   Outlook message ([MS-OXMSG] written directly), cover note +
                 <name>.docx attachment

and ``tests/fixtures/security/encrypted.docx`` / ``encrypted.xls`` (password
protected by Word / Excel). Author metadata is set to ``praj-fixtures`` and Office's
``RemoveDocumentInformation`` strips personal data. The .doc/.xls/encrypted files need Microsoft
Office on Windows (driven through PowerShell COM); without it those steps are
skipped with a message and the committed copies are kept.

All formats share ``<name>.expected.json``: test-e2e.ps1 finds the sidecar with
ChangeExtension, so no per-format copy is needed.
"""

from __future__ import annotations

import csv
import io
import json
import shutil
import struct
import subprocess  # nosec B404 -- dev-only: drives local Office through PowerShell COM
import sys
from datetime import UTC, date, datetime
from decimal import Decimal
from email.message import EmailMessage
from email.policy import SMTP
from html import escape
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
NAMES = ("e2e_invoice_a", "e2e_invoice_b")
CONTACT = {
    "e2e_invoice_a": ("billing@acme-widgets.example", "accounts@beta-corp.example"),
    "e2e_invoice_b": ("ar@globex-fab.example", "payables@delta-industries.example"),
}


def load_truth(name: str) -> dict:
    t = json.loads((FIXTURES / f"{name}.expected.json").read_text(encoding="utf-8-sig"))
    f = t["fields"]
    street, city = f["vendor_address"].split(", ", 1)
    rate = (Decimal(f["tax_amount"]) / Decimal(f["subtotal"]) * 100).quantize(Decimal("0.01"))
    return {**f, "street": street, "city": city, "tax_rate": f"{rate}%", "items": t["line_items"]}


def money(v: str) -> str:
    return f"${Decimal(v):,.2f}"


def text_lines(t: dict) -> list[str]:
    """The invoice as printed lines (same labels as the PDF fixtures)."""
    rows = [f"{i['description']} | {i['quantity']} | {money(i['unit_price'])} | {money(i['amount'])}" for i in t["items"]]
    return [
        "INVOICE",
        t["vendor_name"],
        t["street"],
        t["city"],
        "",
        f"Invoice #: {t['invoice_number']}",
        f"Date: {t['invoice_date']}",
        f"Due Date: {t['due_date']}",
        "",
        f"Bill To: {t['customer_name']}",
        "",
        "Description | Qty | Unit Price | Amount",
        *rows,
        "",
        f"Subtotal: {money(t['subtotal'])}",
        f"Tax ({t['tax_rate']}): {money(t['tax_amount'])}",
        f"Total Due: {money(t['total_amount'])}",
    ]


def cover_note(t: dict) -> str:
    return (
        f"Hello {t['customer_name']},\n\n"
        f"Please find attached invoice {t['invoice_number']} dated {t['invoice_date']}.\n"
        f"Payment is due by {t['due_date']}.\n\n"
        f"Regards,\n{t['vendor_name']} Billing\n"
    )


def _anonymise(props: object) -> None:
    """Fixtures are committed: never embed the generating user's name."""
    for attr in ("author", "creator", "last_modified_by", "lastModifiedBy"):
        if hasattr(props, attr):
            setattr(props, attr, "praj-fixtures")


# ---------------------------------------------------------------- formats


def write_txt(t: dict, out: Path) -> None:
    out.write_text("\n".join(text_lines(t)) + "\n", encoding="utf-8", newline="\n")


def write_csv(t: dict, out: Path) -> None:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerows([
        ["Field", "Value"],
        ["Vendor", t["vendor_name"]],
        ["Vendor Address", t["vendor_address"]],
        ["Invoice #", t["invoice_number"]],
        ["Date", t["invoice_date"]],
        ["Due Date", t["due_date"]],
        ["Bill To", t["customer_name"]],
        [],
        ["Description", "Qty", "Unit Price", "Amount"],
        *[[i["description"], i["quantity"], i["unit_price"], i["amount"]] for i in t["items"]],
        [],
        ["Subtotal", t["subtotal"]],
        [f"Tax ({t['tax_rate']})", t["tax_amount"]],
        ["Total Due", t["total_amount"]],
    ])
    out.write_text(buf.getvalue(), encoding="utf-8", newline="")


def write_html(t: dict, out: Path) -> None:
    e = escape
    rows = "\n".join(
        f"      <tr><td>{e(i['description'])}</td><td>{i['quantity']}</td>"
        f"<td>{money(i['unit_price'])}</td><td>{money(i['amount'])}</td></tr>"
        for i in t["items"]
    )
    out.write_text(f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Invoice {e(t['invoice_number'])}</title>
  <style>body {{ font-family: sans-serif; }} td {{ padding: 4px 12px; }}</style>
</head>
<body>
  <h1>INVOICE</h1>
  <p><strong>{e(t['vendor_name'])}</strong><br>{e(t['street'])}<br>{e(t['city'])}</p>
  <p>Invoice #: {e(t['invoice_number'])}<br>Date: {t['invoice_date']}<br>Due Date: {t['due_date']}</p>
  <p>Bill To: {e(t['customer_name'])}</p>
  <table>
    <thead><tr><th>Description</th><th>Qty</th><th>Unit Price</th><th>Amount</th></tr></thead>
    <tbody>
{rows}
    </tbody>
  </table>
  <table>
    <tr><td>Subtotal:</td><td>{money(t['subtotal'])}</td></tr>
    <tr><td>Tax ({t['tax_rate']}):</td><td>{money(t['tax_amount'])}</td></tr>
    <tr><td>Total Due:</td><td>{money(t['total_amount'])}</td></tr>
  </table>
</body>
</html>
""", encoding="utf-8", newline="\n")


def write_docx(t: dict, out: Path) -> None:
    import docx

    d = docx.Document()
    d.add_heading("INVOICE", level=1)
    d.add_paragraph(t["vendor_name"]).runs[0].bold = True
    d.add_paragraph(t["street"])
    d.add_paragraph(t["city"])
    d.add_paragraph(f"Invoice #: {t['invoice_number']}")
    d.add_paragraph(f"Date: {t['invoice_date']}")
    d.add_paragraph(f"Due Date: {t['due_date']}")
    d.add_paragraph(f"Bill To: {t['customer_name']}")
    items = d.add_table(rows=1, cols=4)
    items.style = "Table Grid"
    for cell, h in zip(items.rows[0].cells, ("Description", "Qty", "Unit Price", "Amount"), strict=True):
        cell.text = h
    for i in t["items"]:
        r = items.add_row().cells
        r[0].text, r[1].text = i["description"], i["quantity"]
        r[2].text, r[3].text = money(i["unit_price"]), money(i["amount"])
    d.add_paragraph("")
    totals = d.add_table(rows=0, cols=2)
    for label, v in (("Subtotal:", t["subtotal"]), (f"Tax ({t['tax_rate']}):", t["tax_amount"]),
                     ("Total Due:", t["total_amount"])):
        r = totals.add_row().cells
        r[0].text, r[1].text = label, money(v)
    _anonymise(d.core_properties)
    d.save(out)


def write_xlsx(t: dict, out: Path) -> None:
    """Formulas for amounts and totals; Excel (if present) fills cached values."""
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "Invoice"
    cur = '"$"#,##0.00'
    ws["A1"] = "INVOICE"
    ws["A2"], ws["A3"], ws["A4"] = t["vendor_name"], t["street"], t["city"]
    meta = (("Invoice #:", t["invoice_number"]), ("Date:", date.fromisoformat(t["invoice_date"])),
            ("Due Date:", date.fromisoformat(t["due_date"])))
    for r, (label, v) in enumerate(meta, start=2):
        ws.cell(r, 4, label)
        c = ws.cell(r, 5, v)
        if isinstance(v, date):
            c.number_format = "yyyy-mm-dd"
    ws["A6"], ws["B6"] = "Bill To:", t["customer_name"]
    for col, h in enumerate(("Description", "Qty", "Unit Price", "Amount"), start=1):
        ws.cell(8, col, h)
    first = 9
    for n, i in enumerate(t["items"]):
        r = first + n
        ws.cell(r, 1, i["description"])
        ws.cell(r, 2, int(i["quantity"]))
        ws.cell(r, 3, float(i["unit_price"])).number_format = cur
        ws.cell(r, 4, f"=B{r}*C{r}").number_format = cur
    last = first + len(t["items"]) - 1
    sub, tax, tot = last + 2, last + 3, last + 4
    rate = Decimal(t["tax_rate"].rstrip("%")) / 100
    ws.cell(sub, 3, "Subtotal:")
    ws.cell(sub, 4, f"=SUM(D{first}:D{last})").number_format = cur
    ws.cell(tax, 3, f"Tax ({t['tax_rate']}):")
    ws.cell(tax, 4, f"=ROUND(D{sub}*{rate},2)").number_format = cur
    ws.cell(tot, 3, "Total Due:")
    ws.cell(tot, 4, f"=D{sub}+D{tax}").number_format = cur
    ws.column_dimensions["A"].width = 26
    _anonymise(wb.properties)
    wb.save(out)


def write_pptx(t: dict, out: Path) -> None:
    from pptx import Presentation
    from pptx.util import Inches, Pt

    p = Presentation()
    blank = p.slide_layouts[6]

    def box(slide, x, y, w, h, lines):
        tf = slide.shapes.add_textbox(Inches(x), Inches(y), Inches(w), Inches(h)).text_frame
        tf.text = lines[0]
        for ln in lines[1:]:
            tf.add_paragraph().text = ln
        for para in tf.paragraphs:
            for run in para.runs:
                run.font.size = Pt(14)

    s1 = p.slides.add_slide(blank)
    box(s1, 0.5, 0.3, 4.5, 1.6, ["INVOICE", t["vendor_name"], t["street"], t["city"]])
    box(s1, 5.2, 0.3, 4.5, 1.6, [f"Invoice #: {t['invoice_number']}", f"Date: {t['invoice_date']}",
                                f"Due Date: {t['due_date']}"])
    box(s1, 0.5, 2.0, 6, 0.5, [f"Bill To: {t['customer_name']}"])
    rows = len(t["items"]) + 1
    tbl = s1.shapes.add_table(rows, 4, Inches(0.5), Inches(2.8), Inches(9), Inches(0.4 * rows)).table
    for c, h in enumerate(("Description", "Qty", "Unit Price", "Amount")):
        tbl.cell(0, c).text = h
    for r, i in enumerate(t["items"], start=1):
        for c, v in enumerate((i["description"], i["quantity"], money(i["unit_price"]), money(i["amount"]))):
            tbl.cell(r, c).text = v
    s2 = p.slides.add_slide(blank)
    box(s2, 0.5, 0.5, 6, 2, ["Summary", f"Subtotal: {money(t['subtotal'])}",
                             f"Tax ({t['tax_rate']}): {money(t['tax_amount'])}",
                             f"Total Due: {money(t['total_amount'])}"])
    _anonymise(p.core_properties)
    p.save(out)


def write_eml(name: str, t: dict, out: Path) -> None:
    sender, to = CONTACT[name]
    m = EmailMessage(policy=SMTP)
    m["From"] = f"{t['vendor_name']} Billing <{sender}>"
    m["To"] = f"{t['customer_name']} Accounts Payable <{to}>"
    m["Subject"] = f"Invoice {t['invoice_number']}"
    m["Date"] = date.fromisoformat(t["invoice_date"]).strftime("%a, %d %b %Y 09:00:00 +0000")
    m["Message-ID"] = f"<{t['invoice_number'].lower()}@fixtures.example>"
    m.set_content(cover_note(t))
    pdf = FIXTURES / f"{name}.pdf"
    m.add_attachment(pdf.read_bytes(), maintype="application", subtype="pdf", filename=pdf.name)
    m.set_boundary(f"=={t['invoice_number']}==")  # fixed so the file is reproducible
    out.write_bytes(m.as_bytes())


# ---------------------------------------------------------------- Outlook .msg
# Outlook COM needs a configured mail profile, so .msg files are written
# directly per [MS-CFB] (compound file v3) and [MS-OXMSG] (message storage).
# tests/unit/test_native_formats.py reads them back with olefile.

_SEC, _MINI, _CUTOFF = 512, 64, 4096
_FREE, _END, _FATSECT = 0xFFFFFFFF, 0xFFFFFFFE, 0xFFFFFFFD


def write_cfb(tree: dict) -> bytes:
    """Serialize ``{name: bytes | dict}`` (dict = storage) as a CFB v3 file."""
    entries: list[dict] = [{"name": "Root Entry", "type": 5, "data": b"", "kids": []}]

    def add(node: dict, parent: int) -> None:
        for name, val in node.items():
            idx = len(entries)
            entries.append({"name": name, "type": 1 if isinstance(val, dict) else 2,
                            "data": b"" if isinstance(val, dict) else val, "kids": []})
            entries[parent]["kids"].append(idx)
            if isinstance(val, dict):
                add(val, idx)

    add(tree, 0)
    for e in entries:
        e.update(left=_FREE, right=_FREE, child=_FREE, start=_END, size=0)

    def bst(ids: list[int]) -> int:  # siblings form a binary search tree
        if not ids:
            return _FREE
        mid = len(ids) // 2
        entries[ids[mid]]["left"] = bst(ids[:mid])
        entries[ids[mid]]["right"] = bst(ids[mid + 1:])
        return ids[mid]

    for e in entries:
        e["child"] = bst(sorted(e["kids"], key=lambda i: (len(entries[i]["name"]), entries[i]["name"].upper())))

    sectors: list[bytes] = []
    fat: list[int] = []

    def alloc(data: bytes) -> int:
        if not data:
            return _END
        start = len(sectors)
        n = -(-len(data) // _SEC)
        for k in range(n):
            sectors.append(data[k * _SEC:(k + 1) * _SEC].ljust(_SEC, b"\0"))
            fat.append(start + k + 1 if k < n - 1 else _END)
        return start

    mini, minifat = bytearray(), []
    for e in entries:
        if e["type"] != 2:
            continue
        e["size"] = len(e["data"])
        if 0 < e["size"] < _CUTOFF:
            e["start"] = len(mini) // _MINI
            n = -(-e["size"] // _MINI)
            minifat += [e["start"] + k + 1 if k < n - 1 else _END for k in range(n)]
            mini += e["data"].ljust(n * _MINI, b"\0")
    entries[0]["start"], entries[0]["size"] = alloc(bytes(mini)), len(mini)
    for e in entries:
        if e["type"] == 2 and e["size"] >= _CUTOFF:
            e["start"] = alloc(e["data"])

    def dirent(e: dict | None) -> bytes:
        if e is None:
            return struct.pack("<64sHBBIII16sIQQIQ", b"", 0, 0, 0, _FREE, _FREE, _FREE, b"", 0, 0, 0, 0, 0)
        name = e["name"].encode("utf-16-le") + b"\0\0"
        return struct.pack("<64sHBBIII16sIQQIQ", name, len(name), e["type"], 1, e["left"], e["right"],
                           e["child"], b"", 0, 0, 0, e["start"], e["size"])

    dir_bytes = b"".join(dirent(e) for e in entries)
    dir_bytes += dirent(None) * ((-len(entries)) % 4)
    dir_start = alloc(dir_bytes)
    mf = struct.pack(f"<{len(minifat)}I", *minifat) if minifat else b""
    mf_start = alloc(mf.ljust(-(-len(mf) // _SEC) * _SEC, b"\xff")) if mf else _END
    nfat = 1
    while nfat * (_SEC // 4) < len(sectors) + nfat:
        nfat += 1
    fat_ids = list(range(len(sectors), len(sectors) + nfat))
    fat += [_FATSECT] * nfat
    fat += [_FREE] * (nfat * (_SEC // 4) - len(fat))
    fat_bytes = struct.pack(f"<{len(fat)}I", *fat)
    difat = fat_ids + [_FREE] * (109 - nfat)
    header = struct.pack(
        "<8s16sHHHHH6sIIIIIIIII109I",
        bytes.fromhex("D0CF11E0A1B11AE1"), b"", 0x3E, 3, 0xFFFE, 9, 6, b"", 0, nfat, dir_start,
        0, _CUTOFF, mf_start, -(-len(mf) // _SEC), _END, 0, *difat,
    )
    return header + b"".join(sectors) + fat_bytes


def _props(header: bytes, fixed: list[tuple[int, int]], variable: dict[int, bytes]) -> bytes:
    """[MS-OXMSG] 2.4: fixed-size values inline; variable ones carry their size."""
    out = bytearray(header)
    for tag, val in fixed:
        out += struct.pack("<IIQ", tag, 6, val)
    for tag, data in variable.items():
        out += struct.pack("<IIII", tag, 6, len(data) + (2 if tag & 0xFFFF == 0x001F else 0), 0)
    return bytes(out)


def _substg(variable: dict[int, bytes]) -> dict[str, bytes]:
    return {f"__substg1.0_{tag:08X}": data for tag, data in variable.items()}


def _u(s: str) -> bytes:
    return s.encode("utf-16-le")


def write_msg(name: str, t: dict, out: Path) -> None:
    sender, to = CONTACT[name]
    att = FIXTURES / f"{name}.docx"
    submit = date.fromisoformat(t["invoice_date"])
    filetime = (int(datetime(submit.year, submit.month, submit.day, 9, tzinfo=UTC).timestamp())
                + 11644473600) * 10_000_000
    msg_var = {
        0x001A001F: _u("IPM.Note"),
        0x0037001F: _u(f"Invoice {t['invoice_number']}"),
        0x1000001F: _u(cover_note(t).replace("\n", "\r\n")),
        0x0C1A001F: _u(f"{t['vendor_name']} Billing"),
        0x0C1F001F: _u(sender),
        0x0E04001F: _u(f"{t['customer_name']} Accounts Payable"),
    }
    recip_var = {0x3001001F: _u(f"{t['customer_name']} Accounts Payable"), 0x3002001F: _u("SMTP"),
                 0x3003001F: _u(to), 0x39FE001F: _u(to)}
    att_var = {0x3701_0102: att.read_bytes(), 0x3707001F: _u(att.name), 0x3704001F: _u("INVOIC~1.DOC"),
               0x3703001F: _u(".docx"),
               0x370E001F: _u("application/vnd.openxmlformats-officedocument.wordprocessingml.document")}
    tree = {
        "__nameid_version1.0": {"__substg1.0_00020102": b"", "__substg1.0_00030102": b"",
                                "__substg1.0_00040102": b""},
        "__recip_version1.0_#00000000": {
            "__properties_version1.0": _props(b"\0" * 8, [(0x0C150003, 1)], recip_var), **_substg(recip_var)},
        "__attach_version1.0_#00000000": {
            "__properties_version1.0": _props(
                b"\0" * 8, [(0x37050003, 1), (0x0E210003, 0), (0x370B0003, 0xFFFFFFFF)], att_var),
            **_substg(att_var)},
        "__properties_version1.0": _props(
            struct.pack("<8sIIII8s", b"", 1, 1, 1, 1, b""),
            [(0x340D0003, 0x00040000), (0x00390040, filetime), (0x0E060040, filetime), (0x0E070003, 0)],
            msg_var),
        **_substg(msg_var),
    }
    out.write_bytes(write_cfb(tree))


# ---------------------------------------------------------------- Office COM


def _powershell(script: str) -> bool:
    ps = shutil.which("powershell")
    if sys.platform != "win32" or ps is None:
        return False
    r = subprocess.run(  # nosec B603 -- fixed executable, script built from repo paths only
        [ps, "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, text=True, timeout=300, check=False,
    )
    if r.returncode != 0:
        print(f"  Office step failed: {r.stderr.strip()[:400]}")
    return r.returncode == 0


def _q(p: Path) -> str:
    return str(p.resolve()).replace("'", "''")


def office_steps(name: str) -> None:
    base = FIXTURES / name
    script = f"""
$ErrorActionPreference = 'Stop'
$w = New-Object -ComObject Word.Application; $w.Visible = $false; $w.DisplayAlerts = 0
try {{ $d = $w.Documents.Open('{_q(base.with_suffix('.docx'))}', $false, $true)
      $d.RemoveDocumentInformation(99); $d.SaveAs2('{_q(base.with_suffix('.doc'))}', 0); $d.Close($false) }} finally {{ $w.Quit() }}
$x = New-Object -ComObject Excel.Application; $x.Visible = $false; $x.DisplayAlerts = $false
try {{ $b = $x.Workbooks.Open('{_q(base.with_suffix('.xlsx'))}'); $x.CalculateFull()
      $b.RemoveDocumentInformation(99); $b.SaveAs('{_q(base.with_suffix('.xls'))}', 56); $b.Close($false)
      $b = $x.Workbooks.Open('{_q(base.with_suffix('.xls'))}')
      $b.RemoveDocumentInformation(99); $b.SaveAs('{_q(base.with_suffix('.xlsx'))}', 51); $b.Close($false) }} finally {{ $x.Quit() }}
"""
    ok = _powershell(script)
    print(f"  {name}: .doc/.xls via Office {'ok' if ok else 'SKIPPED (kept committed copies)'}")


def security_fixtures() -> None:
    sec = FIXTURES / "security"
    sec.mkdir(exist_ok=True)
    src = FIXTURES / "e2e_invoice_a"
    # Test-only password for a deliberately encrypted fixture; not a credential.
    pw = "fixture-only"  # nosec B105
    script = f"""
$ErrorActionPreference = 'Stop'
$w = New-Object -ComObject Word.Application; $w.Visible = $false; $w.DisplayAlerts = 0
try {{ $d = $w.Documents.Open('{_q(src.with_suffix('.docx'))}', $false, $true)
      $d.RemoveDocumentInformation(99); $d.SaveAs2('{_q(sec / 'encrypted.docx')}', 16, $false, '{pw}'); $d.Close($false) }} finally {{ $w.Quit() }}
$x = New-Object -ComObject Excel.Application; $x.Visible = $false; $x.DisplayAlerts = $false
try {{ $b = $x.Workbooks.Open('{_q(src.with_suffix('.xls'))}')
      $b.RemoveDocumentInformation(99); $b.SaveAs('{_q(sec / 'encrypted.xls')}', 56, '{pw}'); $b.Close($false) }} finally {{ $x.Quit() }}
"""
    print(f"  security: encrypted.docx/.xls {'ok' if _powershell(script) else 'SKIPPED'}")


def main() -> int:
    for name in NAMES:
        t = load_truth(name)
        base = FIXTURES / name
        write_txt(t, base.with_suffix(".txt"))
        write_csv(t, base.with_suffix(".csv"))
        write_html(t, base.with_suffix(".html"))
        write_docx(t, base.with_suffix(".docx"))
        write_xlsx(t, base.with_suffix(".xlsx"))
        write_pptx(t, base.with_suffix(".pptx"))
        write_eml(name, t, base.with_suffix(".eml"))
        print(f"  {name}: .txt .csv .html .docx .xlsx .pptx .eml written")
        office_steps(name)
        write_msg(name, t, base.with_suffix(".msg"))
        print(f"  {name}: .msg written")
    security_fixtures()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
