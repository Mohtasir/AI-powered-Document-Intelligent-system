"""Turns a stored file into pages + invoice records. One entry point for all file kinds."""
from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor

from ..config import Settings
from ..extraction.extractor import extract_invoice
from ..extraction.parsing import normalize_key
from ..extraction.rules import find_invoice_number
from ..models import CorruptedFileError, ExtractedInvoice, PageText, ProcessedDocument
from . import ocr as ocr_mod
from . import pdf as pdf_mod
from .spreadsheet import process_spreadsheet


# "Page 1 of 3", also as OCR often garbles it ("Page t of 1", "Page l/2"): a page-one marker starts an invoice
PAGE_ONE_RE = re.compile(r"(?i)\bpage\s*[1lIt|]\s*(?:of|/)\s*\d+\b")


def segment_pages(pages: list[PageText]) -> list[tuple[int, int]]:
    """Group consecutive pages into invoices. A new invoice starts on a page whose invoice
    number differs from the current one; pages without a number continue the current invoice
    (continuation pages, terms pages...)."""
    segs: list[list[int]] = []
    cur_key = None
    for idx, p in enumerate(pages):
        if not p.text.strip():
            if segs:
                segs[-1][1] = idx
            continue
        num = find_invoice_number(p.text)
        key = normalize_key(num) if num else None
        starts_new = bool(key and key != cur_key and (cur_key is not None or (segs and PAGE_ONE_RE.search(p.text))))
        if not starts_new and not key and PAGE_ONE_RE.search(p.text) and segs:
            starts_new = True  # number unreadable (OCR) but the page says it is page 1 of a document
        if not segs or starts_new:
            segs.append([idx, idx])
            cur_key = key or (None if starts_new else cur_key)
        else:
            segs[-1][1] = idx
            if cur_key is None and key:
                cur_key = key
    return [(a, b) for a, b in segs]


def _conf_factor(ocr_conf: float | None, cfg: Settings) -> float:
    if ocr_conf is None or ocr_conf >= 85:
        return 1.0
    return max(0.5, ocr_conf / 100 + 0.15)


def _extract_segments(pages: list[PageText], cfg: Settings, progress, path=None, pdf_native=False) -> list[ExtractedInvoice]:
    segs = segment_pages(pages)
    out: list[ExtractedInvoice] = []
    for n, (a, b) in enumerate(segs, start=1):
        chunk = pages[a:b + 1]
        text = "\n".join(p.text for p in chunk)
        inv = extract_invoice(text, cfg)
        inv.page_start, inv.page_end = chunk[0].page_no, chunk[-1].page_no
        confs = [p.ocr_confidence for p in chunk if p.ocr_confidence is not None]
        if confs:
            inv.ocr_confidence = sum(confs) / len(confs)
            f = _conf_factor(inv.ocr_confidence, cfg)
            for fv in inv.fields.values():
                fv.confidence *= f
            for li in inv.line_items:
                li.confidence *= f
        out.append(inv)
        if progress and (n % 10 == 0 or n == len(segs)):
            progress("extracting", 0.9 + 0.09 * n / len(segs), f"extracted {n}/{len(segs)} invoices")
    return out


def _check_has_text(pages: list[PageText], what: str):
    if not any(p.text.strip() for p in pages):
        errs = [p.error for p in pages if p.error]
        raise CorruptedFileError(f"No text could be extracted from this {what}" + (f" ({errs[0]})" if errs else ""))


def process_file(path, kind: str, cfg: Settings, progress=None) -> ProcessedDocument:
    if kind in ("xlsx", "xls", "csv"):
        return process_spreadsheet(path, kind, cfg, progress)
    doc = ProcessedDocument(kind=kind)
    if kind == "pdf":
        pages = pdf_mod.read_pdf(path, cfg, progress)
        native = True
    elif kind == "image":
        frames = ocr_mod.open_image(path)
        if len(frames) > cfg.max_tiff_frames:
            raise CorruptedFileError(f"Image has {len(frames)} frames; the limit is {cfg.max_tiff_frames}")

        def work(a):
            i, im = a
            text, conf = ocr_mod.ocr_image(im, cfg)
            return PageText(i + 1, text.strip(), "ocr", ocr_confidence=conf)
        with ThreadPoolExecutor(max_workers=cfg.ocr_threads) as ex:
            pages = []
            for pt in ex.map(work, enumerate(frames)):
                pages.append(pt)
                if progress:
                    progress("ocr", 0.1 + 0.8 * len(pages) / len(frames), f"OCR frame {len(pages)}/{len(frames)}")
        native = False
    else:
        from ..models import UnsupportedFileError
        raise UnsupportedFileError(f"Unsupported file kind: {kind}")
    doc.pages = pages
    _check_has_text(pages, "document" if kind == "pdf" else "image")
    failed = [p.page_no for p in pages if p.method == "failed"]
    if failed:
        doc.warnings.append(f"{len(failed)} page(s) could not be read: {failed[:10]}")
    low = [p.page_no for p in pages if p.ocr_confidence is not None and p.ocr_confidence < cfg.ocr_low_confidence]
    if low:
        doc.warnings.append(f"low OCR confidence on page(s) {low[:10]}; verify extracted values")
    doc.invoices = _extract_segments(pages, cfg, progress, path, native)
    return doc
