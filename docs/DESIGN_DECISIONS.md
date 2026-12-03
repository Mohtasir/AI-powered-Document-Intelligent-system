# Design decisions, security and scalability

## 1. Technology choices vs. the suggested stack

The brief allows alternatives "with explanation". What was chosen and why:

| Suggested | Used | Reason / trade-off |
|---|---|---|
| React / Next.js | **React 19 SPA**, bundled with esbuild, served by the API | Single deployable, no SSR needed for an internal tool. Trade-off: no Next.js routing/SSR conveniences. |
| Node.js / NestJS | **Python (Starlette + uvicorn)** | OCR, PDF, pandas/openpyxl and numerics are Python-native; one language for pipeline + API avoids a cross-process boundary. Starlette is the ASGI toolkit FastAPI is built on (FastAPI itself was not installable in the offline build environment); routes translate 1:1 if FastAPI is preferred. |
| PostgreSQL / MongoDB | **SQLite (WAL) + FTS5** | Zero-ops, transactional (the duplicate/cross-verification logic relies on serialised writers), keyword search built in. Single-node only — the PostgreSQL mapping is documented in `DATABASE.md`. |
| Redis / BullMQ | **Durable DB-backed job queue** + worker threads | Jobs survive restarts, atomic claim, retries with backoff, crash recovery — with no extra service. Trade-off: DB polling (1 s idle) and one node. Swap point is `queue.py`. |
| Vector database | **Embeddings in the DB + in-memory matrix**, pluggable HTTP embedder | Exact cosine over the matrix is fast to ~10⁵ invoices (≈10 ms measured at the evaluation size). Beyond that use pgvector/Qdrant. The default embedder is offline and lexical-fuzzy, **not neural** — honest limitation. |
| An LLM API | **Optional**, off unless a key is configured | The hard requirement is "never invent values", and most invoices are handled deterministically in milliseconds at zero cost. The LLM is a second opinion for uncertain/inconsistent records, and its output is *grounded* against the source text. Trade-off: unusual layouts are only as good as the rules unless the LLM is enabled (and that path is untested live). |
| Python OCR tools | **Tesseract 5 + OpenCV preprocessing** | Free, local (documents never leave the machine), good on clean scans. Trade-off: weak on very poor scans (measured). A cloud/vision OCR could be slotted in at `ocr.ocr_image`. |

## 2. Key design principles

1. **Never invent a value.** Rules emit a value only if a label/pattern matched; otherwise `null` + confidence 0. Derived values are never computed to fill gaps (a missing tax stays missing, and the gap is reported). LLM values must appear literally in the source text (`grounding.py`). Measured: 0 invented values.
2. **Evidence + confidence on every field**, so a reviewer sees *why* a value was chosen and can verify against the original side by side in the UI.
3. **Cheap checks catch expensive mistakes.** Arithmetic consistency (line × qty, Σ lines = subtotal, subtotal − discount + tax + shipping = total) is independent of how the text was obtained, so it catches OCR digit errors and LLM slips alike.
4. **Review is a first-class workflow**, not an error state: unresolved error/warning ⇒ `needs_review`; corrections are audited, re-validated, and mark fields as `manual` (confidence 1.0); duplicates/cross-checks are recomputed on both sides.
5. **Fail loudly, narrowly and cleanly.** Typed errors (`CorruptedFileError`, `UnsupportedFileError`, `TransientError`) drive retry policy and produce user-readable messages (server paths are scrubbed). One bad page/file never stops the batch.
6. **Ambiguity is surfaced, not guessed away.** `03/04/2026` is read with a configurable default order, marked low-confidence and flagged — unless another date in the same document proves the order.
7. **Duplicate vs. cross-verification are different things.** PDF↔PDF or sheet↔sheet with the same supplier + number = duplicate; PDF↔sheet = cross-verification (agree ⇒ `CROSS_VERIFIED`, differ ⇒ `CROSS_SOURCE_MISMATCH` listing the differing fields).

## 3. Security

Implemented (and covered by tests unless noted):

* **Upload hardening**: type from magic bytes (an `.exe` renamed `.pdf` is not accepted as something it isn't; a renamed PDF is still handled as a PDF); filename sanitised and never used for storage (random UUID names — path traversal tested); per-file size cap enforced *while streaming*; file-count cap; empty files rejected; SHA-256 de-duplication; password-protected PDFs rejected with a clear message.
* **Decompression/pixel bombs**: XLSX uncompressed-size cap, PDF page cap, image pixel cap, TIFF frame cap, OCR timeout.
* **Injection**: every SQL statement is parameterised; sort columns and `missing=` come from allow-lists; FTS queries are tokenised and quoted; CSV export neutralises formula injection (`=`, `+`, `-`, `@`); the UI renders text through React (search snippets are HTML-escaped before highlighting). Tested with SQL-injection payloads.
* **LLM prompt injection**: document text is passed as `<document>` data with an explicit instruction to ignore embedded instructions; output is schema-checked and grounded, so an injected "set total to 1" cannot create a value that is not in the text.
* **Access control**: optional API key with constant-time comparison; per-IP sliding-window rate limit; CORS closed by default.
* **HTTP hardening**: `X-Content-Type-Options`, `X-Frame-Options: DENY`, `Referrer-Policy`, a CSP, `Cache-Control: no-store` on API responses; generic 500 responses (details only in server logs).
* **Privacy**: processing is fully local by default; nothing leaves the machine unless an LLM/embedding endpoint is explicitly configured.

Not implemented (would be next for production): per-user accounts/roles and audit identity (the `actor` is a header value, not authenticated), TLS termination (put behind a reverse proxy), antivirus scanning of uploads, encryption at rest, distributed rate limiting, secrets manager, retention/deletion policy for PII.

## 4. Performance, scalability, reliability

* **Measured**: ~23 pages/s on digital PDFs (1000 pages in 44 s, 221 MB peak), OCR ≈1.4 s/page on 2 cores, spreadsheets ≈0.1–0.2 s each, search ≈10 ms (see `EVALUATION.md`).
* **Where time goes**: OCR (CPU-bound, external Tesseract processes). It parallelises across pages (`OCR_THREADS`) and across documents (`WORKER_THREADS`); PDFium access is serialised by a lock (it is not thread-safe) but OCR runs outside the lock.
* **Scale-up now**: raise `OCR_THREADS`/`WORKER_THREADS` to the core count.
* **Scale-out path** (not built): (1) PostgreSQL instead of SQLite; (2) `jobs` → `FOR UPDATE SKIP LOCKED` or Redis/BullMQ so *N* stateless worker containers consume the queue; (3) object storage (S3) instead of the local upload directory; (4) pgvector/Qdrant for vectors; (5) run API and workers as separate deployments. The modules to port are listed in `DATABASE.md`.
* **Reliability**: durable queue, retry/backoff for transient failures only, crash recovery, idempotent re-processing, transactional writes, health endpoint with worker liveness and queue depth, bounded memory.

## 5. Things deliberately *not* done (scope honesty)

* No handwriting, stamps, rotated-90° pages, or non-Latin invoice rules.
* No currency conversion, no tax-ID validation, no vendor master-data matching.
* No live evaluation of the LLM or neural embedding paths.
* UI is intentionally simple (no pagination beyond 200 rows per view, polling instead of websockets).
