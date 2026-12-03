"""Pure validation rules (no DB access). DB-level rules (duplicates, cross-source checks)
live in ``consistency.py``.

Severity model:  error   -> arithmetic/identity problem, record is definitely suspect
                 warning -> uncertain or incomplete, a human should look
                 info    -> informational (never forces review)"""
from __future__ import annotations

from dataclasses import dataclass, field as dc_field
from datetime import date
from decimal import Decimal
from typing import Any

from .config import REQUIRED_FIELDS, RECOMMENDED_FIELDS, Settings
from .extraction.parsing import ISO_CURRENCIES

D = Decimal


@dataclass
class Issue:
    code: str
    severity: str
    message: str
    field: str | None = None
    details: dict = dc_field(default_factory=dict)


def _d(v: Any) -> Decimal | None:
    if v is None:
        return None
    try:
        return D(str(v))
    except Exception:
        return None


def validate_invoice(inv: dict, items: list[dict], cfg: Settings, today: date | None = None) -> list[Issue]:
    """``inv``: dict of the invoice columns (+ ``fields_meta`` parsed into ``meta`` and ``notes``)."""
    today = today or date.today()
    issues: list[Issue] = []
    tol = cfg.amount_tolerance
    meta = inv.get("meta") or {}
    notes = inv.get("notes") or []
    credit_note = "credit" in (inv.get("invoice_number") or "").lower() or "credit_note" in notes

    # --- completeness -------------------------------------------------------------
    for f in REQUIRED_FIELDS:
        if inv.get(f) in (None, ""):
            issues.append(Issue("MISSING_FIELD", "error", f"Required field '{f}' was not found in the document", f))
    for f in RECOMMENDED_FIELDS:
        if inv.get(f) in (None, ""):
            issues.append(Issue("MISSING_FIELD", "warning", f"Field '{f}' was not found", f))
    if inv.get("tax") is None and inv.get("subtotal") is not None and inv.get("total") is not None:
        gap = _d(inv["total"]) - _d(inv["subtotal"]) + (_d(inv.get("discount")) or 0) - (_d(inv.get("shipping")) or 0)
        if abs(gap) > tol:
            issues.append(Issue("MISSING_FIELD", "warning",
                                f"Tax was not found but total differs from subtotal by {gap:.2f}", "tax", {"gap": float(gap)}))
        else:
            issues.append(Issue("TAX_ABSENT", "info", "No tax line; total equals subtotal (zero-rated?)", "tax"))

    # --- value sanity ---------------------------------------------------------------
    d = inv.get("invoice_date")
    if d:
        try:
            dt = date.fromisoformat(d)
            if dt > today:
                issues.append(Issue("FUTURE_DATE", "warning", f"Invoice date {d} is in the future", "invoice_date"))
            if dt.year < 2000:
                issues.append(Issue("INVALID_DATE", "error", f"Invoice date {d} is implausibly old", "invoice_date"))
        except ValueError:
            issues.append(Issue("INVALID_DATE", "error", f"'{d}' is not a valid date", "invoice_date"))
    if "ambiguous_date" in notes:
        issues.append(Issue("AMBIGUOUS_DATE", "warning",
                            f"Date format is ambiguous (day/month order); read as {cfg.date_order}. Please confirm.", "invoice_date"))
    if any(n.startswith("unparseable_date") for n in notes):
        issues.append(Issue("INVALID_DATE", "error", "A date value was present but could not be parsed", "invoice_date"))
    cur = inv.get("currency")
    if cur and cur not in ISO_CURRENCIES:
        issues.append(Issue("INVALID_CURRENCY", "error", f"'{cur}' is not a recognised ISO 4217 currency code", "currency"))
    for f in ("subtotal", "tax", "total", "discount", "shipping"):
        v = _d(inv.get(f))
        if v is not None and v < 0 and not credit_note:
            issues.append(Issue("NEGATIVE_AMOUNT", "error", f"'{f}' is negative ({v})", f))

    # --- arithmetic -------------------------------------------------------------------
    sub, tax, tot = _d(inv.get("subtotal")), _d(inv.get("tax")), _d(inv.get("total"))
    disc, ship = _d(inv.get("discount")) or D(0), _d(inv.get("shipping")) or D(0)
    amounts = [_d(i.get("amount")) for i in items]
    for n, it in enumerate(items, start=1):
        q, up, am = _d(it.get("quantity")), _d(it.get("unit_price")), _d(it.get("amount"))
        if q is not None and up is not None and am is not None:
            exp = q * up
            if abs(exp - am) > max(tol, abs(exp) * D("0.0001")):
                issues.append(Issue("LINE_ITEM_MISMATCH", "error",
                                    f"Line {n} ('{(it.get('description') or '')[:40]}'): {q} x {up} = {exp:.2f} but amount is {am:.2f}",
                                    "line_items", {"line": n, "expected": float(exp), "actual": float(am)}))
    known = [a for a in amounts if a is not None]
    if items and known and sub is not None and len(known) == len(items):
        s = sum(known, D(0))
        if abs(s - sub) > tol:
            issues.append(Issue("SUBTOTAL_MISMATCH", "error",
                                f"Sum of line items is {s:.2f} but subtotal is {sub:.2f}", "subtotal",
                                {"expected": float(s), "actual": float(sub)}))
    if sub is not None and tot is not None and tax is not None:
        exp = sub - disc + tax + ship
        if abs(exp - tot) > tol:
            issues.append(Issue("TOTAL_MISMATCH", "error",
                                f"Subtotal {sub:.2f} - discount {disc:.2f} + tax {tax:.2f} + shipping {ship:.2f} = {exp:.2f}, but total is {tot:.2f}",
                                "total", {"expected": float(exp), "actual": float(tot)}))
    if tot is None and items and known and len(known) == len(items) and sub is None:
        issues.append(Issue("NO_TOTALS", "warning", "Line items present but no subtotal/total could be read", "total"))
    rate = _d(inv.get("tax_rate"))
    if rate is not None and sub is not None and tax is not None and sub > 0:
        exp_tax = (sub - disc) * rate / 100
        if abs(exp_tax - tax) > max(tol, exp_tax * D("0.01")) and abs(sub * rate / 100 - tax) > max(tol, sub * rate / 100 * D("0.01")):
            issues.append(Issue("TAX_RATE_MISMATCH", "warning",
                                f"Stated rate {rate}% implies tax {exp_tax:.2f}, found {tax:.2f}", "tax"))
    if sub and tax is not None and sub > 0 and not (D(0) <= tax / sub <= D("0.35")) and not credit_note:
        issues.append(Issue("TAX_RATE_UNUSUAL", "warning", f"Effective tax rate {tax / sub * 100:.1f}% is unusual", "tax"))
    if not items:
        issues.append(Issue("NO_LINE_ITEMS", "info", "No line items were extracted", "line_items"))

    # --- confidence -----------------------------------------------------------------------
    low = []
    for f in list(REQUIRED_FIELDS) + ["subtotal", "tax", "customer_name", "currency"]:
        m = meta.get(f) or {}
        if inv.get(f) not in (None, "") and m.get("confidence") is not None and m["confidence"] < cfg.review_conf_threshold \
                and m.get("source") != "manual":
            low.append(f)
    if low:
        issues.append(Issue("LOW_CONFIDENCE", "warning", f"Low extraction confidence for: {', '.join(low)}", None, {"fields": low}))
    for n in notes:
        if n.startswith("conflict:"):
            issues.append(Issue("EXTRACTOR_CONFLICT", "warning",
                                f"Rule-based and LLM extraction disagree on '{n.split(':', 1)[1]}'", n.split(":", 1)[1]))
        elif n.startswith("llm_ungrounded:"):
            issues.append(Issue("UNGROUNDED_VALUE_DROPPED", "info",
                                f"LLM proposed values not present in the source and they were discarded: {n.split(':', 1)[1]}"))
    ocr = inv.get("ocr_confidence")
    if ocr is not None and ocr < cfg.ocr_low_confidence:
        issues.append(Issue("OCR_QUALITY_LOW", "warning", f"Mean OCR confidence is only {ocr:.0f}%; verify against the original image"))
    return issues


def review_status_from(issues: list[dict | Issue], corrected: bool = False) -> str:
    sev = [(i.severity if isinstance(i, Issue) else i["severity"]) for i in issues
           if not (not isinstance(i, Issue) and i.get("resolved"))]
    if any(s in ("error", "warning") for s in sev):
        return "needs_review"
    return "corrected" if corrected else "ok"
