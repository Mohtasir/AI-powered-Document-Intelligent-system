-- DocIntel schema (SQLite dialect actually executed by the app; the PostgreSQL mapping is in docs/DATABASE.md)
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS documents (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    original_name   TEXT    NOT NULL,
    stored_name     TEXT    NOT NULL,             -- uuid on disk, never the client filename
    sha256          TEXT    NOT NULL,
    kind            TEXT    NOT NULL,             -- pdf | image | xlsx | xls | csv
    mime            TEXT,
    size_bytes      INTEGER,
    status          TEXT    NOT NULL DEFAULT 'queued',  -- queued | processing | completed | failed
    stage           TEXT,
    progress        REAL    NOT NULL DEFAULT 0,   -- 0..1
    page_count      INTEGER NOT NULL DEFAULT 0,
    invoice_count   INTEGER NOT NULL DEFAULT 0,
    error           TEXT,
    warnings        TEXT    NOT NULL DEFAULT '[]',
    attempts        INTEGER NOT NULL DEFAULT 0,
    processing_ms   INTEGER,
    created_at      TEXT    NOT NULL,
    updated_at      TEXT    NOT NULL,
    completed_at    TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_documents_sha256 ON documents(sha256);
CREATE INDEX IF NOT EXISTS ix_documents_status ON documents(status, created_at);

CREATE TABLE IF NOT EXISTS pages (
    document_id     INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    page_no         INTEGER NOT NULL,
    method          TEXT    NOT NULL,             -- text | ocr | sheet | failed
    text            TEXT    NOT NULL DEFAULT '',
    ocr_confidence  REAL,
    error           TEXT,
    PRIMARY KEY (document_id, page_no)
);

CREATE TABLE IF NOT EXISTS invoices (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id      INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    seq              INTEGER NOT NULL DEFAULT 0,  -- position inside the document
    page_start       INTEGER,
    page_end         INTEGER,
    source_kind      TEXT    NOT NULL,            -- document | sheet (cross-verification class)
    source_ref       TEXT,
    extraction_method TEXT,
    invoice_number   TEXT,
    invoice_key      TEXT,                        -- normalised number used for duplicate / cross checks
    invoice_date     TEXT,                        -- ISO yyyy-mm-dd
    supplier_name    TEXT,
    supplier_key     TEXT,
    customer_name    TEXT,
    subtotal         REAL,
    tax              REAL,
    total            REAL,
    currency         TEXT,
    discount         REAL,
    shipping         REAL,
    tax_rate         REAL,
    fields_meta      TEXT    NOT NULL DEFAULT '{}',  -- per-field confidence / evidence / source
    notes            TEXT    NOT NULL DEFAULT '[]',
    ocr_confidence   REAL,
    review_status    TEXT    NOT NULL DEFAULT 'needs_review',  -- ok | needs_review | corrected | approved
    cross_check      TEXT,                        -- matched | mismatch | unmatched (pdf<->sheet)
    reviewed_at      TEXT,
    created_at       TEXT    NOT NULL,
    updated_at       TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_invoices_doc      ON invoices(document_id);
CREATE INDEX IF NOT EXISTS ix_invoices_key      ON invoices(invoice_key);
CREATE INDEX IF NOT EXISTS ix_invoices_supplier ON invoices(supplier_key);
CREATE INDEX IF NOT EXISTS ix_invoices_date     ON invoices(invoice_date);
CREATE INDEX IF NOT EXISTS ix_invoices_review   ON invoices(review_status);

CREATE TABLE IF NOT EXISTS line_items (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_id  INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
    position    INTEGER NOT NULL,
    description TEXT,
    quantity    REAL,
    unit_price  REAL,
    amount      REAL,
    confidence  REAL
);
CREATE INDEX IF NOT EXISTS ix_line_items_invoice ON line_items(invoice_id);

CREATE TABLE IF NOT EXISTS validation_issues (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_id  INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
    code        TEXT    NOT NULL,
    severity    TEXT    NOT NULL,                 -- error | warning | info
    field       TEXT,
    message     TEXT    NOT NULL,
    details     TEXT,
    resolved    INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_issues_invoice ON validation_issues(invoice_id);
CREATE INDEX IF NOT EXISTS ix_issues_code    ON validation_issues(code);

CREATE TABLE IF NOT EXISTS processing_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    stage       TEXT    NOT NULL,
    level       TEXT    NOT NULL DEFAULT 'info',  -- info | ok | warn | error
    message     TEXT,
    duration_ms INTEGER,
    created_at  TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_events_doc ON processing_events(document_id, id);

CREATE TABLE IF NOT EXISTS corrections (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_id  INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
    field       TEXT    NOT NULL,
    old_value   TEXT,
    new_value   TEXT,
    actor       TEXT,
    created_at  TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id  INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    type         TEXT    NOT NULL DEFAULT 'process',
    status       TEXT    NOT NULL DEFAULT 'pending',   -- pending | running | done | failed
    attempts     INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    run_after    REAL    NOT NULL DEFAULT 0,
    locked_at    REAL,
    last_error   TEXT,
    created_at   TEXT    NOT NULL,
    updated_at   TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_jobs_claim ON jobs(status, run_after);

-- search ------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS chunks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    entity      TEXT    NOT NULL,                 -- invoice | document
    entity_id   INTEGER NOT NULL,
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    text        TEXT    NOT NULL,
    vec         BLOB    NOT NULL                  -- float32[dim], L2-normalised
);
CREATE INDEX IF NOT EXISTS ix_chunks_doc    ON chunks(document_id);
CREATE INDEX IF NOT EXISTS ix_chunks_entity ON chunks(entity, entity_id);

CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(
    title, body,
    entity UNINDEXED, entity_id UNINDEXED, document_id UNINDEXED,
    tokenize = 'porter unicode61 remove_diacritics 2'
);

CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
