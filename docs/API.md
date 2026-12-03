# REST API reference

Base path `/api`. JSON everywhere. If `DOCINTEL_API_KEY` is set, send `X-API-Key: <key>` on every call except `/api/health`.
Errors: `{"error": {"code": "...", "message": "...", ...}}` with the proper HTTP status (400 bad request/filter, 401, 404, 409 busy, 413 too large, 415, 422 rejected values, 429 rate limited).

## Documents & processing

| Method & path | Description |
|---|---|
| `POST /documents` | multipart `files` (1–50). **202**. Per-file result: `queued` (+`document_id`, `kind`), `duplicate_file` (identical content already stored), or `rejected` (+`error`). |
| `GET /documents?status=&kind=&q=&limit=&offset=` | list with filters |
| `GET /documents/{id}` | status, stage, **progress**, error, warnings, attempts, job info, `events` (processing history), `invoices` |
| `GET /documents/{id}/pages?from=&to=` | extracted text per page (method, OCR confidence) |
| `GET /documents/{id}/file` | original file (inline for PDF/images) |
| `POST /documents/{id}/reprocess` | re-queue a failed/completed document (409 if already running) |
| `POST /documents/reprocess-failed` | re-queue **all failed** documents |
| `DELETE /documents/{id}` | delete document, derived data, file; counterpart duplicate/cross flags are recomputed |

## Extracted results

| Method & path | Description |
|---|---|
| `GET /invoices` | list. Filters: `review_status`, `supplier`, `customer`, `invoice_number` (substring), `currency`, `document_id`, `source_kind` (document/sheet), `date_from`, `date_to`, `min_total`, `max_total`, `issue_code`, `has_issues=1`, `missing=<field>`; `sort` (id, created_at, invoice_date, total, supplier_name, invoice_number), `order`, `limit` (≤500), `offset` |
| `GET /invoices/{id}` | full record (below) incl. `issues`, `corrections`, `document` |
| `PATCH /invoices/{id}` | **manual correction** `{"fields": {...}, "line_items": [...]}`; editable: invoice_number, invoice_date (ISO), supplier_name, customer_name, subtotal, tax, total, currency (ISO 4217), discount, shipping. 422 with per-field messages on bad input. Re-runs validation + duplicate/cross checks. |
| `POST /invoices/{id}/approve` | mark reviewed; resolves open issues |
| `POST /invoices/{id}/revalidate` | recompute all validation |
| `GET /reconciliation` | PDF↔Excel summary: matched, mismatched, documents without ledger row, ledger rows without document |
| `GET /export/invoices.csv` | CSV (same filters as `/invoices`; formula-injection safe) |

### Invoice JSON

```json
{
  "id": 7, "document_id": 3, "page_start": 1, "page_end": 2, "source_kind": "document", "extraction_method": "rules",
  "invoice_number": "INV-2026-0136", "invoice_date": "2026-03-23",
  "supplier_name": "Harbor Marine Parts LLC", "customer_name": "Initech Solutions Ltd",
  "subtotal": 3337.84, "tax": 333.78, "total": 3671.62, "currency": "USD", "discount": null, "shipping": null,
  "line_items": [{"position": 0, "description": "Laptop stand", "quantity": 3, "unit_price": 47.52, "amount": 142.56, "confidence": 0.85}],
  "confidence": {"invoice_number": 0.95, "total": 0.93},
  "evidence": {"total": "Total $3,671.62"},
  "field_sources": {"total": "rules"},
  "missing_fields": [], "uncertain_fields": [],
  "review_status": "ok", "cross_check": null,
  "issue_counts": {"error": 0, "warning": 0, "info": 0},
  "issues": [{"code": "TOTAL_MISMATCH", "severity": "error", "field": "total", "message": "...", "details": {"expected": 3671.62, "actual": 3700.0}, "resolved": 0}]
}
```

`null` always means *not found in the document*. `review_status`: `ok` · `needs_review` · `corrected` · `approved`.

## Search

`GET /search?q=<text>&mode=hybrid|keyword|semantic&<any /invoices filter>&limit=&offset=` → items with `score` and a highlighted `snippet` (`[[match]]`). Without `q` it behaves as `/invoices`. Documents with no extractable invoice are also searchable by their text.

## Operations

`GET /health` (no auth; DB, worker liveness, queue depth, LLM on/off) · `GET /stats` (document/invoice counts, success rate, mean time, open issues by code, by file type).

## Validation codes

| Code | Severity | Meaning |
|---|---|---|
| `MISSING_FIELD` | error (invoice_number, invoice_date, supplier_name, total) / warning (customer_name, currency, subtotal, tax-with-gap) | not found in the document |
| `TOTAL_MISMATCH` | error | `subtotal − discount + tax + shipping ≠ total` (tolerance 0.02) |
| `SUBTOTAL_MISMATCH` | error | sum of line amounts ≠ subtotal |
| `LINE_ITEM_MISMATCH` | error | `quantity × unit price ≠ amount` |
| `DUPLICATE_INVOICE` / `DUPLICATE_INVOICE_CONFLICT` | error | same supplier + invoice number in two documents of the same class (identical values / differing values) |
| `CROSS_SOURCE_MISMATCH` / `CROSS_VERIFIED` | error / info | PDF-or-image record vs spreadsheet row for the same invoice: values differ / agree |
| `AMBIGUOUS_DATE`, `INVALID_DATE`, `FUTURE_DATE` | warning / error / warning | `03/04/2026`-style ambiguity; impossible date; date after today |
| `INVALID_CURRENCY`, `NEGATIVE_AMOUNT` | error | not an ISO 4217 code; negative amount on a non-credit-note |
| `TAX_RATE_MISMATCH`, `TAX_RATE_UNUSUAL`, `NO_TOTALS` | warning | stated rate disagrees with tax amount; effective rate outside 0–35%; items but no totals |
| `LOW_CONFIDENCE`, `OCR_QUALITY_LOW`, `EXTRACTOR_CONFLICT` | warning | field below 0.75 confidence; mean OCR confidence < 60%; rules and LLM disagree |
| `TAX_ABSENT`, `NO_LINE_ITEMS`, `UNGROUNDED_VALUE_DROPPED` | info | informational |

Any unresolved *error* or *warning* ⇒ `needs_review`.
