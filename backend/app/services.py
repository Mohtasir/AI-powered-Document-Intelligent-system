"""Application services: document processing orchestration, persistence, manual corrections,
and read-model serialisation. The API layer stays thin; everything testable lives here."""
from __future__ import annotations

import json
import time
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from . import consistency
from .config import AMOUNT_FIELDS, CORE_FIELDS, EXTRA_FIELDS, Settings
from .db import Database, now
from .extraction.parsing import ISO_CURRENCIES, normalize_key, normalize_name
from .models import CorruptedFileError, DocIntelError, ExtractedInvoice, ProcessedDocument
from .pipeline import router
from .search.index import SearchIndex
from .validation import review_status_from, validate_invoice

SHEET_KINDS = {"xlsx", "xls", "csv"}
EDITABLE = set(CORE_FIELDS) | {"discount", "shipping"}


def _f(v):
    if v is None:
        return None
    return float(Decimal(str(v)).quantize(Decimal("0.0001"))) if isinstance(v, (Decimal, int, float)) else v


class Services:
    def __init__(self, cfg: Settings, db: Database, index: SearchIndex):
        self.cfg, self.db, self.index = cfg, db, index

    # ------------------------------------------------------------------ events / progress
    def event(self, doc_id, stage, level="info", message=None, duration_ms=None):
        self.db.x("INSERT INTO processing_events(document_id,stage,level,message,duration_ms,created_at) VALUES(?,?,?,?,?,?)",
                  (doc_id, stage, level, message, duration_ms, now()))

    def _progress_cb(self, doc_id):
        last = {"t": 0.0, "stage": None}

        def cb(stage, frac, msg=""):
            t = time.time()
            if stage == last["stage"] and t - last["t"] < 0.4:
                return
            if stage != last["stage"]:
                self.event(doc_id, stage, "info", msg)
            last.update(t=t, stage=stage)
            self.db.x("UPDATE documents SET stage=?, progress=?, updated_at=? WHERE id=?", (stage, round(frac, 3), now(), doc_id))
        return cb

    # ------------------------------------------------------------------ processing
    def process_document(self, doc_id: int) -> None:
        doc = self.db.one("SELECT * FROM documents WHERE id=?", (doc_id,))
        if not doc:
            return
        t0 = time.time()
        self.db.x("UPDATE documents SET status='processing', stage='starting', progress=0.02, error=NULL, "
                  "attempts=attempts+1, updated_at=? WHERE id=?", (now(), doc_id))
        self.event(doc_id, "start", "info", f"processing {doc['kind']} '{doc['original_name']}'")
        path = self.cfg.upload_dir / doc["stored_name"]
        if not path.exists():
            raise CorruptedFileError("Stored file is missing from disk")
        result = router.process_file(path, doc["kind"], self.cfg, self._progress_cb(doc_id))
        self.db.x("UPDATE documents SET stage='saving', progress=0.99, updated_at=? WHERE id=?", (now(), doc_id))
        self._store(doc_id, doc["kind"], result)
        ms = int((time.time() - t0) * 1000)
        for w in result.warnings:
            self.event(doc_id, "warning", "warn", w)
        self.db.x("UPDATE documents SET status='completed', stage='done', progress=1, page_count=?, invoice_count=?, warnings=?, "
                  "processing_ms=?, completed_at=?, updated_at=?, error=NULL WHERE id=?",
                  (len(result.pages), len(result.invoices), json.dumps(result.warnings), ms, now(), now(), doc_id))
        self.event(doc_id, "done", "ok", f"{len(result.invoices)} invoice(s) from {len(result.pages)} page(s)", ms)

    def mark_failed(self, doc_id: int, err: Exception, final: bool, ms: int | None = None):
        msg = str(err) or type(err).__name__
        if final:
            self.db.x("UPDATE documents SET status='failed', stage='failed', error=?, processing_ms=?, updated_at=? WHERE id=?",
                      (msg[:1000], ms, now(), doc_id))
            self.event(doc_id, "failed", "error", msg[:1000], ms)
        else:
            self.db.x("UPDATE documents SET status='queued', stage='retrying', error=?, updated_at=? WHERE id=?",
                      (msg[:1000], now(), doc_id))
            self.event(doc_id, "retry", "warn", f"transient failure, will retry: {msg[:300]}", ms)

    # ------------------------------------------------------------------ persistence
    def _store(self, doc_id: int, kind: str, res: ProcessedDocument):
        db = self.db
        source_kind = "sheet" if kind in SHEET_KINDS else "document"
        with db.tx():
            # remember who referenced the previous version so their consistency issues get refreshed
            old = db.q("SELECT * FROM invoices WHERE document_id=?", (doc_id,))
            affected: set[int] = set()
            for o in old:
                affected |= {c["id"] for c in consistency.counterparts(db, o)}
            old_ids = {o["id"] for o in old}
            self.index.remove_document(doc_id)
            db.x("DELETE FROM invoices WHERE document_id=?", (doc_id,))
            db.x("DELETE FROM pages WHERE document_id=?", (doc_id,))
            for p in res.pages:
                db.x("INSERT INTO pages(document_id,page_no,method,text,ocr_confidence,error) VALUES(?,?,?,?,?,?)",
                     (doc_id, p.page_no, p.method, p.text, p.ocr_confidence, p.error))
            new_ids = []
            for seq, inv in enumerate(res.invoices):
                new_ids.append(self._insert_invoice(doc_id, seq, source_kind, inv))
            for iid in new_ids:
                self._validate_and_store_issues(iid)
            touched = set(new_ids)
            counter_new: set[int] = set()
            for iid in new_ids:
                counter_new |= consistency.refresh(db, iid, self.cfg)
            # every record that is (or was) related to the new/removed ones must be re-evaluated too,
            # otherwise the first copy of a duplicate would never learn about the second
            for iid in ((counter_new | affected) - old_ids) - set(new_ids):
                if db.one("SELECT 1 FROM invoices WHERE id=?", (iid,)):
                    consistency.refresh(db, iid, self.cfg)
                    touched.add(iid)
            for iid in touched:
                consistency.recompute_status(db, iid)
            for iid in new_ids:
                self.index.reindex_invoice(iid)
            if not new_ids and res.pages:
                text = "\n".join(p.text for p in res.pages[:30])
                d = db.one("SELECT original_name FROM documents WHERE id=?", (doc_id,))
                self.index.add("document", doc_id, doc_id, d["original_name"], text)

    def _insert_invoice(self, doc_id: int, seq: int, source_kind: str, inv: ExtractedInvoice) -> int:
        v = inv.value
        meta = {k: fv.to_json() for k, fv in inv.fields.items() if fv.value is not None}
        t = now()
        cur = self.db.x(
            "INSERT INTO invoices(document_id,seq,page_start,page_end,source_kind,source_ref,extraction_method,invoice_number,invoice_key,"
            "invoice_date,supplier_name,supplier_key,customer_name,subtotal,tax,total,currency,discount,shipping,tax_rate,fields_meta,"
            "notes,ocr_confidence,review_status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (doc_id, seq, inv.page_start, inv.page_end, source_kind, inv.source_ref, inv.method, v("invoice_number"),
             normalize_key(v("invoice_number")), v("invoice_date"), v("supplier_name"), normalize_name(v("supplier_name")),
             v("customer_name"), _f(v("subtotal")), _f(v("tax")), _f(v("total")), v("currency"), _f(v("discount")),
             _f(v("shipping")), _f(v("tax_rate")), json.dumps(meta), json.dumps(inv.notes), inv.ocr_confidence,
             "needs_review", t, t))
        iid = cur.lastrowid
        for pos, li in enumerate(inv.line_items):
            self.db.x("INSERT INTO line_items(invoice_id,position,description,quantity,unit_price,amount,confidence) VALUES(?,?,?,?,?,?,?)",
                      (iid, pos, li.description, _f(li.quantity), _f(li.unit_price), _f(li.amount), li.confidence))
        return iid

    def _invoice_dict(self, iid: int):
        row = self.db.one("SELECT * FROM invoices WHERE id=?", (iid,))
        d = dict(row)
        d["meta"] = json.loads(d.pop("fields_meta") or "{}")
        d["notes"] = json.loads(d["notes"] or "[]")
        items = [dict(r) for r in self.db.q("SELECT * FROM line_items WHERE invoice_id=? ORDER BY position", (iid,))]
        return d, items

    def _validate_and_store_issues(self, iid: int):
        d, items = self._invoice_dict(iid)
        t = now()
        prior = {(r["code"], r["message"]) for r in self.db.q(
            "SELECT code,message FROM validation_issues WHERE invoice_id=? AND resolved=1", (iid,))}
        self.db.x("DELETE FROM validation_issues WHERE invoice_id=? AND code NOT IN "
                  "('DUPLICATE_INVOICE','DUPLICATE_INVOICE_CONFLICT','CROSS_SOURCE_MISMATCH','CROSS_VERIFIED')", (iid,))
        for i in validate_invoice(d, items, self.cfg):
            self.db.x("INSERT INTO validation_issues(invoice_id,code,severity,field,message,details,resolved,created_at) VALUES(?,?,?,?,?,?,?,?)",
                      (iid, i.code, i.severity, i.field, i.message, json.dumps(i.details), 1 if (i.code, i.message) in prior else 0, t))

    # ------------------------------------------------------------------ manual corrections
    def apply_corrections(self, iid: int, fields: dict | None, line_items: list | None, actor="user") -> dict:
        db = self.db
        errors = {}
        upd: dict = {}
        for k, raw in (fields or {}).items():
            if k not in EDITABLE:
                errors[k] = "field is not editable"
                continue
            try:
                upd[k] = self._coerce(k, raw)
            except ValueError as e:
                errors[k] = str(e)
        items_new = None
        if line_items is not None:
            items_new = []
            for n, li in enumerate(line_items):
                try:
                    items_new.append({
                        "description": (str(li.get("description")).strip() or None) if li.get("description") is not None else None,
                        "quantity": self._amt(li.get("quantity")), "unit_price": self._amt(li.get("unit_price")),
                        "amount": self._amt(li.get("amount"))})
                except ValueError as e:
                    errors[f"line_items[{n}]"] = str(e)
        if errors:
            raise ValueError(json.dumps(errors))
        with db.tx():
            row = db.one("SELECT * FROM invoices WHERE id=?", (iid,))
            if not row:
                raise KeyError(iid)
            meta = json.loads(row["fields_meta"] or "{}")
            notes = json.loads(row["notes"] or "[]")
            t = now()
            for k, new in upd.items():
                old = row[k]
                if old == new or (old is not None and new is not None and str(old) == str(new)):
                    continue
                db.x("INSERT INTO corrections(invoice_id,field,old_value,new_value,actor,created_at) VALUES(?,?,?,?,?,?)",
                     (iid, k, None if old is None else str(old), None if new is None else str(new), actor, t))
                db.x(f"UPDATE invoices SET {k}=? WHERE id=?", (new, iid))
                meta[k] = {"value": new, "confidence": 1.0, "evidence": None, "source": "manual"}
                if k == "invoice_number":
                    db.x("UPDATE invoices SET invoice_key=? WHERE id=?", (normalize_key(new), iid))
                if k == "supplier_name":
                    db.x("UPDATE invoices SET supplier_key=? WHERE id=?", (normalize_name(new), iid))
                if k == "invoice_date":
                    notes = [n for n in notes if n != "ambiguous_date" and not n.startswith("unparseable_date")]
            if items_new is not None:
                before = [dict(r) for r in db.q("SELECT description,quantity,unit_price,amount FROM line_items WHERE invoice_id=? ORDER BY position", (iid,))]
                db.x("INSERT INTO corrections(invoice_id,field,old_value,new_value,actor,created_at) VALUES(?,?,?,?,?,?)",
                     (iid, "line_items", json.dumps(before), json.dumps(items_new), actor, t))
                db.x("DELETE FROM line_items WHERE invoice_id=?", (iid,))
                for pos, li in enumerate(items_new):
                    db.x("INSERT INTO line_items(invoice_id,position,description,quantity,unit_price,amount,confidence) VALUES(?,?,?,?,?,?,?)",
                         (iid, pos, li["description"], li["quantity"], li["unit_price"], li["amount"], 1.0))
            db.x("UPDATE invoices SET fields_meta=?, notes=?, review_status='corrected', reviewed_at=?, updated_at=? WHERE id=?",
                 (json.dumps(meta), json.dumps(notes), t, t, iid))
            old_counter = {c["id"] for c in consistency.counterparts(db, row)}
            self._validate_and_store_issues(iid)
            others = consistency.refresh(db, iid, self.cfg) | old_counter
            for o in others:
                if db.one("SELECT 1 FROM invoices WHERE id=?", (o,)):
                    consistency.refresh(db, o, self.cfg)
                    consistency.recompute_status(db, o)
            consistency.recompute_status(db, iid)
            self.index.reindex_invoice(iid)
        return self.get_invoice(iid)

    def approve(self, iid: int, actor="user") -> dict:
        with self.db.tx():
            self.db.x("UPDATE validation_issues SET resolved=1 WHERE invoice_id=?", (iid,))
            self.db.x("UPDATE invoices SET review_status='approved', reviewed_at=?, updated_at=? WHERE id=?", (now(), now(), iid))
            self.db.x("INSERT INTO corrections(invoice_id,field,old_value,new_value,actor,created_at) VALUES(?,?,?,?,?,?)",
                      (iid, "review_status", None, "approved", actor, now()))
        return self.get_invoice(iid)

    @staticmethod
    def _amt(v):
        if v is None or v == "":
            return None
        try:
            d = Decimal(str(v).replace(",", "")) if not isinstance(v, (int, float, Decimal)) else Decimal(str(v))
        except InvalidOperation:
            raise ValueError(f"'{v}' is not a number")
        if d.is_nan() or d.is_infinite():
            raise ValueError("not a finite number")
        return float(d)

    def _coerce(self, k, raw):
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            return None
        if k in AMOUNT_FIELDS or k == "tax_rate":
            return self._amt(raw)
        s = str(raw).strip()
        if k == "invoice_date":
            try:
                return date.fromisoformat(s).isoformat()
            except ValueError:
                raise ValueError("date must be ISO format YYYY-MM-DD")
        if k == "currency":
            if s.upper() not in ISO_CURRENCIES:
                raise ValueError("unknown ISO 4217 currency code")
            return s.upper()
        if len(s) > 200:
            raise ValueError("value too long")
        return s

    # ------------------------------------------------------------------ read models
    def doc_json(self, r) -> dict:
        d = dict(r)
        d["warnings"] = json.loads(d.get("warnings") or "[]")
        d.pop("stored_name", None)
        return d

    def get_invoice(self, iid: int) -> dict | None:
        row = self.db.one("SELECT * FROM invoices WHERE id=?", (iid,))
        if not row:
            return None
        return self.invoice_json(row, with_children=True)

    def invoice_json(self, row, with_children=False) -> dict:
        d = dict(row)
        meta = json.loads(d.pop("fields_meta") or "{}")
        d["notes"] = json.loads(d["notes"] or "[]")
        d.pop("invoice_key", None)
        d.pop("supplier_key", None)
        d["confidence"] = {k: meta[k]["confidence"] for k in meta}
        d["field_sources"] = {k: meta[k].get("source") for k in meta}
        d["evidence"] = {k: meta[k].get("evidence") for k in meta if meta[k].get("evidence")}
        d["missing_fields"] = [k for k in CORE_FIELDS if d.get(k) in (None, "")]
        issues = [dict(r) for r in self.db.q(
            "SELECT id, code, severity, field, message, details, resolved FROM validation_issues WHERE invoice_id=? "
            "ORDER BY CASE severity WHEN 'error' THEN 0 WHEN 'warning' THEN 1 ELSE 2 END, id", (row["id"],))]
        for i in issues:
            i["details"] = json.loads(i["details"] or "{}")
        d["uncertain_fields"] = [k for k in CORE_FIELDS if d.get(k) not in (None, "") and
                                 meta.get(k, {}).get("confidence", 1) < self.cfg.review_conf_threshold]
        d["issue_counts"] = {s: sum(1 for i in issues if i["severity"] == s and not i["resolved"]) for s in ("error", "warning", "info")}
        d["line_items"] = [dict(r) for r in self.db.q(
            "SELECT position, description, quantity, unit_price, amount, confidence FROM line_items WHERE invoice_id=? ORDER BY position",
            (row["id"],))]
        if with_children:
            d["issues"] = issues
            d["corrections"] = [dict(r) for r in self.db.q(
                "SELECT field, old_value, new_value, actor, created_at FROM corrections WHERE invoice_id=? ORDER BY id DESC", (row["id"],))]
            d["document"] = self.doc_json(self.db.one("SELECT * FROM documents WHERE id=?", (row["document_id"],)))
        return d
