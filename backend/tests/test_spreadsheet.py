import csv
import io
import zipfile
from decimal import Decimal as D

import pytest
from openpyxl import Workbook

from app.config import Settings
from app.models import CorruptedFileError
from app.pipeline.spreadsheet import map_header, process_spreadsheet

CFG = Settings()


def run(path, kind):
    return process_spreadsheet(path, kind, CFG)


def test_header_synonyms_and_fuzzy():
    assert map_header("Inv #")[0] == "invoice_number" and map_header("Amount Before Tax")[0] == "subtotal"
    assert map_header("Invoce Number")[0] == "invoice_number"  # typo
    assert map_header("Colour")[0] is None


def make_wb(path, rows, extra_sheet=True):
    wb = Workbook()
    ws = wb.active
    ws.title = "Cover"
    ws["A1"] = "Prepared by finance"
    ws2 = wb.create_sheet("Data")
    for r in rows:
        ws2.append(r)
    wb.save(path)


def test_title_rows_totals_row_and_multiple_sheets(tmp_path):
    rows = [["Ledger 2026"], [], ["Invoice No", "Date", "Vendor", "Bill To", "Net", "VAT", "Gross", "Curr"],
            ["A-1", "2026-03-14", "Acme", "Globex", 100, 10, 110, "USD"], ["A-2", "14/03/2026", "Acme", "Globex", 200, 20, 220, "EUR"],
            ["TOTAL", None, None, None, 300, 30, 330, None]]
    p = tmp_path / "a.xlsx"
    make_wb(p, rows)
    doc = run(p, "xlsx")
    assert [i.value("invoice_number") for i in doc.invoices] == ["A-1", "A-2"]
    a2 = doc.invoices[1]
    assert a2.value("invoice_date") == "2026-03-14" and a2.value("total") == D(220) and a2.value("currency") == "EUR"
    assert len(doc.pages) == 2  # one text page per sheet (searchable)


def test_line_level_layout_groups_rows_by_invoice(tmp_path):
    rows = [["Invoice No", "Date", "Supplier", "Item", "Qty", "Unit Price", "Line Amount", "Total"],
            ["X1", "2026-01-02", "S", "Widget", 2, 5, 10, 25], ["X1", None, None, "Gadget", 3, 5, 15, None],
            ["X2", "2026-01-03", "S", "Thing", 1, 9, 9, 9]]
    p = tmp_path / "l.xlsx"
    make_wb(p, rows)
    doc = run(p, "xlsx")
    assert len(doc.invoices) == 2 and len(doc.invoices[0].line_items) == 2
    assert doc.invoices[0].value("total") == D(25)


@pytest.mark.parametrize("delim,dec,enc", [(",", ".", "utf-8"), (";", ",", "utf-8"), (";", ",", "latin-1"), ("\t", ".", "utf-8")])
def test_csv_dialects_and_encodings(tmp_path, delim, dec, enc):
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=delim)
    w.writerow(["Invoice Number", "Invoice Date", "Supplier", "Customer", "Subtotal", "Tax", "Total", "Currency"])
    w.writerow(["C-1", "2026-05-06", "Müller GmbH", "Café", f"1234{dec}50", f"123{dec}45", f"1357{dec}95", "EUR"])
    p = tmp_path / "c.csv"
    p.write_bytes(buf.getvalue().encode(enc))
    inv = run(p, "csv").invoices[0]
    assert inv.value("supplier_name") == "Müller GmbH" and inv.value("subtotal") == D("1234.50") and inv.value("total") == D("1357.95")


def test_utf8_bom_header_is_recognised(tmp_path):
    p = tmp_path / "b.csv"
    p.write_bytes(b"\xef\xbb\xbfInvoice No,Date,Vendor,Total\nB1,2026-01-01,V,10\n")
    assert run(p, "csv").invoices[0].value("invoice_number") == "B1"


def test_ambiguous_text_date_is_flagged(tmp_path):
    p = tmp_path / "d.csv"
    p.write_text("Invoice No,Date,Vendor,Total\nD1,03/04/2026,V,10\n")
    inv = run(p, "csv").invoices[0]
    assert "ambiguous_date" in inv.notes and inv.conf("invoice_date") < 1


def test_no_header_gives_warning_not_crash(tmp_path):
    p = tmp_path / "n.csv"
    p.write_text("foo,bar\n1,2\n")
    doc = run(p, "csv")
    assert doc.invoices == [] and doc.warnings


@pytest.mark.parametrize("content,kind,name", [(b"PK\x03\x04garbage", "xlsx", "x.xlsx"), (b"not excel", "xlsx", "y.xlsx"), (b"\x00\x01\x02" * 500, "csv", "z.csv"), (b"", "csv", "e.csv")])
def test_corrupted_spreadsheets_raise_clean_error(tmp_path, content, kind, name):
    p = tmp_path / name
    p.write_bytes(content)
    with pytest.raises(CorruptedFileError):
        run(p, kind)


def test_zip_bomb_guard(tmp_path):
    p = tmp_path / "bomb.xlsx"
    with zipfile.ZipFile(p, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", "<x/>")
        z.writestr("xl/workbook.xml", "0" * (60 * 1024 * 1024))
    with pytest.raises(CorruptedFileError):
        process_spreadsheet(p, "xlsx", Settings(max_xlsx_uncompressed_mb=10))


def test_dataset_sheets_are_extracted_exactly(dataset):
    d, man = dataset
    for m in [x for x in man if x["category"] in ("xlsx", "xls", "csv")]:
        doc = run(d / m["file"], m["category"] if m["category"] != "xls" else "xls")
        got = {i.value("invoice_number"): i for i in doc.invoices}
        for gt in m["invoices"]:
            i = got[gt["invoice_number"]]
            assert float(i.value("total")) == pytest.approx(gt["total"]), m["file"]
            assert i.value("invoice_date") == gt["invoice_date"], m["file"]
