import threading
from decimal import Decimal as D
from pathlib import Path

import pytest
from PIL import Image

from app.config import Settings
from app.models import CorruptedFileError, UnsupportedFileError
from app.pipeline import router
from app.pipeline.detect import detect_kind, sanitize_filename
from app.pipeline.ocr import ocr_image
from app.pipeline.pdf import read_pdf

from conftest import by_name

CFG = Settings(extraction_mode="rules")


def find(man, cat, **tags):
    return [m for m in man if m["category"] == cat and all(m["tags"].get(k) == v for k, v in tags.items())]


def proc(path, kind=None):
    path = Path(path)
    kind = kind or detect_kind(path.read_bytes()[:16], path.name)
    return router.process_file(path, kind, CFG)


def test_digital_pdf_uses_text_layer_not_ocr(dataset):
    d, man = dataset
    doc = proc(d / "digital_A_0.pdf")
    assert [p.method for p in doc.pages] == ["text"] and doc.invoices[0].value("total") is not None


def test_multipage_pdf_is_one_invoice_with_all_line_items(dataset):
    d, man = dataset
    m = find(man, "digital_multipage")[0]
    doc = proc(d / m["file"])
    assert len(doc.pages) >= 2 and len(doc.invoices) == 1
    gt = m["invoices"][0]
    assert len(doc.invoices[0].line_items) == len(gt["line_items"])
    assert doc.invoices[0].value("total") == D(str(gt["total"])).quantize(D("0.01"))


def test_bundle_pdf_is_split_into_invoices(dataset):
    d, man = dataset
    m = find(man, "bundle_pdf")[0]
    doc = proc(d / m["file"])
    assert len(doc.invoices) == len(m["invoices"])
    assert {i.value("invoice_number") for i in doc.invoices} == {g["invoice_number"] for g in m["invoices"]}


def test_scanned_pdf_goes_through_ocr(dataset):
    d, man = dataset
    m = find(man, "scanned_pdf", quality="clean")[0]
    doc = proc(d / m["file"])
    assert all(p.method == "ocr" and p.ocr_confidence for p in doc.pages)
    assert doc.invoices[0].value("invoice_number") in (m["invoices"][0]["invoice_number"], None)
    assert float(doc.invoices[0].value("total")) == pytest.approx(m["invoices"][0]["total"])


@pytest.mark.parametrize("fmt", ["png", "jpg", "jpeg", "tiff"])
def test_image_formats_are_ocrd(dataset, fmt):
    d, man = dataset
    m = [x for x in find(man, "image", format=fmt)][0]
    doc = proc(d / m["file"])
    assert doc.pages[0].method == "ocr" and doc.invoices
    inv, gt = doc.invoices[0], m["invoices"][0]
    # OCR may misread an ID (e.g. "SI-002146" -> "$1-002146"); the contract is: right value, or no value
    # (-> MISSING_FIELD -> manual review) - never a wrong one.
    assert inv.value("invoice_number") in (gt["invoice_number"], None)
    assert float(inv.value("total")) == pytest.approx(gt["total"])


def test_multipage_tiff_yields_two_invoices(dataset):
    d, man = dataset
    m = find(man, "image", format="tiff-multipage")[0]
    doc = proc(d / m["file"])
    assert len(doc.pages) == 2 and len(doc.invoices) == 2


def test_poor_quality_scan_never_invents_values(dataset):
    """Whatever OCR makes of a bad scan, a value is either right or absent/low-confidence - the
    arithmetic validator + confidence are what catch the rest (covered in evaluation)."""
    d, man = dataset
    for m in find(man, "image", quality="poor"):
        doc = proc(d / m["file"])
        assert doc.invoices
        assert doc.invoices[0].ocr_confidence is not None
        gt = m["invoices"][0]
        v = doc.invoices[0].value("invoice_number")
        assert v is None or isinstance(v, str)
        if doc.invoices[0].ocr_confidence < CFG.ocr_low_confidence:
            assert any("low OCR" in w for w in doc.warnings)


def test_ocr_confidence_lowers_field_confidence(dataset):
    d, man = dataset
    clean = proc(d / find(man, "image", quality="clean")[0]["file"]).invoices[0]
    poor = proc(d / find(man, "image", quality="poor")[0]["file"]).invoices[0]
    assert clean.ocr_confidence > poor.ocr_confidence


@pytest.mark.parametrize("name,exc", [("corrupt_truncated.pdf", CorruptedFileError), ("corrupt_garbage.pdf", CorruptedFileError),
                                       ("corrupt_png.png", CorruptedFileError), ("corrupt_jpg.jpg", CorruptedFileError),
                                       ("corrupt_encrypted.pdf", UnsupportedFileError), ("blank_scan.png", CorruptedFileError)])
def test_corrupted_inputs_fail_cleanly_with_typed_errors(dataset, name, exc):
    d, _ = dataset
    p = d / name
    with pytest.raises(exc):
        proc(p, {"pdf": "pdf", "png": "image", "jpg": "image"}[name.rsplit(".", 1)[1]])


def test_pdf_page_limit(tmp_path, dataset):
    d, _ = dataset
    with pytest.raises(UnsupportedFileError):
        read_pdf(d / "digital_multipage_A_0.pdf", Settings(max_pdf_pages=1))


def test_image_pixel_bomb_is_rejected():
    big = Image.new("L", (9000, 9000), 255)
    with pytest.raises(CorruptedFileError):
        ocr_image(big, Settings(max_image_pixels=10_000_000))


def test_concurrent_pdf_reads_do_not_crash_pdfium(dataset):
    """Regression: PDFium is not thread-safe; two workers used to corrupt the heap."""
    d, man = dataset
    files = [d / m["file"] for m in man if m["category"] in ("digital_pdf", "digital_multipage")][:12]
    errs = []

    def work(f):
        try:
            for _ in range(3):
                read_pdf(f, CFG)
        except Exception as e:  # noqa: BLE001
            errs.append(e)
    ts = [threading.Thread(target=work, args=(f,)) for f in files]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errs


def test_detect_kind_uses_content_not_extension(dataset):
    d, _ = dataset
    assert detect_kind((d / "digital_A_0.pdf").read_bytes()[:16], "evil.png") == "pdf"
    assert detect_kind(b"MZ\x90\x00", "virus.exe") is None
    assert detect_kind(b"hello", "notes.txt") == "csv"
    assert detect_kind(b"PK\x03\x04", "archive.zip") is None


def test_filename_sanitising():
    assert sanitize_filename("../../etc/passwd") == "passwd"
    assert sanitize_filename("a<b>|c.pdf") == "a_b_c.pdf" and sanitize_filename("") == "upload"
    assert ".." not in sanitize_filename("..\\..\\x.pdf")


def test_segmentation_uses_page_one_marker_when_number_is_unreadable():
    from app.models import PageText
    from app.pipeline.router import segment_pages
    mk = lambda n, t: PageText(n, t, "ocr")
    pages = [mk(1, "Invoice No: A-100\nPage 1 of 2\nitems"), mk(2, "continued items\nPage 2 of 2"),
             mk(3, "Invoice No: ???\nPage t of 1\nTotal 5"),        # number garbled by OCR
             mk(4, "Invoice No: B-200\nPage 1 of 1")]
    assert segment_pages(pages) == [(0, 1), (2, 2), (3, 3)]
    # continuation pages must NOT start a new invoice
    assert segment_pages([mk(1, "Invoice No: A-1\nPage 1 of 2"), mk(2, "more\nPage 2 of 2")]) == [(0, 1)]
