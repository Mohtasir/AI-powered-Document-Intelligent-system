"""PDF reading: fast native text via PDFium; per-page OCR fallback for scanned pages.

* Page-level decision (not document-level) so mixed PDFs work.
* Pages are streamed one at a time -> memory stays flat for 1000+ page files.
* A broken page never aborts the document: it is recorded as ``failed`` and processing continues.
* OCR runs in a thread pool (Tesseract is an external process, so threads give real parallelism)."""
from __future__ import annotations

import re
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

import pypdfium2 as pdfium

from ..config import Settings
from ..models import CorruptedFileError, PageText, UnsupportedFileError
from .ocr import ocr_image

ProgressCb = Callable[[str, float, str], None]

# PDFium is NOT thread-safe: concurrent use from several worker threads corrupts the heap
# ("double free or corruption"). Every PDFium call in the process goes through this lock.
# OCR (an external process) deliberately runs outside the lock, so it still scales across threads.
PDFIUM_LOCK = threading.RLock()


def open_pdf(path) -> pdfium.PdfDocument:
    try:
        with PDFIUM_LOCK:
            return pdfium.PdfDocument(str(path))
    except pdfium.PdfiumError as e:
        msg = str(e)
        if "password" in msg.lower():
            raise UnsupportedFileError("PDF is password-protected; remove the password and re-upload") from e
        raise CorruptedFileError(f"Corrupted or unreadable PDF: {msg}") from e
    except Exception as e:  # pragma: no cover - defensive
        raise CorruptedFileError(f"Cannot open PDF: {e}") from e


def _clean(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    text = re.sub(r"[ \t]+\n", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def read_pdf(path, cfg: Settings, progress: ProgressCb | None = None) -> list[PageText]:
    pdf = open_pdf(path)
    try:
        n = len(pdf)
        if n == 0:
            raise CorruptedFileError("PDF contains no pages")
        if n > cfg.max_pdf_pages:
            raise UnsupportedFileError(f"PDF has {n} pages; the limit is {cfg.max_pdf_pages}")
        pages: dict[int, PageText] = {}
        to_ocr: list[tuple[int, object]] = []
        for i in range(n):
            try:
                with PDFIUM_LOCK:
                    page = pdf[i]
                    tp = page.get_textpage()
                    text = _clean(tp.get_text_range())
                    tp.close()
                    img = None
                    if len(text) < cfg.min_text_chars_per_page:
                        # render under the lock, OCR later in parallel outside it
                        img = page.render(scale=cfg.ocr_dpi / 72).to_pil()
                    page.close()
                if img is None:
                    if has_side_by_side_labels(text):
                        try:
                            text = _clean(columnar_text(path, i + 1)) or text
                        except Exception:  # keep the fast text if the coordinate pass fails
                            pass
                    pages[i] = PageText(i + 1, text, "text")
                else:
                    to_ocr.append((i, img))
            except Exception as e:
                pages[i] = PageText(i + 1, "", "failed", error=f"page unreadable: {e}")
            if progress and (i % 25 == 0 or i == n - 1):
                progress("reading", 0.05 + 0.45 * (i + 1) / n, f"read page {i + 1}/{n}")
            # bound memory when a huge scanned PDF has many pages awaiting OCR
            if len(to_ocr) >= cfg.ocr_threads * 4:
                _run_ocr(to_ocr, pages, cfg, progress, n)
                to_ocr = []
        _run_ocr(to_ocr, pages, cfg, progress, n)
    finally:
        with PDFIUM_LOCK:
            pdf.close()
    return [pages[i] for i in sorted(pages)]


def _run_ocr(batch, pages, cfg, progress, total):
    if not batch:
        return

    def work(item):
        i, img = item
        try:
            text, conf = ocr_image(img, cfg)
            return i, PageText(i + 1, _clean(text), "ocr", ocr_confidence=conf)
        except CorruptedFileError as e:
            return i, PageText(i + 1, "", "failed", error=str(e))

    with ThreadPoolExecutor(max_workers=cfg.ocr_threads) as ex:
        for i, pt in ex.map(work, batch):
            pages[i] = pt
            if progress:
                progress("ocr", 0.5 + 0.4 * (len(pages) / total), f"OCR page {i + 1}/{total}")


_PARTY_LABELS = re.compile(r"(?i)\b(bill(?:ed)?\s+to|invoice\s+to|sold\s+to|customer|client|buyer|from|supplier|vendor|seller|issued\s+by|ship\s+to)\b")


def has_side_by_side_labels(text: str) -> bool:
    """True when one line carries two party labels (``BILL TO      FROM``): the fast text layer has
    then merged two columns into one line and the structure must be recovered from coordinates."""
    for ln in text.split("\n")[:40]:
        found = {m.group(1).lower().split()[0] for m in _PARTY_LABELS.finditer(ln)}
        if len(found) >= 2 and len(ln) < 80:
            return True
    return False


def columnar_text(path, page_no: int) -> str:
    """Rebuild a page's text from word coordinates; horizontal gaps wider than ~2 characters become
    three spaces so the extractor can split side-by-side columns. (pdfminer is pure python -> thread-safe.)"""
    import pdfplumber
    with pdfplumber.open(str(path)) as pdf:
        page = pdf.pages[page_no - 1]
        words = page.extract_words(x_tolerance=1.5, y_tolerance=2, keep_blank_chars=False, use_text_flow=False)
    rows: list[list[dict]] = []
    for w in sorted(words, key=lambda w: (round(w["top"]), w["x0"])):
        if rows and abs(rows[-1][0]["top"] - w["top"]) <= 3:
            rows[-1].append(w)
        else:
            rows.append([w])
    out = []
    for r in rows:
        r.sort(key=lambda w: w["x0"])
        line = r[0]["text"]
        for a, b in zip(r, r[1:]):
            size = max(a["bottom"] - a["top"], 6)
            line += ("   " if b["x0"] - a["x1"] > size * 0.9 else " ") + b["text"]
        out.append(line)
    return "\n".join(out)


def layout_text(path, page_numbers: list[int]) -> dict[int, str]:
    """Column-preserving text (pdfplumber) for the given 1-based pages. Used as a second
    pass only for pages where the fast text lost the side-by-side structure."""
    import pdfplumber
    out: dict[int, str] = {}
    with pdfplumber.open(str(path)) as pdf:
        for p in page_numbers:
            try:
                out[p] = pdf.pages[p - 1].extract_text(layout=True) or ""
                out[p] = "\n".join(ln.rstrip() for ln in out[p].split("\n") if ln.strip())
            except Exception:
                out[p] = ""
    return out
