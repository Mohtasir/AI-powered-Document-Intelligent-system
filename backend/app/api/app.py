"""REST API (Starlette / ASGI). Thin layer over ``Services``; all heavy work runs in the
background queue so upload requests return immediately (HTTP 202)."""
from __future__ import annotations

import csv
import hashlib
import hmac
import io
import json
import logging
import re
import shutil
import threading
import time
import uuid
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from pathlib import Path

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from ..config import Settings
from ..db import Database, now
from ..pipeline.detect import MIME, check_xlsx_safety, detect_kind, sanitize_filename
from ..queue import JobQueue
from ..search.embed import make_embedder
from ..search.index import SearchIndex
from ..services import Services

log = logging.getLogger("docintel.api")
ALLOWED_SORT = {"created_at": "i.created_at", "invoice_date": "i.invoice_date", "total": "i.total",
                "supplier_name": "i.supplier_name", "invoice_number": "i.invoice_number", "id": "i.id"}
VALID_REVIEW = {"ok", "needs_review", "corrected", "approved"}


class RateLimiter:
    """Sliding window per client; protects the API from accidental floods (use a gateway in prod)."""

    def __init__(self, per_min: int):
        self.per_min, self.hits, self.lock = per_min, defaultdict(deque), threading.Lock()

    def allow(self, key: str) -> bool:
        if self.per_min <= 0:
            return True
        t = time.time()
        with self.lock:
            q = self.hits[key]
            while q and q[0] < t - 60:
                q.popleft()
            if len(q) >= self.per_min:
                return False
            q.append(t)
            return True


class AppState:
    def __init__(self, cfg: Settings):
        self.cfg = cfg
        cfg.upload_dir.mkdir(parents=True, exist_ok=True)
        self.db = Database(cfg.db_path)
        self.index = SearchIndex(self.db, make_embedder(cfg))
        self.svc = Services(cfg, self.db, self.index)
        self.queue = JobQueue(cfg, self.db, self.svc)
        self.limiter = RateLimiter(cfg.rate_limit_per_min)
        self.started = time.time()


def err(status: int, code: str, message: str, **extra):
    return JSONResponse({"error": {"code": code, "message": message, **extra}}, status_code=status)


def create_app(cfg: Settings | None = None, start_workers: bool = True) -> Starlette:
    cfg = cfg or Settings.from_env()
    st = AppState(cfg)

    # ------------------------------------------------------------------ middleware
    async def guard(request: Request, call_next):
        path = request.url.path
        if path.startswith("/api") and path != "/api/health":
            if cfg.api_key:
                given = request.headers.get("x-api-key", "")
                if not hmac.compare_digest(given.encode(), cfg.api_key.encode()):
                    return err(401, "unauthorized", "Missing or invalid X-API-Key header")
            ip = request.client.host if request.client else "?"
            if not st.limiter.allow(ip):
                return JSONResponse({"error": {"code": "rate_limited", "message": "Too many requests"}}, status_code=429,
                                    headers={"Retry-After": "30"})
        try:
            resp = await call_next(request)
        except Exception:  # noqa: BLE001
            log.exception("unhandled error on %s", path)
            return err(500, "internal_error", "Unexpected server error")
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        resp.headers.setdefault("Content-Security-Policy",
                                "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'")
        if path.startswith("/api"):
            resp.headers.setdefault("Cache-Control", "no-store")
        return resp

    from starlette.middleware.base import BaseHTTPMiddleware
    middleware = [Middleware(BaseHTTPMiddleware, dispatch=guard)]
    if cfg.cors_origins:
        middleware.append(Middleware(CORSMiddleware, allow_origins=[o.strip() for o in cfg.cors_origins.split(",")],
                                     allow_methods=["GET", "POST", "PATCH", "DELETE"], allow_headers=["x-api-key", "content-type"]))

    # ------------------------------------------------------------------ helpers
    def int_arg(request, name, default, lo=0, hi=10_000):
        try:
            return max(lo, min(hi, int(request.query_params.get(name, default))))
        except ValueError:
            return default

    def doc_row(doc_id):
        return st.db.one("SELECT * FROM documents WHERE id=?", (doc_id,))

    async def json_body(request):
        try:
            b = await request.json()
            return b if isinstance(b, dict) else None
        except Exception:  # noqa: BLE001
            return None

    # ------------------------------------------------------------------ health
    async def health(request):
        try:
            st.db.one("SELECT 1")
            q = st.db.one("SELECT SUM(status='pending') p, SUM(status='running') r, SUM(status='failed') f FROM jobs")
            workers = sum(t.is_alive() for t in st.queue._threads)
            return JSONResponse({"status": "ok", "uptime_s": int(time.time() - st.started), "workers_alive": workers,
                                 "jobs": {"pending": q["p"] or 0, "running": q["r"] or 0, "failed": q["f"] or 0},
                                 "llm_enabled": bool(cfg.llm_api_key) and cfg.extraction_mode != "rules",
                                 "extraction_mode": cfg.extraction_mode if cfg.llm_api_key else "rules"})
        except Exception as e:  # noqa: BLE001
            return JSONResponse({"status": "degraded", "detail": str(e)}, status_code=503)

    # ------------------------------------------------------------------ upload
    async def upload(request: Request):
        ctype = request.headers.get("content-type", "")
        if "multipart/form-data" not in ctype:
            return err(415, "unsupported_media_type", "Send multipart/form-data with one or more 'files' parts")
        try:
            clen = int(request.headers.get("content-length", "0"))
        except ValueError:
            clen = 0
        cap = cfg.max_upload_mb * 1024 * 1024
        if clen > cap * cfg.max_files_per_request:
            return err(413, "payload_too_large", "Request body is too large")
        try:
            form = await request.form(max_files=cfg.max_files_per_request, max_fields=50)
        except Exception as e:  # noqa: BLE001
            return err(400, "bad_multipart", f"Could not parse upload: {e}")
        files = [v for k, v in form.multi_items() if hasattr(v, "filename") and v.filename is not None]
        if not files:
            return err(400, "no_files", "No files were provided (use the 'files' field)")
        if len(files) > cfg.max_files_per_request:
            return err(413, "too_many_files", f"At most {cfg.max_files_per_request} files per request")
        results = []
        for f in files:
            results.append(await _ingest(f))
        accepted = [r for r in results if r["status"] in ("queued", "duplicate_file")]
        code = 202 if accepted else 400
        return JSONResponse({"results": results, "accepted": len(accepted), "rejected": len(results) - len(accepted)}, status_code=code)

    async def _ingest(f) -> dict:
        name = sanitize_filename(f.filename)
        tmp = cfg.upload_dir / f".tmp-{uuid.uuid4().hex}"
        h, size, cap = hashlib.sha256(), 0, cfg.max_upload_mb * 1024 * 1024
        try:
            with open(tmp, "wb") as out:
                while True:
                    chunk = await f.read(1024 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > cap:
                        return {"filename": name, "status": "rejected", "error": f"File exceeds {cfg.max_upload_mb} MB limit"}
                    h.update(chunk)
                    out.write(chunk)
            if size == 0:
                return {"filename": name, "status": "rejected", "error": "File is empty"}
            with open(tmp, "rb") as fh:
                head = fh.read(16)
            kind = detect_kind(head, name)
            if kind is None:
                return {"filename": name, "status": "rejected",
                        "error": "Unsupported file type (allowed: PDF, JPG, PNG, TIFF, XLSX, XLS, CSV)"}
            digest = h.hexdigest()
            existing = st.db.one("SELECT id, status FROM documents WHERE sha256=?", (digest,))
            if existing:
                return {"filename": name, "status": "duplicate_file", "document_id": existing["id"],
                        "message": "An identical file was already uploaded; returning the existing document"}
            stored = f"{uuid.uuid4().hex}.{kind}"
            shutil.move(str(tmp), cfg.upload_dir / stored)
            t = now()
            try:
                with st.db.tx():
                    cur = st.db.x("INSERT INTO documents(original_name,stored_name,sha256,kind,mime,size_bytes,status,stage,created_at,updated_at) "
                                  "VALUES(?,?,?,?,?,?,?,?,?,?)", (name, stored, digest, kind, MIME.get(kind), size, "queued", "queued", t, t))
                    doc_id = cur.lastrowid
                    st.svc.event(doc_id, "uploaded", "info", f"{size} bytes, detected as {kind}")
            except Exception:  # unique race on sha256
                (cfg.upload_dir / stored).unlink(missing_ok=True)
                ex = st.db.one("SELECT id FROM documents WHERE sha256=?", (digest,))
                return {"filename": name, "status": "duplicate_file", "document_id": ex["id"] if ex else None}
            st.queue.enqueue(doc_id)
            return {"filename": name, "status": "queued", "document_id": doc_id, "kind": kind}
        finally:
            tmp.unlink(missing_ok=True)

    # ------------------------------------------------------------------ documents
    async def list_documents(request: Request):
        where, args = [], []
        s = request.query_params.get("status")
        if s:
            if s not in ("queued", "processing", "completed", "failed"):
                return err(400, "bad_filter", "status must be queued|processing|completed|failed")
            where.append("status=?")
            args.append(s)
        k = request.query_params.get("kind")
        if k:
            where.append("kind=?")
            args.append(k)
        q = request.query_params.get("q")
        if q:
            where.append("original_name LIKE ? ESCAPE '\\'")
            args.append("%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
        w = ("WHERE " + " AND ".join(where)) if where else ""
        limit, offset = int_arg(request, "limit", 50, 1, 500), int_arg(request, "offset", 0)
        total = st.db.one(f"SELECT COUNT(*) c FROM documents {w}", args)["c"]
        rows = st.db.q(f"SELECT * FROM documents {w} ORDER BY id DESC LIMIT ? OFFSET ?", (*args, limit, offset))
        return JSONResponse({"total": total, "items": [st.svc.doc_json(r) for r in rows]})

    async def get_document(request: Request):
        did = int(request.path_params["id"])
        r = doc_row(did)
        if not r:
            return err(404, "not_found", "Document not found")
        d = st.svc.doc_json(r)
        d["invoices"] = [st.svc.invoice_json(i) for i in st.db.q("SELECT * FROM invoices WHERE document_id=? ORDER BY seq", (did,))]
        d["events"] = [dict(e) for e in st.db.q("SELECT stage, level, message, duration_ms, created_at FROM processing_events WHERE document_id=? ORDER BY id", (did,))]
        job = st.db.one("SELECT status, attempts, max_attempts, last_error FROM jobs WHERE document_id=? ORDER BY id DESC LIMIT 1", (did,))
        d["job"] = dict(job) if job else None
        return JSONResponse(d)

    async def document_pages(request: Request):
        did = int(request.path_params["id"])
        if not doc_row(did):
            return err(404, "not_found", "Document not found")
        a = int_arg(request, "from", 1, 1, 10**7)
        b = int_arg(request, "to", a + 49, a, a + 199)
        rows = st.db.q("SELECT page_no, method, text, ocr_confidence, error FROM pages WHERE document_id=? AND page_no BETWEEN ? AND ? ORDER BY page_no", (did, a, b))
        return JSONResponse({"pages": [dict(r) for r in rows]})

    async def download_document(request: Request):
        did = int(request.path_params["id"])
        r = doc_row(did)
        if not r:
            return err(404, "not_found", "Document not found")
        p = cfg.upload_dir / r["stored_name"]
        if not p.exists():
            return err(410, "gone", "Original file is no longer stored")
        inline = r["kind"] in ("pdf", "image")
        return FileResponse(p, media_type=("application/pdf" if r["kind"] == "pdf" else None), filename=r["original_name"],
                            content_disposition_type="inline" if inline else "attachment")

    async def delete_document(request: Request):
        did = int(request.path_params["id"])
        r = doc_row(did)
        if not r:
            return err(404, "not_found", "Document not found")
        if r["status"] == "processing":
            return err(409, "busy", "Document is being processed; try again when it finishes")
        with st.db.tx():
            ids = [x["id"] for x in st.db.q("SELECT id FROM invoices WHERE document_id=?", (did,))]
            from .. import consistency
            counter = set()
            for i in ids:
                inv = st.db.one("SELECT * FROM invoices WHERE id=?", (i,))
                counter |= {c["id"] for c in consistency.counterparts(st.db, inv)}
            st.index.remove_document(did)
            st.db.x("DELETE FROM jobs WHERE document_id=?", (did,))
            st.db.x("DELETE FROM documents WHERE id=?", (did,))
            for c in counter - set(ids):
                if st.db.one("SELECT 1 FROM invoices WHERE id=?", (c,)):
                    consistency.refresh(st.db, c, cfg)
                    consistency.recompute_status(st.db, c)
        (cfg.upload_dir / r["stored_name"]).unlink(missing_ok=True)
        return JSONResponse({"deleted": did})

    def _requeue(did):
        with st.db.tx():
            st.db.x("UPDATE documents SET status='queued', stage='requeued', error=NULL, progress=0, attempts=0, updated_at=? WHERE id=?", (now(), did))
            st.db.x("DELETE FROM jobs WHERE document_id=? AND status IN ('failed','done')", (did,))
            st.svc.event(did, "reprocess", "info", "re-queued by user")
        st.queue.enqueue(did)

    async def reprocess(request: Request):
        did = int(request.path_params["id"])
        r = doc_row(did)
        if not r:
            return err(404, "not_found", "Document not found")
        if r["status"] in ("queued", "processing"):
            return err(409, "busy", f"Document is already {r['status']}")
        _requeue(did)
        return JSONResponse({"document_id": did, "status": "queued"}, status_code=202)

    async def reprocess_failed(request: Request):
        ids = [r["id"] for r in st.db.q("SELECT id FROM documents WHERE status='failed'")]
        for i in ids:
            _requeue(i)
        return JSONResponse({"requeued": ids, "count": len(ids)}, status_code=202)

    # ------------------------------------------------------------------ invoices
    def _invoice_filters(request):
        qp = request.query_params
        where, args = [], []
        def eq(col, key):
            v = qp.get(key)
            if v:
                where.append(f"{col}=?")
                args.append(v)
        eq("i.review_status", "review_status")
        eq("i.currency", "currency")
        eq("i.document_id", "document_id")
        eq("i.source_kind", "source_kind")
        if qp.get("supplier"):
            where.append("i.supplier_name LIKE ? ESCAPE '\\'")
            args.append("%" + re.sub(r"([\\%_])", r"\\\1", qp["supplier"]) + "%")
        if qp.get("customer"):
            where.append("i.customer_name LIKE ? ESCAPE '\\'")
            args.append("%" + re.sub(r"([\\%_])", r"\\\1", qp["customer"]) + "%")
        if qp.get("invoice_number"):
            where.append("i.invoice_number LIKE ? ESCAPE '\\'")
            args.append("%" + re.sub(r"([\\%_])", r"\\\1", qp["invoice_number"]) + "%")
        for key, col, op in (("date_from", "i.invoice_date", ">="), ("date_to", "i.invoice_date", "<="),
                             ("min_total", "i.total", ">="), ("max_total", "i.total", "<=")):
            v = qp.get(key)
            if v:
                try:
                    args.append(float(v) if "total" in key else v)
                except ValueError:
                    raise ValueError(f"{key} is invalid")
                where.append(f"{col}{op}?")
        if qp.get("issue_code"):
            where.append("EXISTS (SELECT 1 FROM validation_issues v WHERE v.invoice_id=i.id AND v.code=? AND v.resolved=0)")
            args.append(qp["issue_code"])
        if qp.get("has_issues") in ("1", "true"):
            where.append("EXISTS (SELECT 1 FROM validation_issues v WHERE v.invoice_id=i.id AND v.resolved=0 AND v.severity IN ('error','warning'))")
        if qp.get("missing"):
            col = qp["missing"]
            if col not in {"invoice_number", "invoice_date", "supplier_name", "customer_name", "subtotal", "tax", "total", "currency"}:
                raise ValueError("missing must be a core field name")
            where.append(f"i.{col} IS NULL")
        rs = qp.get("review_status")
        if rs and rs not in VALID_REVIEW:
            raise ValueError("review_status invalid")
        return where, args

    async def list_invoices(request: Request):
        try:
            where, args = _invoice_filters(request)
        except ValueError as e:
            return err(400, "bad_filter", str(e))
        sort = ALLOWED_SORT.get(request.query_params.get("sort", "id"), "i.id")
        order = "ASC" if request.query_params.get("order", "desc").lower() == "asc" else "DESC"
        limit, offset = int_arg(request, "limit", 50, 1, 500), int_arg(request, "offset", 0)
        w = ("WHERE " + " AND ".join(where)) if where else ""
        total = st.db.one(f"SELECT COUNT(*) c FROM invoices i {w}", args)["c"]
        rows = st.db.q(f"SELECT i.* FROM invoices i {w} ORDER BY {sort} {order}, i.id DESC LIMIT ? OFFSET ?", (*args, limit, offset))
        return JSONResponse({"total": total, "items": [st.svc.invoice_json(r) for r in rows]})

    async def get_invoice(request: Request):
        d = st.svc.get_invoice(int(request.path_params["id"]))
        return JSONResponse(d) if d else err(404, "not_found", "Invoice not found")

    async def patch_invoice(request: Request):
        iid = int(request.path_params["id"])
        body = await json_body(request)
        if body is None or not ({"fields", "line_items"} & set(body)):
            return err(400, "bad_request", "Body must be JSON: {\"fields\": {...}, \"line_items\": [...]}")
        if body.get("fields") is not None and not isinstance(body["fields"], dict):
            return err(400, "bad_request", "'fields' must be an object")
        if body.get("line_items") is not None and not (isinstance(body["line_items"], list) and all(isinstance(x, dict) for x in body["line_items"])):
            return err(400, "bad_request", "'line_items' must be a list of objects")
        if body.get("line_items") is not None and len(body["line_items"]) > 5000:
            return err(400, "bad_request", "Too many line items")
        try:
            out = st.svc.apply_corrections(iid, body.get("fields"), body.get("line_items"), actor=request.headers.get("x-actor", "user")[:80])
        except KeyError:
            return err(404, "not_found", "Invoice not found")
        except ValueError as e:
            try:
                details = json.loads(str(e))
            except Exception:  # noqa: BLE001
                details = {"_": str(e)}
            return err(422, "validation_failed", "Some values were rejected", fields=details)
        return JSONResponse(out)

    async def approve_invoice(request: Request):
        iid = int(request.path_params["id"])
        if not st.db.one("SELECT 1 FROM invoices WHERE id=?", (iid,)):
            return err(404, "not_found", "Invoice not found")
        return JSONResponse(st.svc.approve(iid, actor=request.headers.get("x-actor", "user")[:80]))

    async def revalidate(request: Request):
        iid = int(request.path_params["id"])
        if not st.db.one("SELECT 1 FROM invoices WHERE id=?", (iid,)):
            return err(404, "not_found", "Invoice not found")
        from .. import consistency
        with st.db.tx():
            st.svc._validate_and_store_issues(iid)
            consistency.refresh(st.db, iid, cfg)
            consistency.recompute_status(st.db, iid)
        return JSONResponse(st.svc.get_invoice(iid))

    # ------------------------------------------------------------------ search
    async def search(request: Request):
        qp = request.query_params
        q = (qp.get("q") or "").strip()
        mode = qp.get("mode", "hybrid")
        if mode not in ("hybrid", "keyword", "semantic"):
            return err(400, "bad_filter", "mode must be hybrid|keyword|semantic")
        try:
            where, args = _invoice_filters(request)
        except ValueError as e:
            return err(400, "bad_filter", str(e))
        limit, offset = int_arg(request, "limit", 20, 1, 100), int_arg(request, "offset", 0)
        if not q:  # pure structured filtering
            return await list_invoices(request)
        if mode == "keyword":
            hits = [(e, i, s, sn) for e, i, s, sn in st.index.keyword(q, 500)]
        elif mode == "semantic":
            hits = [(e, i, s, "") for e, i, s in st.index.semantic(q, 500)]
        else:
            hits = st.index.hybrid(q, 500)
        inv_hits = [(i, s, sn) for e, i, s, sn in hits if e == "invoice"]
        doc_hits = [(i, s, sn) for e, i, s, sn in hits if e == "document"]
        allowed = None
        if where:
            ids = [r["id"] for r in st.db.q("SELECT i.id FROM invoices i WHERE " + " AND ".join(where), args)]
            allowed = set(ids)
        items = []
        for iid, score, snip in inv_hits:
            if allowed is not None and iid not in allowed:
                continue
            row = st.db.one("SELECT * FROM invoices WHERE id=?", (iid,))
            if row:
                d = st.svc.invoice_json(row)
                d["score"] = round(float(score), 4)
                d["snippet"] = snip
                d["result_type"] = "invoice"
                items.append(d)
        if not where:
            for did, score, snip in doc_hits:
                r = doc_row(did)
                if r:
                    d = st.svc.doc_json(r)
                    d.update(score=round(float(score), 4), snippet=snip, result_type="document")
                    items.append(d)
            items.sort(key=lambda x: -x["score"])
        total = len(items)
        return JSONResponse({"query": q, "mode": mode, "total": total, "items": items[offset:offset + limit]})

    # ------------------------------------------------------------------ analytics / export
    async def stats(request: Request):
        db = st.db
        d = db.one("SELECT COUNT(*) n, SUM(status='completed') ok, SUM(status='failed') bad, SUM(status='queued') q, "
                   "SUM(status='processing') p, AVG(CASE WHEN status='completed' THEN processing_ms END) avg_ms, "
                   "SUM(page_count) pages FROM documents")
        inv = db.one("SELECT COUNT(*) n, SUM(review_status IN ('ok','approved','corrected')) clean, SUM(review_status='needs_review') review FROM invoices")
        codes = db.q("SELECT code, severity, COUNT(*) c FROM validation_issues WHERE resolved=0 AND severity<>'info' GROUP BY code, severity ORDER BY c DESC")
        by_kind = db.q("SELECT kind, COUNT(*) c, SUM(status='failed') failed FROM documents GROUP BY kind")
        done = (d["ok"] or 0) + (d["bad"] or 0)
        return JSONResponse({
            "documents": {"total": d["n"], "completed": d["ok"] or 0, "failed": d["bad"] or 0, "queued": d["q"] or 0,
                          "processing": d["p"] or 0, "pages": d["pages"] or 0,
                          "success_rate": round((d["ok"] or 0) / done, 4) if done else None,
                          "avg_processing_ms": round(d["avg_ms"]) if d["avg_ms"] else None},
            "invoices": {"total": inv["n"], "clean": inv["clean"] or 0, "needs_review": inv["review"] or 0},
            "issues_by_code": [dict(r) for r in codes], "by_kind": [dict(r) for r in by_kind]})

    async def reconciliation(request: Request):
        from .. import consistency
        return JSONResponse(consistency.reconciliation_summary(st.db))

    async def export_csv(request: Request):
        try:
            where, args = _invoice_filters(request)
        except ValueError as e:
            return err(400, "bad_filter", str(e))
        w = ("WHERE " + " AND ".join(where)) if where else ""
        cols = ["id", "document_id", "invoice_number", "invoice_date", "supplier_name", "customer_name", "subtotal", "tax", "total",
                "currency", "discount", "shipping", "review_status", "cross_check", "source_kind"]
        rows = st.db.q(f"SELECT {','.join('i.' + c for c in cols)} FROM invoices i {w} ORDER BY i.id", args)

        def gen():
            buf = io.StringIO()
            wr = csv.writer(buf)
            wr.writerow(cols)
            yield buf.getvalue()
            for r in rows:
                buf.seek(0), buf.truncate()
                # neutralise spreadsheet formula injection (=, +, -, @) in text cells
                wr.writerow([("'" + str(v)) if isinstance(v, str) and v[:1] in "=+-@" else v for v in (r[c] for c in cols)])
                yield buf.getvalue()
        return StreamingResponse(gen(), media_type="text/csv", headers={"Content-Disposition": 'attachment; filename="invoices.csv"'})

    # ------------------------------------------------------------------ app
    routes = [
        Route("/api/health", health),
        Route("/api/documents", upload, methods=["POST"]),
        Route("/api/documents", list_documents, methods=["GET"]),
        Route("/api/documents/reprocess-failed", reprocess_failed, methods=["POST"]),
        Route("/api/documents/{id:int}", get_document, methods=["GET"]),
        Route("/api/documents/{id:int}", delete_document, methods=["DELETE"]),
        Route("/api/documents/{id:int}/pages", document_pages),
        Route("/api/documents/{id:int}/file", download_document),
        Route("/api/documents/{id:int}/reprocess", reprocess, methods=["POST"]),
        Route("/api/invoices", list_invoices),
        Route("/api/invoices/{id:int}", get_invoice, methods=["GET"]),
        Route("/api/invoices/{id:int}", patch_invoice, methods=["PATCH"]),
        Route("/api/invoices/{id:int}/approve", approve_invoice, methods=["POST"]),
        Route("/api/invoices/{id:int}/revalidate", revalidate, methods=["POST"]),
        Route("/api/search", search),
        Route("/api/stats", stats),
        Route("/api/reconciliation", reconciliation),
        Route("/api/export/invoices.csv", export_csv),
    ]
    static = Path(__file__).resolve().parents[3] / "frontend" / "dist"
    if static.exists():
        routes.append(Mount("/", app=StaticFiles(directory=static, html=True), name="ui"))

    @asynccontextmanager
    async def lifespan(app):
        if start_workers:
            st.queue.start()
        yield
        st.queue.stop()

    async def not_found(request, exc):
        return err(404, "not_found", "Route not found")

    async def method_not_allowed(request, exc):
        return err(405, "method_not_allowed", "Method not allowed")

    app = Starlette(routes=routes, middleware=middleware, lifespan=lifespan,
                    exception_handlers={404: not_found, 405: method_not_allowed})
    app.state.st = st
    return app


def main():  # pragma: no cover
    import uvicorn
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    cfg = Settings.from_env()
    uvicorn.run(create_app(cfg), host="0.0.0.0", port=int(__import__("os").environ.get("PORT", "8000")),
                log_level="info", timeout_keep_alive=30)


if __name__ == "__main__":
    main()
