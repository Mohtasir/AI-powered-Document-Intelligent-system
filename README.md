# DocIntel — AI-powered document intelligence for invoices

Upload invoices as **PDF, JPG, PNG, TIFF, XLSX, XLS or CSV** (digital, scanned, multi-page, multi-sheet, ≈1000-page files). The system extracts text (PDF text layer / OCR / spreadsheet parsing), pulls out **structured invoice data as JSON**, **validates** it (missing fields, arithmetic, duplicates, PDF↔PDF and PDF↔Excel cross-verification), routes doubtful records to **manual review**, and makes everything **searchable** through a REST API and a React web UI.

![architecture](docs/architecture.png)

## Highlights

| | |
|---|---|
| **Never invents data** | A field that is not in the document stays `null`. Every value carries a confidence score and the source snippet it was read from. Optional LLM output must be literally present in the source text or it is discarded (grounding guard). |
| **Validation** | `MISSING_FIELD`, `TOTAL_MISMATCH`, `SUBTOTAL_MISMATCH`, `LINE_ITEM_MISMATCH`, `DUPLICATE_INVOICE`(+`_CONFLICT`), `CROSS_SOURCE_MISMATCH` / `CROSS_VERIFIED`, `AMBIGUOUS_DATE`, `LOW_CONFIDENCE`, `OCR_QUALITY_LOW`, negative / future / invalid values … |
| **Background processing** | Upload returns `202` immediately; a durable DB-backed job queue runs OCR/extraction with retries + backoff, crash recovery and live progress. |
| **Search** | Filters (supplier, dates, totals, status, issue code…) + SQLite FTS5 keyword search + embedding search, fused (hybrid). |
| **Measured quality** | 123 automated tests; labeled-dataset evaluation (see below and [`docs/EVALUATION.md`](docs/EVALUATION.md)). |

### Measured results (synthetic labeled dataset, 140 files / ~320 invoices per run; full report in `docs/EVALUATION.md`)

| metric | result |
|---|---|
| Valid files processed successfully / corrupted files correctly rejected | **100% / 100%** (2 independent runs) |
| Field accuracy — all documents | **98.9%** (both runs); digital PDF / XLSX / XLS / CSV: **100%** |
| Field accuracy — templates never used for tuning (n=16 invoices) | 97.7% and 96.1% |
| Field accuracy — scans/images | clean ≈97%, moderate ≈95%, **poor ≈58%** |
| Values invented where the document has none | **0 / 8** (both runs) |
| Injected total/subtotal/line errors, duplicates, PDF↔Excel mismatches, missing fields detected | **100%** |
| Records with a wrong field that were sent to manual review | 86.7% / 88.2% (the rest: single-character OCR confusions in IDs/names) |
| 1000-page digital PDF | **44 s**, 810/810 invoices & totals correct, 221 MB peak RAM |
| Scanned PDF (OCR) | 1.4 s/page on 2 cores (≈23 min per 1000 pages — extrapolated) |
| Search hit@5 (hybrid) | 100% (typo-tolerant); API search latency ≈10 ms |

> **Honest caveats.** The dataset is *synthetic* (real invoices cannot be committed), so real-world accuracy will be lower. The optional LLM path and neural-embedding path are implemented and unit-tested with mocks but were **not evaluated against a live API**; all quoted numbers are for the offline rules + OCR configuration. See *Known limitations* below.

## Quick start

Requirements: Python ≥ 3.11, **Tesseract OCR** (`apt install tesseract-ocr` / `brew install tesseract`), Node ≥ 18 (UI build only).

```bash
make setup          # pip install -r backend/requirements-dev.txt
make ui             # builds frontend/dist (React + esbuild)
make run            # http://localhost:8000   (UI at /, API at /api, health at /api/health)
```

Docker: `docker compose up --build` (see `Dockerfile`, `docker-compose.yml`).

Try it: generate the sample files (`make dataset`) and drag the contents of `sample_data/dataset/` into the Upload tab — it includes clean PDFs, scans, images, spreadsheets, duplicates, a PDF↔Excel pair (`cross_*.pdf` + `cross_ledger.xlsx`), injected arithmetic errors and corrupted files.

### Tests, evaluation

```bash
make test           # 123 tests (~50 s): parsing, extraction, LLM (mocked), spreadsheets, PDF/OCR, validation, API, queue, security, failures
make eval           # labeled-dataset evaluation (2 seeds)  -> backend/eval/results/*.json
make stress         # 1000-page benchmark
make report         # regenerate docs/EVALUATION.md from the result files
```

### Configuration (environment variables, prefix `DOCINTEL_`; see `.env.example`)

`API_KEY` (enables auth), `RATE_LIMIT_PER_MIN`, `MAX_UPLOAD_MB`, `WORKER_THREADS`, `OCR_THREADS`, `OCR_LANG`, `DATE_ORDER` (DMY/MDY for ambiguous dates), `EXTRACTION_MODE` (`rules|hybrid|llm`; LLM only used when `ANTHROPIC_API_KEY` is set), `EMBEDDING_BACKEND=http` for a neural embedding endpoint.

## API in 60 seconds

```bash
curl -F files=@invoice.pdf -F files=@ledger.xlsx http://localhost:8000/api/documents      # 202, returns document ids
curl http://localhost:8000/api/documents/1                                                  # status, progress, events, invoices
curl http://localhost:8000/api/invoices?review_status=needs_review                          # review queue
curl "http://localhost:8000/api/search?q=consulting&mode=hybrid&min_total=1000"             # search + filters
curl -X PATCH http://localhost:8000/api/invoices/7 -H 'content-type: application/json' \
     -d '{"fields":{"invoice_date":"2026-03-04","total":1250.50}}'                          # manual correction -> re-validated
curl -X POST http://localhost:8000/api/documents/reprocess-failed                           # re-run failed jobs
```

Full reference: [`docs/API.md`](docs/API.md).

## Repository layout

```
backend/app/        config, db, models, services, queue, validation, consistency
  pipeline/         detect (magic bytes) · pdf · ocr · spreadsheet · router (segmentation)
  extraction/       parsing · rules · llm · grounding · extractor (orchestrator)
  search/           embed (hash / http) · index (FTS5 + vectors, rank fusion)
  api/app.py        REST API (Starlette)
backend/tests/      123 tests            backend/eval/   synthetic dataset, evaluation, benchmark, report generator
frontend/           React SPA (esbuild)  docs/           architecture, database, API, evaluation, design decisions, AI disclosure
```

## Documentation

* [Architecture](docs/ARCHITECTURE.md) · [Database schema](docs/DATABASE.md) · [API](docs/API.md)
* [Design decisions, security, scalability](docs/DESIGN_DECISIONS.md)
* [Evaluation report (measured)](docs/EVALUATION.md) · [Test results](docs/TEST_RESULTS.txt)
* [AI prompts and AI-assisted-development disclosure](docs/AI_DISCLOSURE.md)

## Known limitations

* Poor-quality scans (low DPI, heavy noise/rotation) are only ≈58% accurate; single-character OCR confusions in IDs or names are not detected by arithmetic checks.
* Rules are tuned for English invoices; other languages need label dictionaries and OCR language packs.
* Auth is a single shared API key (no users/roles); the rate limiter is in-process.
* SQLite + in-DB queue: ideal for one node; see *Scaling path* in `docs/DESIGN_DECISIONS.md` for PostgreSQL / Redis / pgvector.
* "Semantic" search uses an offline hashed n-gram embedder (typo/stem/synonym tolerant, not neural); plug in a real embedding endpoint for true semantic recall.
