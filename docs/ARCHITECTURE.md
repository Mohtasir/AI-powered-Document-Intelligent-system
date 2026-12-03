# Architecture

![architecture](architecture.png)

Source: `architecture.mmd` (Mermaid). One deployable unit: a single Python process serves the REST API, the static React UI and the background workers; state lives in one database file plus an upload directory.

## Request lifecycle

1. **Upload** `POST /api/documents` (multipart, up to 50 files). Each file is streamed to disk in 1 MB chunks (size cap enforced while streaming), hashed (SHA-256), and its **type is detected from magic bytes**, not from the extension or client MIME type. Unsupported types / empty / oversized files are rejected per file; an identical file already stored returns the existing document (no double processing). Accepted files get a `documents` row (`queued`) and a `jobs` row, and the API answers **202** immediately.
2. **Queue** A worker atomically claims the oldest runnable job (`BEGIN IMMEDIATE` → no two workers get the same job), marks the document `processing`, and reports progress (`stage`, `progress 0..1`) plus timestamped `processing_events`.
3. **Read the content**
   * *PDF*: PDFium text layer per page. Pages with < 25 characters are rendered at 200 DPI and sent to OCR (page-level decision, so mixed PDFs work). Pages with side-by-side party blocks are re-read from word coordinates so the columns survive.
   * *Images (JPG/PNG/TIFF, multi-frame)*: EXIF orientation → grayscale → upscale → denoise → deskew (Hough) → adaptive threshold → Tesseract (`psm 6`, second `psm 4/Otsu` pass if weak). Line text keeps column gaps; per-page mean word confidence is stored.
   * *XLSX/XLS/CSV*: header row discovery (title rows skipped), synonym + fuzzy header mapping, invoice-level *and* line-level layouts, text/Excel dates, decimal-comma locales, UTF-8/BOM/Latin-1, `, ; tab |` delimiters, zip-bomb guard.
4. **Segment** PDFs/images into invoices (a new invoice starts when the invoice number changes, or on an unreadable-number "Page 1 of N" page), so a 1000-page file becomes hundreds of records.
5. **Extract** (`extraction/`): deterministic label-driven rules produce each field + confidence + evidence snippet. If required fields are weak or the arithmetic does not close, and an LLM key is configured, the LLM is consulted; its answer is **grounded** (each value must literally occur in the source) and merged field-by-field; disagreements are flagged, never silently resolved.
6. **Validate** (`validation.py`, pure functions) then **cross-check** (`consistency.py`, DB-level: duplicates and PDF↔Excel verification). Everything is stored in one transaction; counterpart records are re-evaluated too so both sides of a duplicate/cross pair stay in sync.
7. **Index** each invoice for search (FTS5 text + embedding vector).
8. **Review** The UI lists records with `review_status = needs_review`; the user corrects values (`PATCH`) → audit row in `corrections`, field marked `manual` with confidence 1.0, validation re-run; or approves.

## Components

| Module | Responsibility |
|---|---|
| `pipeline/detect.py` | magic-byte type detection, filename sanitising, zip-bomb check |
| `pipeline/pdf.py` | PDFium reading (process-wide lock: PDFium is not thread-safe), OCR fan-out, columnar re-read |
| `pipeline/ocr.py` | image preprocessing + Tesseract, pixel-bomb guard |
| `pipeline/spreadsheet.py` | spreadsheet parsing → invoices |
| `pipeline/router.py` | file → pages → segments → invoices |
| `extraction/rules.py` | the rule-based extractor (fields, tax lines, line-item tables) |
| `extraction/llm.py`, `grounding.py`, `extractor.py` | optional LLM, anti-hallucination guard, orchestration/merge |
| `validation.py`, `consistency.py` | single-record rules; cross-record rules |
| `services.py` | processing orchestration, persistence, corrections, read models |
| `queue.py` | durable job queue, retries, recovery |
| `search/` | embedders, FTS5 + vector index, rank fusion |
| `api/app.py` | REST endpoints, security middleware |

## Reliability behaviours

* **Retry policy**: only *transient* errors (OCR timeout, LLM 429/5xx, DB busy) are retried, with exponential backoff, max 3 attempts. Corrupt/unsupported files fail fast with a typed, user-readable message — never retried pointlessly.
* **Crash recovery**: on start-up every job left `running` is re-queued; a periodic sweep releases stale locks. Processing is idempotent (a document's previous results are replaced inside one transaction).
* **Isolation**: a failing page is recorded as `failed` and the rest of the document continues; a failing document never stops a worker (`worker loop` catches everything).
* **Bounded resources**: page, frame, pixel, upload-size and zip-expansion limits are configuration; memory stays flat on huge PDFs because pages are streamed and OCR batches are bounded.
