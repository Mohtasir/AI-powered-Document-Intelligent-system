"""Cross-record checks that need the database:

* DUPLICATE_INVOICE            same supplier + invoice number, same values, same source class
* DUPLICATE_INVOICE_CONFLICT   same supplier + invoice number but different values
* CROSS_SOURCE_MISMATCH        PDF/image invoice vs spreadsheet row (same number) with different values
* CROSS_VERIFIED (info)        PDF/image invoice vs spreadsheet row agree  -> pdf<->excel verification passed

Source classes: ``document`` (PDF/image) and ``sheet`` (XLSX/XLS/CSV).  pdf<->pdf and sheet<->sheet
pairs are *duplicates*; pdf<->sheet pairs are *cross-verification*.

``refresh(db, invoice_id)`` is idempotent: it deletes this invoice's consistency issues and recomputes
them, and is called for the new record *and* for every counterpart so both sides stay in sync."""
from __future__ import annotations

import difflib
import json
from decimal import Decimal

from .config import Settings
from .db import Database, now
from .extraction.parsing import normalize_name

CONSISTENCY_CODES = ("DUPLICATE_INVOICE", "DUPLICATE_INVOICE_CONFLICT", "CROSS_SOURCE_MISMATCH", "CROSS_VERIFIED")
COMPARE = ("total", "subtotal", "tax", "invoice_date", "currency", "supplier_name", "customer_name")


def _same_supplier(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return True  # cannot disprove; the number + totals comparison decides
    na, nb = normalize_name(a), normalize_name(b)
    if na == nb or na in nb or nb in na:
        return True
    return difflib.SequenceMatcher(None, na, nb).ratio() >= 0.85


def _diff(a, b, tol: Decimal) -> list[dict]:
    out = []
    for f in COMPARE:
        x, y = a[f], b[f]
        if x is None or y is None:
            continue  # unknown on one side is not a contradiction
        if f in ("total", "subtotal", "tax"):
            if abs(Decimal(str(x)) - Decimal(str(y))) > tol:
                out.append({"field": f, "this": x, "other": y})
        elif f in ("supplier_name", "customer_name"):
            if not _same_supplier(x, y):
                out.append({"field": f, "this": x, "other": y})
        elif str(x).strip().casefold() != str(y).strip().casefold():
            out.append({"field": f, "this": x, "other": y})
    return out


def counterparts(db: Database, inv) -> list:
    if not inv["invoice_key"]:
        return []
    rows = db.q("SELECT * FROM invoices WHERE invoice_key=? AND id<>?", (inv["invoice_key"], inv["id"]))
    return [r for r in rows if _same_supplier(inv["supplier_name"], r["supplier_name"])]


def refresh(db: Database, invoice_id: int, cfg: Settings) -> set[int]:
    """Recompute consistency issues for one invoice. Returns the ids of counterparts."""
    inv = db.one("SELECT * FROM invoices WHERE id=?", (invoice_id,))
    if not inv:
        return set()
    marks = ",".join("?" * len(CONSISTENCY_CODES))
    resolved = {(r["code"], r["message"]) for r in db.q(
        f"SELECT code, message FROM validation_issues WHERE invoice_id=? AND resolved=1 AND code IN ({marks})",
        (invoice_id, *CONSISTENCY_CODES))}
    db.x(f"DELETE FROM validation_issues WHERE invoice_id=? AND code IN ({marks})", (invoice_id, *CONSISTENCY_CODES))
    others = counterparts(db, inv)

    def put(code, sev, field, msg, details):
        db.x("INSERT INTO validation_issues(invoice_id,code,severity,field,message,details,resolved,created_at) VALUES(?,?,?,?,?,?,?,?)",
             (invoice_id, code, sev, field, msg, json.dumps(details), 1 if (code, msg) in resolved else 0, t))

    cross_state = None
    t = now()
    for o in others:
        diffs = _diff(inv, o, cfg.amount_tolerance)
        ref = f"invoice #{o['id']} (document #{o['document_id']}, {o['source_ref'] or 'pages ' + str(o['page_start'])})"
        if inv["source_kind"] == o["source_kind"]:
            code = "DUPLICATE_INVOICE_CONFLICT" if diffs else "DUPLICATE_INVOICE"
            msg = (f"Same invoice number as {ref} but values differ: " + ", ".join(d["field"] for d in diffs)) if diffs \
                else f"Duplicate of {ref}"
            put(code, "error", "invoice_number", msg, {"other_invoice_id": o["id"], "diffs": diffs})
        else:
            if diffs:
                cross_state = "mismatch"
                msg = f"Differs from {ref}: " + "; ".join(f"{d['field']} {d['this']} vs {d['other']}" for d in diffs)
                put("CROSS_SOURCE_MISMATCH", "error", diffs[0]["field"], msg, {"other_invoice_id": o["id"], "diffs": diffs})
            else:
                cross_state = cross_state or "matched"
                put("CROSS_VERIFIED", "info", None, f"Verified against {ref}", {"other_invoice_id": o["id"]})
    db.x("UPDATE invoices SET cross_check=? WHERE id=?", (cross_state, invoice_id))
    return {o["id"] for o in others}


def recompute_status(db: Database, invoice_id: int):
    """Recompute review_status from the *unresolved* issues (keeps manual 'approved'/'corrected' semantics)."""
    from .validation import review_status_from
    inv = db.one("SELECT review_status FROM invoices WHERE id=?", (invoice_id,))
    issues = [dict(r) for r in db.q("SELECT severity, resolved FROM validation_issues WHERE invoice_id=?", (invoice_id,))]
    corrected = inv["review_status"] in ("corrected", "approved")
    status = review_status_from(issues, corrected=corrected)
    if inv["review_status"] == "approved" and status in ("ok", "corrected"):
        status = "approved"
    db.x("UPDATE invoices SET review_status=?, updated_at=? WHERE id=?", (status, now(), invoice_id))
    return status


def reconciliation_summary(db: Database) -> dict:
    """Portfolio-level pdf<->sheet reconciliation view."""
    rows = db.q("SELECT id, document_id, invoice_number, supplier_name, total, currency, source_kind, cross_check FROM invoices")
    docs = [dict(r) for r in rows if r["source_kind"] == "document"]
    sheets = [dict(r) for r in rows if r["source_kind"] == "sheet"]
    return {
        "matched": [d for d in docs + sheets if d["cross_check"] == "matched"],
        "mismatched": [d for d in docs + sheets if d["cross_check"] == "mismatch"],
        "documents_without_ledger_row": [d for d in docs if d["cross_check"] is None] if sheets else [],
        "ledger_rows_without_document": [d for d in sheets if d["cross_check"] is None] if docs else [],
        "counts": {"documents": len(docs), "ledger_rows": len(sheets)},
    }
