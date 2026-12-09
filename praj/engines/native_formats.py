"""Native (non-OCR) parsing of office, text and email formats.

``parse_document(data, mime_type=..., filename=...)`` returns ``(blocks, notes)``.
Blocks have the same shape as the PDF/Textract providers (``{id, page, bbox,
text, kind}`` LINE blocks plus WORD children for label+value lines) and add
``ref``: where the text came from (``Invoice!E2``, ``slide 2``, ``table 1 row 3
col 2``, ``attachment x.pdf > page 1``). ``page`` is the sheet / slide /
attachment ordinal so same-page label checks keep working. ``notes`` records
everything seen but not turned into text (macros, formulas without cached
values, skipped attachments) so nothing is dropped silently.

Content decides the format: magic bytes and container layout are sniffed, and
a binary container that disagrees with the declared type is rejected, never
re-interpreted. The declared type only chooses between text formats (csv, txt,
html, eml), which have no magic. Nothing embedded is executed or fetched:
macros, external links, scripts and remote images are ignored.
"""

from __future__ import annotations

import base64
import codecs
import csv
import io
import posixpath
import quopri
import re
import struct
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from email import message_from_bytes, policy
from email.message import EmailMessage
from html.parser import HTMLParser
from pathlib import PurePosixPath
from typing import Any
from xml.etree import ElementTree as ET  # types / ParseError only; parsing uses defusedxml

from defusedxml import DefusedXmlException
from defusedxml import ElementTree as DefusedET

from ..errors import ParseFailed
from .normalize import normalize_currency, normalize_date, normalize_money
from .parsing import Block, PdfPlumberProvider, _needs_words, _word_blocks

MAX_SOURCE_BYTES = 25 * 1024 * 1024
MAX_BLOCKS = 20_000
MAX_ZIP_ENTRIES = 2_000
MAX_ZIP_TOTAL = 200 * 1024 * 1024
MAX_ZIP_RATIO = 200  # only checked for members over 1 MiB
MAX_XML_PART = 50 * 1024 * 1024
MAX_ATTACHMENTS = 20
MAX_DEPTH = 2  # message -> attachment -> attachment of an embedded message

_OOXML = "application/vnd.openxmlformats-officedocument"
MIME_BY_EXT = {
    ".docx": f"{_OOXML}.wordprocessingml.document",
    ".doc": "application/msword",
    ".xlsx": f"{_OOXML}.spreadsheetml.sheet",
    ".xls": "application/vnd.ms-excel",
    ".pptx": f"{_OOXML}.presentationml.presentation",
    ".csv": "text/csv",
    ".txt": "text/plain",
    ".eml": "message/rfc822",
    ".msg": "application/vnd.ms-outlook",
    ".html": "text/html",
    ".htm": "text/html",
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
}
_FMT_BY_EXT = {ext: ext.lstrip(".") for ext in MIME_BY_EXT} | {
    ".htm": "html", ".jpg": "jpeg", ".tif": "tiff",
}
_FMT_BY_MIME = {mime: _FMT_BY_EXT[ext] for ext, mime in MIME_BY_EXT.items()} | {
    "application/x-pdf": "pdf",
}
_TEXT_FORMATS = frozenset({"csv", "txt", "html", "eml"})
_IMAGE_FORMATS = frozenset({"png", "jpeg", "tiff"})
_OLE_MAGIC = bytes.fromhex("D0CF11E0A1B11AE1")


@dataclass
class _Out:
    blocks: list[Block] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    pages: int = 0
    lines: int = 0
    attachments: int = 0

    tables: int = 0
    # Which embedded document a block belongs to ("" = the upload
    # itself, else "attachment x.pdf", nested "attachment a.eml > attachment b.pdf").
    part: str = ""

    def add(self, text: Any, *, page: int, ref: str, words: bool = True) -> Block | None:
        text = " ".join(str(text).split())
        if not text:
            return None
        if len(self.blocks) >= MAX_BLOCKS:
            raise ParseFailed(f"document has more than {MAX_BLOCKS} text blocks")
        self.lines += 1
        self.pages = max(self.pages, page)
        line: Block = {"id": f"b{self.lines}", "page": page, "bbox": [0.0, 0.0, 0.0, 0.0],
                       "text": text, "kind": "LINE", "ref": ref}
        if self.part:
            line["part"] = self.part
        self.blocks.append(line)
        if words and _needs_words(text):
            self.blocks.extend(_word_blocks(line))
        return line

    def add_row(self, raw: str, cells: list[str], *, page: int, ref: str, table: str,
                row: int, header: list[str] | None) -> None:
        """One row of a delimited text table: the source line, verbatim (LINE,
        provenance), plus one CELL per non-empty column shaped like Textract
        cells (``table_id``/``row``/``col``) so a line-item column can cite its
        own value. ``line["cells"]`` links the row to them."""
        line = self.add(raw, page=page, ref=ref, words=False)
        if line is None:
            return
        ids: list[str] = []
        for col, text in enumerate(cells, start=1):
            text = " ".join(text.split())
            if not text:
                continue
            if len(self.blocks) >= MAX_BLOCKS:
                raise ParseFailed(f"document has more than {MAX_BLOCKS} text blocks")
            cell: Block = {"id": f"{line['id']}.c{col}", "page": page, "bbox": [0.0, 0.0, 0.0, 0.0],
                           "text": text, "kind": "CELL", "ref": f"{ref} col {col}",
                           "table_id": table, "row": row, "col": col, "parent": line["id"]}
            if header and row > 1 and header[col - 1]:
                cell["column"] = header[col - 1]
            if self.part:
                cell["part"] = self.part
            self.blocks.append(cell)
            ids.append(cell["id"])
        line["cells"] = ids


def declared_format(mime_type: str | None, filename: str = "") -> str | None:
    fmt = _FMT_BY_MIME.get((mime_type or "").split(";")[0].strip().lower())
    return fmt or _FMT_BY_EXT.get(PurePosixPath(filename.lower()).suffix)


def parse_document(data: bytes, *, mime_type: str | None, filename: str = "") -> tuple[list[Block], list[str]]:
    """Parse one uploaded document. Raises ``ParseFailed`` for anything that
    cannot be turned into evidence (empty, corrupt, encrypted, unsupported)."""
    out = _Out()
    _parse_into(out, data, declared_format(mime_type, filename), ref="", page=1, depth=0)
    if not out.blocks:
        raise ParseFailed("document contains no extractable text")
    return out.blocks, out.notes


# ------------------------------------------------------------------ dispatch


def sniff(data: bytes) -> str | None:
    """Format from content alone; ``None`` means text or unknown binary."""
    if data.startswith(b"%PDF-"):
        return "pdf"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data[:4] in (b"II*\x00", b"MM\x00*"):
        return "tiff"
    if data.startswith(b"PK\x03\x04"):
        names = set(_open_zip(data).namelist())
        for part, fmt in (("word/document.xml", "docx"), ("xl/workbook.xml", "xlsx"),
                          ("ppt/presentation.xml", "pptx")):
            if part in names:
                return fmt
        return "zip"
    if data.startswith(_OLE_MAGIC):
        ole = _open_ole(data)
        if ole.exists("EncryptedPackage"):
            return "encrypted"
        if ole.exists("WordDocument"):
            return "doc"
        if ole.exists("Workbook") or ole.exists("Book"):
            return "xls"
        if ole.exists("__properties_version1.0"):
            return "msg"
        return "ole"
    return None


def _parse_into(out: _Out, data: bytes, declared: str | None, *, ref: str, page: int, depth: int) -> None:
    if not data:
        raise ParseFailed("empty file")
    if len(data) > MAX_SOURCE_BYTES:
        raise ParseFailed(f"file larger than {MAX_SOURCE_BYTES} bytes")
    fmt = sniff(data)
    if fmt == "encrypted":
        raise ParseFailed("password-protected (encrypted) document")
    if fmt in ("zip", "ole"):
        raise ParseFailed(f"unsupported {fmt} container")
    if fmt is None:
        if declared not in _TEXT_FORMATS:
            raise ParseFailed(f"content is not a valid {declared or 'supported'} file")
        fmt = declared
    elif declared is not None and fmt != declared:
        raise ParseFailed(f"content is {fmt} but the file is declared as {declared}")
    if fmt in _IMAGE_FORMATS:
        raise ParseFailed(f"{fmt} image needs OCR (Textract route)")
    _PARSERS[fmt](out, data, ref, page, depth)


# ------------------------------------------------------------------ containers


def _open_zip(data: bytes) -> zipfile.ZipFile:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise ParseFailed(f"corrupt archive: {exc}") from exc
    infos = zf.infolist()
    if len(infos) > MAX_ZIP_ENTRIES:
        raise ParseFailed("archive has too many entries")
    total = 0
    for info in infos:
        if info.flag_bits & 0x1:
            raise ParseFailed("password-protected (encrypted) archive")
        parts = info.filename.replace("\\", "/").split("/")
        if info.filename.startswith(("/", "\\")) or ".." in parts or ":" in info.filename:
            raise ParseFailed(f"unsafe path in archive: {info.filename!r}")
        total += info.file_size
        if info.file_size > 1024 * 1024 and info.file_size > MAX_ZIP_RATIO * max(info.compress_size, 1):
            raise ParseFailed("archive compression ratio too high (possible zip bomb)")
    if total > MAX_ZIP_TOTAL:
        raise ParseFailed("archive expands beyond the size limit (possible zip bomb)")
    return zf


def _xml(zf: zipfile.ZipFile, name: str) -> ET.Element:
    try:
        info = zf.getinfo(name)
    except KeyError as exc:
        raise ParseFailed(f"missing part {name}") from exc
    if info.file_size > MAX_XML_PART:
        raise ParseFailed(f"part {name} too large")
    try:  # OOXML never needs a DTD; defusedxml refuses DTDs, entities, external refs
        return DefusedET.fromstring(zf.read(name), forbid_dtd=True)
    except DefusedXmlException as exc:
        raise ParseFailed(f"part {name} declares a DTD or entities") from exc
    except ET.ParseError as exc:
        raise ParseFailed(f"corrupt XML in {name}: {exc}") from exc


def _open_ole(data: bytes) -> Any:
    import olefile

    try:
        return olefile.OleFileIO(io.BytesIO(data))
    except OSError as exc:
        raise ParseFailed(f"corrupt OLE container: {exc}") from exc


def _decode(data: bytes, out: _Out, ref: str) -> str:
    if data.startswith(codecs.BOM_UTF8):
        return data[3:].decode("utf-8", errors="replace")
    if data[:2] in (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE):
        return data.decode("utf-16", errors="replace")
    if b"\x00" in data[:8192]:
        raise ParseFailed("binary content is not text")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        out.notes.append(f"{ref or 'document'}: not UTF-8; decoded as Windows-1252")
        return data.decode("cp1252", errors="replace")


# ------------------------------------------------------------------ OOXML (docx, pptx)

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"


def _run_text(el: ET.Element, ns: str) -> str:
    parts: list[str] = []
    for node in el.iter():
        if node.tag == ns + "t":
            parts.append(node.text or "")
        elif node.tag == ns + "tab":
            parts.append(" ")
        elif node.tag in (ns + "br", ns + "cr"):
            parts.append("\n")
    return "".join(parts)


def _walk(el: ET.Element, ns: str, emit: Any, ref: str, tables: list[int]) -> None:
    """Paragraphs and table cells in reading order; one block per cell."""
    for child in el:
        if child.tag == ns + "tbl":
            tables[0] += 1
            for r, tr in enumerate(child.findall(ns + "tr"), start=1):
                for c, tc in enumerate(tr.findall(ns + "tc"), start=1):
                    text = " ".join(_run_text(p, ns) for p in tc.iter(ns + "p"))
                    emit(text, f"{ref}table {tables[0]} row {r} col {c}")
        elif child.tag == ns + "p":
            for line in _run_text(child, ns).split("\n"):
                emit(line, ref.rstrip(" >") or "body")
        else:
            _walk(child, ns, emit, ref, tables)


def _docx(out: _Out, data: bytes, ref: str, page: int, depth: int) -> None:
    zf = _open_zip(data)
    names = zf.namelist()
    if "word/vbaProject.bin" in names:
        out.notes.append(f"{ref or 'document'}: macros present; not executed")
    headers = sorted(n for n in names if re.fullmatch(r"word/header\d*\.xml", n))
    footers = sorted(n for n in names if re.fullmatch(r"word/footer\d*\.xml", n))
    tables = [0]

    def emit(text: str, where: str) -> None:
        out.add(text, page=page, ref=where)

    for part in [*headers, "word/document.xml", *footers]:
        label = "" if part == "word/document.xml" else part.split("/")[-1][:-4] + " "
        _walk(_xml(zf, part), _W, emit, f"{ref}{label}", tables)


def _pptx(out: _Out, data: bytes, ref: str, page: int, depth: int) -> None:
    zf = _open_zip(data)
    names = set(zf.namelist())
    if "ppt/vbaProject.bin" in names:
        out.notes.append(f"{ref or 'document'}: macros present; not executed")
    if any(n.startswith("ppt/notesSlides/") for n in names):
        out.notes.append(f"{ref or 'document'}: speaker notes not parsed")
    rels = {r.get("Id"): r.get("Target", "") for r in _xml(zf, "ppt/_rels/presentation.xml.rels")}
    order = [rels.get(s.get(_R + "id"), "") for s in _xml(zf, "ppt/presentation.xml").iter(_P + "sldId")]
    for n, target in enumerate(order, start=1):
        path = target.lstrip("/") if target.startswith("/") else posixpath.normpath(posixpath.join("ppt", target))
        if path not in names:
            out.notes.append(f"{ref}slide {n}: part {target!r} missing; skipped")
            continue

        def emit(text: str, where: str, _page: int = page + n - 1) -> None:
            out.add(text, page=_page, ref=where)

        _walk(_xml(zf, path), _A, emit, f"{ref}slide {n} ", [0])


# ------------------------------------------------------------------ spreadsheets


def _decimals(fmt: str | None) -> tuple[int | None, bool]:
    """Decimal places and percent flag from an Excel number format."""
    section = re.sub(r'"[^"]*"|\\.|\[[^\]]*\]', "", (fmt or "").split(";")[0])
    if not re.search(r"[0#]", section):
        return None, False
    m = re.search(r"\.(0+)", section)
    return (len(m.group(1)) if m else 0), "%" in section


def _cell_text(value: Any, fmt: str | None) -> str:
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, datetime):
        return value.date().isoformat() if value.time() == time(0) else value.isoformat(sep=" ")
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return str(value)
    if isinstance(value, (int, float)):  # Excel stores whole numbers as ints
        places, pct = _decimals(fmt)
        if pct:
            return f"{value * 100:.{places}f}%"
        if places is not None:
            return f"{value:.{places}f}"
        return str(int(value)) if float(value).is_integer() else repr(value)
    return str(value)


_YEAR = re.compile(r"^(19|20)\d{2}$")


def _header_cell(text: str) -> bool:
    """A column title: digit-free and not a value ("USD"), or a year ("2025")."""
    if _YEAR.match(text):
        return True
    return not any(ch.isdigit() for ch in text) and not normalize_currency(text).ok


def _value_cell(text: str) -> bool:
    return normalize_money(text).ok or normalize_date(text).ok


@dataclass
class _Grid:
    """Shared fix (CSV / spreadsheet): every non-empty cell stays one LINE
    block, in the same order with the same ids, and also records its ``row``,
    ``col`` and -- under a confident header row -- its ``column`` title. Empty
    cells are not blocks, so the column number is what keeps a debit apart
    from a credit. A header row has >= 2 title cells, and the first
    multi-cell row below it (single-cell section titles skipped, at most 3
    rows) holds an amount or date in one of its columns -- so key-value
    preamble rows ("Account Name, Elm Street Bakery Ltd") are no header. A
    blank row ends a table. Buffered per sheet, emitted on ``flush``."""

    out: _Out
    rows: list[tuple[int, list[tuple[int, str, int, str]]]] = field(default_factory=list)

    def cell(self, r: int, c: int, text: Any, *, page: int, ref: str) -> None:
        text = " ".join(str(text).split())
        if not text:
            return
        if self.rows and self.rows[-1][0] == r:
            self.rows[-1][1].append((c, text, page, ref))
        else:
            self.rows.append((r, [(c, text, page, ref)]))

    def _is_header(self, k: int) -> bool:
        _, cells = self.rows[k]
        if len(cells) < 2 or not all(_header_cell(t) for _, t, _, _ in cells):
            return False
        cols = {c for c, _, _, _ in cells}
        for j in range(k + 1, min(k + 4, len(self.rows))):
            if self.rows[j][0] != self.rows[j - 1][0] + 1:
                break
            if len(self.rows[j][1]) == 1:
                continue  # a section title ("Revenue") between header and lines
            return any(c in cols and _value_cell(t) for c, t, _, _ in self.rows[j][1])
        return False

    def flush(self) -> None:
        header: dict[int, str] = {}
        prev = None
        for k, (r, cells) in enumerate(self.rows):
            if prev is not None and r > prev + 1:
                header = {}
            prev = r
            is_header = self._is_header(k)
            for c, text, page, ref in cells:
                b = self.out.add(text, page=page, ref=ref)
                if b is None:
                    continue
                b["row"], b["col"] = r, c
                if not is_header and header.get(c):
                    b["column"] = header[c]
            if is_header:
                header = {c: t for c, t, _, _ in cells}
        self.rows = []


def _xlsx(out: _Out, data: bytes, ref: str, page: int, depth: int) -> None:
    from openpyxl import load_workbook

    names = _open_zip(data).namelist()
    if "xl/vbaProject.bin" in names:
        out.notes.append(f"{ref or 'workbook'}: macros present; not executed")
    if any(n.startswith("xl/externalLinks/") for n in names):
        out.notes.append(f"{ref or 'workbook'}: external links not followed; cached values used")
    try:
        values = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        formulas = load_workbook(io.BytesIO(data), read_only=True, data_only=False)
    except Exception as exc:  # openpyxl raises many types for damaged files
        raise ParseFailed(f"corrupt workbook: {type(exc).__name__}") from exc
    try:
        for n, (ws_v, ws_f) in enumerate(zip(values.worksheets, formulas.worksheets, strict=True)):
            if ws_v.sheet_state != "visible":
                out.notes.append(f"{ref}{ws_v.title}: hidden sheet included")
            grid = _Grid(out)
            for row_v, row_f in zip(ws_v.iter_rows(), ws_f.iter_rows(), strict=False):
                for cv, cf in zip(row_v, row_f, strict=False):
                    if cv.value is None:
                        if getattr(cf, "value", None) is not None:
                            out.notes.append(f"{ref}{ws_v.title}!{cf.coordinate}: formula has no cached "
                                             "value; not evaluated")
                        continue
                    grid.cell(cv.row, cv.column, _cell_text(cv.value, cv.number_format),
                              page=page + n, ref=f"{ref}{ws_v.title}!{cv.coordinate}")
            grid.flush()
    finally:
        values.close()
        formulas.close()


def _xls(out: _Out, data: bytes, ref: str, page: int, depth: int) -> None:
    import xlrd
    from xlrd.formula import cellname

    try:
        book = xlrd.open_workbook(file_contents=data, formatting_info=True, on_demand=True)
    except xlrd.XLRDError as exc:
        if "encrypt" in str(exc).lower():
            raise ParseFailed("password-protected (encrypted) workbook") from exc
        raise ParseFailed(f"corrupt workbook: {exc}") from exc
    except Exception as exc:  # xlrd raises struct/index errors on damaged files
        raise ParseFailed(f"corrupt workbook: {type(exc).__name__}") from exc
    try:
        for n in range(book.nsheets):
            sh = book.sheet_by_index(n)
            if sh.visibility:
                out.notes.append(f"{ref}{sh.name}: hidden sheet included")
            grid = _Grid(out)
            for r in range(sh.nrows):
                for c in range(sh.ncols):
                    cell = sh.cell(r, c)
                    where = f"{ref}{sh.name}!{cellname(r, c)}"
                    if cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
                        continue
                    if cell.ctype == xlrd.XL_CELL_ERROR:
                        out.notes.append(f"{where}: error value {xlrd.error_text_from_code.get(cell.value)}")
                        continue
                    fmt = book.format_map[book.xf_list[cell.xf_index].format_key].format_str
                    value: Any = cell.value
                    if cell.ctype == xlrd.XL_CELL_DATE:
                        value = xlrd.xldate.xldate_as_datetime(cell.value, book.datemode)
                    elif cell.ctype == xlrd.XL_CELL_BOOLEAN:
                        value = bool(cell.value)
                    grid.cell(r + 1, c + 1, _cell_text(value, fmt), page=page + n, ref=where)
            grid.flush()
    finally:
        book.release_resources()


# ------------------------------------------------------------------ legacy Word

_FIELD = re.compile(r"\x13[^\x13\x14\x15]*(?:\x14([^\x13\x14\x15]*))?\x15")


def _doc(out: _Out, data: bytes, ref: str, page: int, depth: int) -> None:
    """Word 97-2003 text via the piece table ([MS-DOC] 2.4.1)."""
    ole = _open_ole(data)
    wd = ole.openstream("WordDocument").read()
    if len(wd) < 0x1AA or struct.unpack_from("<H", wd, 0)[0] != 0xA5EC:
        raise ParseFailed("not a Word 97-2003 document")
    flags = struct.unpack_from("<H", wd, 0x0A)[0]
    if flags & 0x0100 or flags & 0x8000:  # fEncrypted / fObfuscated
        raise ParseFailed("password-protected (encrypted) document")
    table_name = "1Table" if flags & 0x0200 else "0Table"
    if not ole.exists(table_name):
        raise ParseFailed(f"corrupt document: {table_name} stream missing")
    table = ole.openstream(table_name).read()
    fc_clx, lcb_clx = struct.unpack_from("<II", wd, 0x01A2)
    clx = table[fc_clx:fc_clx + lcb_clx]
    i = 0
    while i < len(clx) and clx[i] == 0x01:  # skip Prc (formatting) entries
        i += 3 + struct.unpack_from("<h", clx, i + 1)[0]
    if i + 5 > len(clx) or clx[i] != 0x02:
        raise ParseFailed("corrupt document: piece table not found")
    lcb = struct.unpack_from("<I", clx, i + 1)[0]
    plc = clx[i + 5:i + 5 + lcb]
    n = (lcb - 4) // 12
    if n <= 0 or len(plc) < (n + 1) * 4 + n * 8:
        raise ParseFailed("corrupt document: piece table truncated")
    cps = struct.unpack_from(f"<{n + 1}I", plc, 0)
    pieces: list[str] = []
    for k in range(n):
        fc = struct.unpack_from("<I", plc, (n + 1) * 4 + k * 8 + 2)[0]
        count = max(cps[k + 1] - cps[k], 0)
        if fc & 0x40000000:  # compressed: one cp1252 byte per character
            off = (fc & 0x3FFFFFFF) // 2
            pieces.append(wd[off:off + count].decode("cp1252", errors="replace"))
        else:
            pieces.append(wd[fc:fc + 2 * count].decode("utf-16-le", errors="replace"))
    text = "".join(pieces)
    prev = None
    while prev != text:  # keep field results, drop field codes (nested fields too)
        prev, text = text, _FIELD.sub(lambda m: m.group(1) or "", text)
    # shortcut: table cells become separate blocks but lose row/col refs; parse the
    # PlcfBteChpx/TAP structures if legacy-Word table positions are ever needed.
    for line in re.split(r"[\r\n\x07\x0b\x0c]", text):
        out.add(re.sub(r"[\x00-\x08\x0e-\x1f]", " ", line), page=page, ref=f"{ref}body")


# ------------------------------------------------------------------ email


def _attachment(out: _Out, data: bytes, filename: str, mime: str | None, ref: str, depth: int) -> None:
    name = PurePosixPath((filename or "unnamed").replace("\\", "/")).name or "unnamed"
    where = f"{ref}attachment {name} > "
    if depth > MAX_DEPTH:
        out.notes.append(f"{where.rstrip(' >')}: nested deeper than {MAX_DEPTH} levels; not parsed")
        return
    out.attachments += 1
    if out.attachments > MAX_ATTACHMENTS:
        out.notes.append(f"{where.rstrip(' >')}: more than {MAX_ATTACHMENTS} attachments; not parsed")
        return
    declared = _FMT_BY_EXT.get(PurePosixPath(name.lower()).suffix) or _FMT_BY_MIME.get((mime or "").lower())
    outer, out.part = out.part, where.rstrip(" >")
    try:
        _parse_into(out, data, declared, ref=where, page=out.pages + 1, depth=depth)
    except ParseFailed as exc:
        out.notes.append(f"{where.rstrip(' >')}: not parsed ({exc})")
    finally:
        out.part = outer


def _eml(out: _Out, data: bytes, ref: str, page: int, depth: int) -> None:
    msg = message_from_bytes(data, policy=policy.default)
    if not isinstance(msg, EmailMessage) or not any(
        msg.get(h) for h in ("From", "To", "Subject", "Date", "Message-ID", "MIME-Version")
    ):
        raise ParseFailed("content is not an RFC 5322 email")
    for header in ("From", "To", "Cc", "Date", "Subject"):
        try:
            value = msg.get(header)
        except Exception:  # noqa: BLE001 -- malformed header; recorded, not fatal
            out.notes.append(f"{ref}header {header}: malformed; not parsed")
            continue
        if value:
            out.add(f"{header}: {value}", page=page, ref=f"{ref}header {header}")
    body = msg.get_body(preferencelist=("plain", "html"))
    if body is not None:
        content = body.get_content()
        if body.get_content_type() == "text/html":
            _html_text(out, content, page, f"{ref}body ")
        else:
            _text_lines(out, str(content).splitlines(), page=page, ref=ref, numbered=False)
    for part in msg.iter_attachments():
        if part.get_content_type() == "message/rfc822":
            cte = str(part.get("Content-Transfer-Encoding", "")).strip().lower()
            if cte in ("base64", "quoted-printable"):  # not allowed by RFC 2046 but seen in the wild
                body = part.as_bytes().replace(b"\r\n", b"\n").partition(b"\n\n")[2]
                raw = base64.b64decode(body) if cte == "base64" else quopri.decodestring(body)
            else:
                inner = part.get_content()
                raw = inner.as_bytes() if isinstance(inner, EmailMessage) else b""
            _attachment(out, raw, (part.get_filename() or "message") + ".eml", "message/rfc822", ref, depth + 1)
        else:
            payload = part.get_payload(decode=True)
            _attachment(out, payload if isinstance(payload, bytes) else b"", part.get_filename() or "",
                        part.get_content_type(), ref, depth + 1)


def _msg_props(ole: Any, path: list[str], header_len: int) -> dict[int, int]:
    """Fixed-size properties from a ``__properties_version1.0`` stream."""
    name = "/".join([*path, "__properties_version1.0"])
    if not ole.exists(name):
        return {}
    raw = ole.openstream(name).read()
    return {tag: value for tag, _, value in
            (struct.unpack_from("<IIQ", raw, off) for off in range(header_len, len(raw) - 15, 16))}


def _msg_text(ole: Any, path: list[str], prop: int) -> str:
    for kind, codec in (("001F", "utf-16-le"), ("001E", "cp1252")):
        name = "/".join([*path, f"__substg1.0_{prop:04X}{kind}"])
        if ole.exists(name):
            return ole.openstream(name).read().decode(codec, errors="replace").rstrip("\x00")
    return ""


def _msg_message(out: _Out, ole: Any, path: list[str], ref: str, page: int, depth: int) -> None:
    props = _msg_props(ole, path, 32 if not path else 24)
    sender = _msg_text(ole, path, 0x0C1A)
    address = _msg_text(ole, path, 0x0C1F) or _msg_text(ole, path, 0x5D01)
    headers = [("From", f"{sender} <{address}>" if sender and address else sender or address),
               ("To", _msg_text(ole, path, 0x0E04)), ("Cc", _msg_text(ole, path, 0x0E03))]
    stamp = props.get(0x00390040) or props.get(0x0E060040)
    if stamp:
        when = datetime(1601, 1, 1, tzinfo=UTC) + timedelta(microseconds=stamp // 10)
        headers.append(("Date", when.strftime("%a, %d %b %Y %H:%M:%S +0000")))
    headers.append(("Subject", _msg_text(ole, path, 0x0037)))
    for header, value in headers:
        out.add(f"{header}: {value}" if value else "", page=page, ref=f"{ref}header {header}")
    body = _msg_text(ole, path, 0x1000)
    html_name = "/".join([*path, "__substg1.0_10130102"])
    if body:
        _text_lines(out, body.splitlines(), page=page, ref=ref, numbered=False)
    elif ole.exists(html_name):
        _html_text(out, ole.openstream(html_name).read().decode("utf-8", errors="replace"), page, f"{ref}body ")
    elif ole.exists("/".join([*path, "__substg1.0_10090102"])):
        out.notes.append(f"{ref or 'message'}: body is RTF only; not parsed")
    storages = sorted({e[len(path)] for e in ole.listdir(streams=True, storages=True)
                       if len(e) > len(path) and e[:len(path)] == path
                       and e[len(path)].startswith("__attach_version1.0_#")})
    for storage in storages:
        apath = [*path, storage]
        method = _msg_props(ole, apath, 8).get(0x37050003)
        name = _msg_text(ole, apath, 0x3707) or _msg_text(ole, apath, 0x3704) or "unnamed"
        if method == 5:  # embedded message
            where = f"{ref}attachment {name} > "
            if depth + 1 > MAX_DEPTH:
                out.notes.append(f"{where.rstrip(' >')}: nested deeper than {MAX_DEPTH} levels; not parsed")
            else:
                _msg_message(out, ole, [*apath, "__substg1.0_3701000D"], where, out.pages + 1, depth + 1)
            continue
        data_name = "/".join([*apath, "__substg1.0_37010102"])
        if not ole.exists(data_name):
            out.notes.append(f"{ref}attachment {name}: no inline data (method {method}); not parsed")
            continue
        _attachment(out, ole.openstream(data_name).read(), name, _msg_text(ole, apath, 0x370E), ref, depth + 1)


def _msg(out: _Out, data: bytes, ref: str, page: int, depth: int) -> None:
    _msg_message(out, _open_ole(data), [], ref, page, depth)


# ------------------------------------------------------------------ html / csv / txt / pdf

_SKIP_TAGS = frozenset({"script", "style", "noscript", "template", "svg", "iframe", "object"})
_BLOCK_TAGS = frozenset({
    "p", "div", "li", "ul", "ol", "dl", "dt", "dd", "h1", "h2", "h3", "h4", "h5", "h6", "pre",
    "blockquote", "address", "hr", "title", "section", "article", "header", "footer", "caption",
    "form", "thead", "tbody", "tfoot", "body", "main", "nav", "aside",
})


class _HtmlText(HTMLParser):
    """Visible text only; nothing is fetched (src/href are never followed)."""

    def __init__(self, emit: Any) -> None:
        super().__init__(convert_charrefs=True)
        self.emit = emit
        self.skip = 0
        self.buf: list[str] = []
        self.tables: list[list[int]] = []
        self.count = 0

    def flush(self, cell: str | None = None) -> None:
        text, self.buf = "".join(self.buf), []
        if cell is not None:
            self.emit(text, cell)
        else:
            for line in text.split("\n"):
                self.emit(line, None)

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in _SKIP_TAGS:
            self.skip += 1
        elif tag == "table":
            self.flush()
            self.count += 1
            self.tables.append([self.count, 0, 0])
        elif tag == "tr" and self.tables:
            self.flush()
            self.tables[-1][1] += 1
            self.tables[-1][2] = 0
        elif tag in ("td", "th") and self.tables:
            self.flush()
            self.tables[-1][2] += 1
        elif tag == "br":
            self.buf.append("\n")
        elif tag in _BLOCK_TAGS:
            self.flush()

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP_TAGS:
            self.skip = max(0, self.skip - 1)
        elif tag in ("td", "th") and self.tables:
            t, r, c = self.tables[-1]
            self.flush(f"table {t} row {r} col {c}")
        elif tag == "table" and self.tables:
            self.flush()
            self.tables.pop()
        elif tag in _BLOCK_TAGS:
            self.flush()

    def handle_data(self, data: str) -> None:
        if not self.skip:
            self.buf.append(data)


def _html_text(out: _Out, text: str, page: int, ref: str) -> None:
    def emit(line: str, cell: str | None) -> None:
        out.add(line, page=page, ref=f"{ref}{cell}" if cell else (ref.rstrip(" >") or "body"))

    parser = _HtmlText(emit)
    parser.feed(text)
    parser.close()
    parser.flush()


def _html(out: _Out, data: bytes, ref: str, page: int, depth: int) -> None:
    text = _decode(data, out, ref)
    if not re.search(r"<\s*[a-zA-Z!]", text):
        raise ParseFailed("content is not HTML")
    _html_text(out, text, page, ref)


def _csv(out: _Out, data: bytes, ref: str, page: int, depth: int) -> None:
    text = _decode(data, out, ref)
    try:
        dialect: Any = csv.Sniffer().sniff(text[:8192], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    grid = _Grid(out)
    try:
        for r, row in enumerate(csv.reader(io.StringIO(text), dialect), start=1):
            for c, cell in enumerate(row, start=1):
                grid.cell(r, c, cell, page=page, ref=f"{ref}row {r} col {c}")
    except csv.Error as exc:
        raise ParseFailed(f"malformed CSV: {exc}") from exc
    grid.flush()


_TABLE_DELIMS = ("|", "\t")
_GAP = "  "  # PDF layout text: columns separated by runs of >= 2 spaces
_GAP_SPLIT = re.compile(r"\s{2,}")
_RULE_ROW = re.compile(r"^[\s|:+\-=]+$")  # |---|:--:| separator under a header


def _split_row(line: str, delim: str) -> list[str] | None:
    s = line.strip()
    if delim not in s:
        return None
    if delim == _GAP:
        cells = _GAP_SPLIT.split(s)
        return cells if len(cells) >= 2 else None
    if delim == "|":
        s = s.strip("|")  # | a | b | framing
    cells = [c.strip() for c in s.split(delim)]
    return cells if len(cells) >= 2 else None


def _table_at(lines: list[str], i: int, delims: tuple[str, ...] = _TABLE_DELIMS,
              min_cells: int = 2) -> tuple[list[tuple[int, list[str] | None]], int] | None:
    """The delimited table starting at ``lines[i]``: >= 2 consecutive lines
    that split on the SAME delimiter into the SAME number (>= 2) of cells
    (separator rules allowed between them). Anything less regular is not a
    table -- ambiguous text stays plain lines, never a guessed grid."""
    for delim in delims:
        rows: list[tuple[int, list[str] | None]] = []
        width = None
        j = i
        while j < len(lines):
            if rows and delim in lines[j] and _RULE_ROW.match(lines[j]):
                rows.append((j, None))
                j += 1
                continue
            cells = _split_row(lines[j], delim)
            if cells is None or len(cells) < min_cells or (width is not None and len(cells) != width):
                break
            width = len(cells)
            rows.append((j, cells))
            j += 1
        while rows and rows[-1][1] is None:
            rows.pop()
        if sum(1 for _, c in rows if c is not None) >= 2:
            return rows, rows[-1][0] + 1
    return None


def _header(data: list[list[str]]) -> list[str] | None:
    """A header is a first row with no digits above rows that have some."""
    if not any(ch.isdigit() for ch in "".join(data[0])) and any(
        ch.isdigit() for r in data[1:] for ch in "".join(r)
    ):
        return data[0]
    return None


def _text_lines(out: _Out, lines: list[str], *, page: int, ref: str, numbered: bool) -> None:
    """Plain-text lines (TXT, plain email bodies). Delimited tables also get
    CELL blocks; every source line is still emitted verbatim as a LINE."""
    def where(n: int) -> str:
        return f"{ref}line {n}" if numbered else f"{ref}body"

    i = 0
    while i < len(lines):
        table = _table_at(lines, i)
        if table is None:
            out.add(lines[i], page=page, ref=where(i + 1))
            i += 1
            continue
        rows, i = table
        out.tables += 1
        header = _header([c for _, c in rows if c is not None])
        r = 0
        for n, cells in rows:
            row_ref = f"{ref}line {n + 1}" if numbered else f"{ref}body line {n + 1}"
            if cells is None:
                out.add(lines[n], page=page, ref=row_ref, words=False)
                continue
            r += 1
            out.add_row(lines[n], cells, page=page, ref=row_ref, table=f"t{out.tables}",
                        row=r, header=header)


def _txt(out: _Out, data: bytes, ref: str, page: int, depth: int) -> None:
    _text_lines(out, _decode(data, out, ref).splitlines(), page=page, ref=ref, numbered=True)


def _pdf(out: _Out, data: bytes, ref: str, page: int, depth: int) -> None:
    try:
        lines = [b for b in PdfPlumberProvider().parse(data, mime_type="application/pdf") if b["kind"] == "LINE"]
    except Exception as exc:  # pypdf raises many types for damaged/encrypted files
        raise ParseFailed(f"unreadable PDF: {type(exc).__name__}") from exc
    if not lines:
        raise ParseFailed("PDF has no text layer (scanned); needs OCR")
    rows = _pdf_table_rows(data, out)
    tables: dict[tuple[int, int], str] = {}
    for b in lines:
        where = f"{ref}page {b['page']}"
        hits = rows.get((b["page"], b["text"]))
        if not hits:
            out.add(b["text"], page=page + b["page"] - 1, ref=where)
            continue
        cells, header, key, r = hits.pop(0)
        if key not in tables:
            out.tables += 1
            tables[key] = f"t{out.tables}"
        out.add_row(b["text"], cells, page=page + b["page"] - 1, ref=where,
                    table=tables[key], row=r, header=header)


def _pdf_table_rows(data: bytes, out: _Out) -> dict[tuple[int, str], list[tuple[list[str], list[str] | None, tuple[int, int], int]]]:
    """Cells for digital-PDF table rows, from pypdf's layout text (which keeps
    column gaps). Only >= 3-column runs with a consistent column count count
    as tables, and cells are attached only to an existing LINE whose text is
    exactly that row -- so lines, ids and order never change, and layout
    quirks (left/right text merged into one layout line) cannot leak in."""
    import pypdf

    found: dict[tuple[int, str], list[tuple[list[str], list[str] | None, tuple[int, int], int]]] = {}
    try:
        reader = pypdf.PdfReader(io.BytesIO(data))
        for pno, pg in enumerate(reader.pages, start=1):
            lines = [ln for ln in (pg.extract_text(extraction_mode="layout") or "").splitlines() if ln.strip()]
            i = t = 0
            while i < len(lines):
                table = _table_at(lines, i, delims=(_GAP,), min_cells=3)
                if table is None:
                    i += 1
                    continue
                rows, i = table
                t += 1
                data_rows = [c for _, c in rows if c is not None]
                header = _header(data_rows)
                for r, cells in enumerate(data_rows, start=1):
                    found.setdefault((pno, " ".join(cells)), []).append((cells, header, (pno, t), r))
    except Exception as exc:  # noqa: BLE001 -- cells are an enhancement; lines are already parsed
        out.notes.append(f"PDF table layout not read ({type(exc).__name__}); rows kept as lines")
        return {}
    return found


_PARSERS = {
    "docx": _docx, "pptx": _pptx, "xlsx": _xlsx, "xls": _xls, "doc": _doc, "msg": _msg,
    "eml": _eml, "html": _html, "csv": _csv, "txt": _txt, "pdf": _pdf,
}
