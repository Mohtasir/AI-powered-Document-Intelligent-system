"""Spreadsheet parsing (XLSX / XLS / CSV) -> structured invoices.

Handles: multiple sheets, junk/title rows above the header, totals rows, header synonyms
(+ fuzzy matching), one-row-per-invoice and one-row-per-line-item layouts, Excel dates and
text dates, decimal-comma locales, UTF-8 / UTF-8-BOM / Latin-1 CSV, and ; , tab delimiters."""
from __future__ import annotations

import csv
import difflib
import io
import re
from datetime import date, datetime
from decimal import Decimal

import pandas as pd

from ..config import Settings
from ..models import (CorruptedFileError, ExtractedInvoice, FieldValue, LineItem, PageText,
                      ProcessedDocument)
from ..extraction.parsing import (ISO_CURRENCIES, detect_currency, normalize_key, parse_date,
                                  parse_number)
from .detect import check_xlsx_safety

SYNONYMS = {
    "invoice_number": ["invoice no", "invoice number", "invoice #", "inv no", "inv #", "inv number", "invoice id", "bill no", "bill number",
                       "document no", "reference", "invoice ref", "inv"],
    "invoice_date": ["invoice date", "date", "issue date", "date of issue", "inv date", "bill date", "issued", "dated", "document date"],
    "supplier_name": ["supplier", "supplier name", "vendor", "vendor name", "seller", "from", "issued by", "payee", "company"],
    "customer_name": ["customer", "customer name", "client", "client name", "bill to", "billed to", "buyer", "sold to", "invoice to"],
    "subtotal": ["subtotal", "sub total", "net", "net amount", "net total", "amount before tax", "taxable value", "taxable amount", "total excl tax", "total before tax"],
    "tax": ["tax", "tax amount", "vat", "vat amount", "gst", "gst amount", "sales tax", "total tax"],
    "total": ["total", "total amount", "gross", "gross amount", "grand total", "invoice total", "amount due", "total due", "total incl tax", "amount"],
    "currency": ["currency", "curr", "currency code", "ccy", "cur"],
    "discount": ["discount"],
    "shipping": ["shipping", "freight", "delivery charge"],
    "description": ["description", "item", "item description", "product", "particulars", "details", "line item"],
    "quantity": ["qty", "quantity", "units", "hours", "pcs"],
    "unit_price": ["unit price", "price", "rate", "unit cost", "unit rate"],
    "line_amount": ["line amount", "line total", "amount", "extended", "ext amount", "item total"],
}
INVOICE_LEVEL_KEYS = ["invoice_number", "invoice_date", "supplier_name", "customer_name", "subtotal", "tax", "total", "currency", "discount", "shipping"]
AMOUNT_KEYS = {"subtotal", "tax", "total", "discount", "shipping"}


def _norm_header(h) -> str:
    return re.sub(r"[^a-z0-9# ]", " ", str(h).lower()).strip() if h is not None else ""


def map_header(h) -> tuple[str | None, float]:
    n = re.sub(r"\s+", " ", _norm_header(h))
    if not n:
        return None, 0.0
    best, score = None, 0.0
    for key, syns in SYNONYMS.items():
        for s in syns:
            if n == s:
                return key, 1.0
            r = difflib.SequenceMatcher(None, n, s).ratio()
            if r > score:
                best, score = key, r
    return (best, score) if score >= 0.82 else (None, score)


def _read_frames(path, kind: str, cfg: Settings) -> dict[str, list[list]]:
    """sheet name -> list of raw rows (lists of python values)."""
    if kind == "csv":
        raw = open(path, "rb").read(cfg.max_upload_mb * 1024 * 1024 + 1)
        if b"\x00" in raw[:4096]:
            raise CorruptedFileError("File contains binary data and is not a text CSV")
        text = None
        for enc in ("utf-8-sig", "cp1252", "latin-1"):
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if text is None or not text.strip():
            raise CorruptedFileError("CSV is empty or has an undecodable encoding")
        try:
            dialect = csv.Sniffer().sniff(text[:8192], delimiters=",;\t|")
            delim = dialect.delimiter
        except csv.Error:
            first = text.splitlines()[0]
            delim = max(",;\t|", key=first.count)
        rows = [r for r in csv.reader(io.StringIO(text), delimiter=delim)]
        if len(rows) > cfg.max_sheet_rows:
            rows = rows[: cfg.max_sheet_rows]
        return {"CSV": rows}
    try:
        if kind == "xlsx":
            check_xlsx_safety(path, cfg.max_xlsx_uncompressed_mb)
            engine = "openpyxl"
        else:
            engine = "xlrd"
        sheets = pd.read_excel(path, sheet_name=None, header=None, dtype=object, engine=engine)
    except CorruptedFileError:
        raise
    except Exception as e:
        raise CorruptedFileError(f"Cannot read {kind.upper()} workbook: {e}") from e
    out = {}
    for name, df in sheets.items():
        df = df.dropna(how="all").dropna(axis=1, how="all")
        if len(df) > cfg.max_sheet_rows:
            df = df.iloc[: cfg.max_sheet_rows]
        out[str(name)] = [[None if (isinstance(v, float) and pd.isna(v)) or v is pd.NaT or v is pd.NA else v for v in row]
                          for row in df.itertuples(index=False, name=None)]
    return out


def _find_header(rows: list[list]) -> tuple[int, dict[int, str]] | None:
    best = None
    for i, row in enumerate(rows[:30]):
        mapping, hits = {}, 0
        used = set()
        for j, cell in enumerate(row):
            key, sc = map_header(cell)
            if key and key not in used:
                mapping[j] = key
                used.add(key)
                hits += 1
        if hits >= 3 and (best is None or hits > best[2]):
            best = (i, mapping, hits)
    return (best[0], best[1]) if best else None


def _num(v) -> Decimal | None:
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float, Decimal)):
        return Decimal(str(v))
    return parse_number(str(v))


def _text(v) -> str | None:
    if v is None:
        return None
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    s = str(v).strip()
    return s or None


def _decide_decimal_comma(rows, mapping, header_idx) -> bool:
    """CSV text amounts like '1.234,50' vs '1,234.50' are handled by parse_number itself."""
    return False


def parse_sheet(name: str, rows: list[list], cfg: Settings) -> tuple[list[ExtractedInvoice], str | None]:
    hdr = _find_header(rows)
    if not hdr:
        return [], f"sheet '{name}': no recognisable invoice header row"
    hi, mapping = hdr
    # separate line-level columns from invoice-level ones
    has_lines = {"description", "quantity", "unit_price", "line_amount"} & set(mapping.values())
    # 'amount' ambiguity: for invoice-level layouts "amount" means total; for line-level it means line amount
    line_level = ("description" in mapping.values()) and ("quantity" in mapping.values() or "unit_price" in mapping.values() or "line_amount" in mapping.values())
    if line_level:
        for j, k in list(mapping.items()):
            if k == "total" and _norm_header(rows[hi][j]) in {"amount", "total"} and "line_amount" not in mapping.values():
                mapping[j] = "line_amount"
    colname = {v: j for j, v in mapping.items()}
    recs: dict[str, ExtractedInvoice] = {}
    order: list[str] = []
    anon = 0
    for ri in range(hi + 1, len(rows)):
        row = rows[ri]
        get = lambda k: (row[colname[k]] if k in colname and colname[k] < len(row) else None)
        invno = _text(get("invoice_number"))
        if not invno:
            if not line_level or not any(v not in (None, "") for v in row):
                continue  # totals / footer / blank rows
            # line row without an invoice number: attach to the previous invoice if any
            if not order:
                continue
            key = order[-1]
        else:
            if re.match(r"(?i)^(total|grand total|sum|subtotal)s?$", invno):
                continue
            key = normalize_key(invno) or f"ROW{ri}"
            if key not in recs:
                inv = ExtractedInvoice(method="sheet", source_ref=f"{name}!row {ri + 1}", page_start=None)
                recs[key] = inv
                order.append(key)
                fv = inv.fields
                fv["invoice_number"] = FieldValue(invno, 1.0, f"{name}!{ri + 1}", "sheet")
                for k in INVOICE_LEVEL_KEYS[1:]:
                    fv[k] = FieldValue()
        inv = recs[key]
        ref = f"{name}!{ri + 1}"
        for k in INVOICE_LEVEL_KEYS[1:]:
            if k not in colname:
                continue
            raw = get(k)
            if raw in (None, ""):
                continue
            if inv.fields[k].value is not None:
                continue  # first non-empty value wins (totals repeated on every line row)
            if k == "invoice_date":
                iso, amb = parse_date(raw, cfg.date_order)
                if iso:
                    inv.fields[k] = FieldValue(iso, 0.7 if amb else 1.0, ref, "sheet")
                    if amb:
                        inv.notes.append("ambiguous_date")
                else:
                    inv.notes.append(f"unparseable_date:{raw}")
            elif k in AMOUNT_KEYS:
                d = _num(raw)
                if d is not None:
                    inv.fields[k] = FieldValue(d, 1.0, ref, "sheet")
                    if k in ("subtotal", "tax", "total") and isinstance(raw, str):
                        cur = detect_currency(raw)
                        if cur and inv.fields["currency"].value is None and "currency" not in colname:
                            inv.fields["currency"] = FieldValue(cur, 0.7, ref, "sheet")
            elif k == "currency":
                v = _text(raw)
                if v:
                    c = v.upper() if v.upper() in ISO_CURRENCIES else (detect_currency(v) or v.upper())
                    inv.fields[k] = FieldValue(c, 1.0, ref, "sheet")
            else:
                v = _text(raw)
                if v:
                    inv.fields[k] = FieldValue(v, 1.0, ref, "sheet")
        if line_level:
            desc = _text(get("description"))
            qty, up, amt = _num(get("quantity")), _num(get("unit_price")), _num(get("line_amount"))
            if desc or amt is not None:
                inv.line_items.append(LineItem(desc, qty, up, amt, 1.0))
    result = []
    for key in order:
        inv = recs[key]
        inv.source_ref = f"{inv.source_ref}"
        inv.text = "\n".join(f"{k}: {fv.value}" for k, fv in inv.fields.items() if fv.value is not None) + "\n" + \
                   "\n".join(f"{li.description} x{li.quantity} @{li.unit_price} = {li.amount}" for li in inv.line_items)
        result.append(inv)
    return result, None


def _render_text(name: str, rows: list[list], limit=400) -> str:
    out = [f"[sheet] {name}"]
    for row in rows[:limit]:
        out.append(" | ".join("" if v is None else str(v) for v in row))
    return "\n".join(out)


def process_spreadsheet(path, kind: str, cfg: Settings, progress=None) -> ProcessedDocument:
    frames = _read_frames(path, kind, cfg)
    doc = ProcessedDocument(kind=kind)
    n = len(frames)
    for idx, (name, rows) in enumerate(frames.items(), start=1):
        doc.pages.append(PageText(idx, _render_text(name, rows), "sheet"))
        invs, warn = parse_sheet(name, rows, cfg)
        if warn:
            doc.warnings.append(warn)
        for inv in invs:
            inv.page_start = inv.page_end = idx
        doc.invoices.extend(invs)
        if progress:
            progress("parsing", 0.1 + 0.8 * idx / n, f"parsed sheet {idx}/{n}: {name}")
    if not doc.invoices:
        doc.warnings.append("no invoice rows were recognised in any sheet")
    return doc
