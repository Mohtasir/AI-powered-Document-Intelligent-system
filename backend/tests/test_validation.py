from datetime import date

from app.config import Settings
from app.validation import review_status_from, validate_invoice

CFG = Settings()
TODAY = date(2026, 12, 1)


def inv(**kw):
    base = dict(invoice_number="N1", invoice_date="2026-03-01", supplier_name="S", customer_name="C", subtotal=100.0, tax=10.0, total=110.0,
                currency="USD", discount=None, shipping=None, tax_rate=None, meta={}, notes=[], ocr_confidence=None)
    base.update(kw)
    return base


def codes(i, items=()):
    return {x.code for x in validate_invoice(i, list(items), CFG, TODAY)}


def test_clean_invoice_has_no_blocking_issues():
    items = [dict(description="a", quantity=2, unit_price=50, amount=100)]
    issues = validate_invoice(inv(), items, CFG, TODAY)
    assert review_status_from(issues) == "ok", issues


def test_missing_required_fields_are_errors():
    for f in ("invoice_number", "invoice_date", "supplier_name", "total"):
        iss = [i for i in validate_invoice(inv(**{f: None}), [], CFG, TODAY) if i.code == "MISSING_FIELD" and i.field == f]
        assert iss and iss[0].severity == "error"


def test_total_mismatch_with_discount_and_shipping():
    assert "TOTAL_MISMATCH" not in codes(inv(subtotal=100, discount=10, tax=9, shipping=5, total=104))
    assert "TOTAL_MISMATCH" in codes(inv(total=125))


def test_tolerance_allows_rounding_cent():
    assert "TOTAL_MISMATCH" not in codes(inv(total=110.01))
    assert "TOTAL_MISMATCH" in codes(inv(total=110.10))


def test_line_item_and_subtotal_mismatch():
    c = codes(inv(), [dict(description="a", quantity=2, unit_price=50, amount=101), dict(description="b", quantity=1, unit_price=1, amount=1)])
    assert "LINE_ITEM_MISMATCH" in c and "SUBTOTAL_MISMATCH" in c


def test_missing_tax_with_gap_is_warned_but_zero_rated_is_info():
    assert "MISSING_FIELD" in codes(inv(tax=None, total=110))
    assert "TAX_ABSENT" in codes(inv(tax=None, total=100))


def test_negative_future_invalid_values():
    assert "NEGATIVE_AMOUNT" in codes(inv(total=-5, subtotal=-5, tax=0))
    assert "NEGATIVE_AMOUNT" not in codes(inv(invoice_number="CREDIT-1", total=-110, subtotal=-100, tax=-10))
    assert "FUTURE_DATE" in codes(inv(invoice_date="2027-05-01"))
    assert "INVALID_DATE" in codes(inv(invoice_date="2026-13-45"))
    assert "INVALID_CURRENCY" in codes(inv(currency="XXZ"))


def test_confidence_and_ocr_flags_force_review():
    i = inv(meta={"invoice_number": {"confidence": 0.4}}, ocr_confidence=40.0, notes=["ambiguous_date"])
    c = codes(i)
    assert {"LOW_CONFIDENCE", "OCR_QUALITY_LOW", "AMBIGUOUS_DATE"} <= c
    assert review_status_from(validate_invoice(i, [], CFG, TODAY)) == "needs_review"


def test_manual_values_are_not_low_confidence():
    assert "LOW_CONFIDENCE" not in codes(inv(meta={"invoice_number": {"confidence": 0.1, "source": "manual"}}))


def test_unusual_tax_rate_and_stated_rate_mismatch():
    assert "TAX_RATE_UNUSUAL" in codes(inv(tax=60, total=160))
    assert "TAX_RATE_MISMATCH" in codes(inv(tax_rate=20.0))
