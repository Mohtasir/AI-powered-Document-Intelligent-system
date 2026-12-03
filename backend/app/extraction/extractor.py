"""Extraction orchestrator: rules first (fast, free, deterministic); the LLM is consulted only
when the rules leave required fields empty / low-confidence or the arithmetic does not close.
Both outputs are merged field-by-field and disagreements are *flagged*, never silently resolved."""
from __future__ import annotations

from decimal import Decimal

from ..config import REQUIRED_FIELDS, Settings
from ..models import ExtractedInvoice, FieldValue, TransientError
from . import llm as llm_mod
from .parsing import normalize_key, normalize_name
from .rules import extract_with_rules


def _eq(name, a, b) -> bool:
    if a is None or b is None:
        return False
    if isinstance(a, Decimal) or isinstance(b, Decimal):
        try:
            return abs(Decimal(str(a)) - Decimal(str(b))) < Decimal("0.005")
        except Exception:
            return False
    if name == "invoice_number":
        return normalize_key(a) == normalize_key(b)
    if name in ("supplier_name", "customer_name"):
        return normalize_name(a) == normalize_name(b)
    return str(a).strip().casefold() == str(b).strip().casefold()


def totals_close(inv: ExtractedInvoice, tol=Decimal("0.02")) -> bool | None:
    v = inv.value
    sub, tax, tot = v("subtotal"), v("tax"), v("total")
    if sub is None or tot is None:
        return None
    calc = Decimal(str(sub)) - Decimal(str(v("discount") or 0)) + Decimal(str(tax or 0)) + Decimal(str(v("shipping") or 0))
    return abs(calc - Decimal(str(tot))) <= tol


def needs_llm(inv: ExtractedInvoice, cfg: Settings) -> bool:
    if cfg.extraction_mode == "llm":
        return True
    if any(inv.conf(f) < cfg.review_conf_threshold for f in REQUIRED_FIELDS):
        return True
    if totals_close(inv) is False:
        return True
    return not inv.line_items


def merge(rules: ExtractedInvoice, llm: ExtractedInvoice) -> ExtractedInvoice:
    out = ExtractedInvoice(method="rules+llm", notes=list(rules.notes) + list(llm.notes), text=rules.text,
                           page_start=rules.page_start, page_end=rules.page_end, source_ref=rules.source_ref)
    names = set(rules.fields) | set(llm.fields)
    for n in names:
        r, l = rules.fields.get(n, FieldValue()), llm.fields.get(n, FieldValue())
        if l.value is None:
            out.fields[n] = r
        elif r.value is None:
            out.fields[n] = l
        elif _eq(n, r.value, l.value):
            out.fields[n] = FieldValue(r.value, max(r.confidence, l.confidence, 0.97), r.evidence or l.evidence, "rules+llm")
        else:  # disagreement: keep the stronger evidence but mark it uncertain so a human looks
            keep = r if r.confidence >= 0.9 else l
            out.fields[n] = FieldValue(keep.value, min(keep.confidence, 0.6), keep.evidence, keep.source)
            out.notes.append(f"conflict:{n}")
    # line items: prefer the set whose sum reconciles with the subtotal
    sub = out.fields.get("subtotal", FieldValue()).value
    def s(items):
        return sum((i.amount for i in items if i.amount is not None), Decimal(0))
    if not rules.line_items:
        out.line_items = llm.line_items
    elif not llm.line_items:
        out.line_items = rules.line_items
    elif sub is not None and abs(s(rules.line_items) - Decimal(str(sub))) > Decimal("0.02") >= abs(s(llm.line_items) - Decimal(str(sub))):
        out.line_items = llm.line_items
    else:
        out.line_items = rules.line_items
    return out


def extract_invoice(text: str, cfg: Settings, llm_call=None) -> ExtractedInvoice:
    inv = extract_with_rules(text, cfg.date_order)
    if cfg.extraction_mode == "rules" or not cfg.llm_api_key:
        return inv
    if not needs_llm(inv, cfg):
        return inv
    try:
        data = (llm_call or llm_mod.call_llm)(text, cfg)
        llm_inv = llm_mod.to_invoice(data, text)
        return merge(inv, llm_inv)
    except Exception as e:  # never lose the rules result because the LLM failed
        inv.notes.append(f"llm_failed:{type(e).__name__}")
        return inv
