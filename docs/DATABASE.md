# Database design

![ERD](erd.png)

Executed schema: [`backend/app/schema.sql`](../backend/app/schema.sql) (SQLite, WAL mode, foreign keys on). Source of the diagram: `erd.mmd`.

| Table | Purpose |
|---|---|
| `documents` | one row per uploaded file: metadata (name, uuid storage name, sha256 **unique**, kind, size), `status` (`queued/processing/completed/failed`), `stage`, `progress`, `error`, `warnings`, `attempts`, `processing_ms` |
| `pages` | **extracted text** per page (`method` = text/ocr/sheet/failed, OCR confidence) — PK `(document_id, page_no)` |
| `invoices` | **structured result**: core fields, `invoice_key` / `supplier_key` (normalised, for duplicate & cross checks), `fields_meta` JSON (per-field confidence, evidence snippet, source rules/llm/sheet/manual), `notes`, `review_status`, `cross_check`, page range / sheet row reference |
| `line_items` | line items with confidence |
| `validation_issues` | **validation errors**: `code`, `severity` (error/warning/info), `field`, `message`, `details` JSON, `resolved` |
| `corrections` | audit trail of manual edits (field, old, new, actor, time) |
| `processing_events` | **processing history** per document: stage, level, message, duration |
| `jobs` | durable background queue: status, attempts, `run_after` (backoff), `locked_at` (crash recovery) |
| `chunks` | embedding vectors (float32 BLOB, L2-normalised) for semantic search |
| `fts` | FTS5 virtual table (porter + unicode61, diacritics folded) for keyword search |
| `meta` | counters (search index version → in-memory vector matrix cache invalidation) |

**Key indexes**: `documents(sha256) UNIQUE`, `documents(status, created_at)`, `invoices(invoice_key)`, `invoices(supplier_key)`, `invoices(invoice_date)`, `invoices(review_status)`, `jobs(status, run_after)`, FKs on every child table. Deleting a document cascades to everything derived from it.

**Money** is stored as `REAL` for convenience of filtering/sorting; *all arithmetic is done in `Decimal`* in Python with a 0.02 tolerance, so float representation never decides a validation outcome.

## Search

* **Keyword**: FTS5 `bm25` ranking (title weighted ×5), prefix matching, AND-first then OR fallback, snippets with highlights.
* **Semantic**: cosine similarity over `chunks.vec` (matrix cached in memory, invalidated by `meta.search_version`). Default embedder is an offline hashed word + character-trigram model with stemming and an invoice-domain synonym list (typo-tolerant, **not neural**); `DOCINTEL_EMBEDDING_BACKEND=http` swaps in any OpenAI-compatible embeddings endpoint.
* **Hybrid**: reciprocal-rank fusion of both. All structured filters (supplier, dates, totals, currency, status, issue code, missing field…) are applied on top.

## PostgreSQL / vector-DB mapping (production path)

| SQLite | PostgreSQL |
|---|---|
| `INTEGER PRIMARY KEY AUTOINCREMENT` | `BIGINT GENERATED ALWAYS AS IDENTITY` |
| `REAL` money | `NUMERIC(18,4)` |
| TEXT JSON columns | `JSONB` (+ GIN where queried) |
| `fts` FTS5 | `tsvector` column + GIN index, `ts_rank_cd` |
| `chunks.vec` BLOB + in-memory matrix | `pgvector` `vector(n)` + HNSW index (or Qdrant/Milvus) |
| `jobs` table claim via `BEGIN IMMEDIATE` | `SELECT … FOR UPDATE SKIP LOCKED` (or Redis/BullMQ) |
| timestamps as ISO text | `TIMESTAMPTZ` |

The data-access code is concentrated in `db.py`, `services.py`, `consistency.py`, `queue.py` and `search/index.py`; those are the only modules to port.
