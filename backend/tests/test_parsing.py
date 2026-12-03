from decimal import Decimal as D

import pytest

from app.extraction.parsing import (detect_currency, find_dates, find_money, normalize_key, normalize_name, parse_date, parse_number)


@pytest.mark.parametrize("raw,exp", [
    ("1,234.56", D("1234.56")), ("1.234,56", D("1234.56")), ("(12.00)", D("-12.00")), ("-5", D(-5)), ("$ 9.99", D("9.99")),
    ("1234,5", D("1234.5")), ("1,234", D(1234)), ("1.234.567", D(1234567)), ("12,5", D("12.5")), ("USD 1,234.56", D("1234.56")),
    ("0.99", D("0.99")), ("€1.000,00", D("1000.00")),
])
def test_parse_number_ok(raw, exp):
    assert parse_number(raw) == exp


@pytest.mark.parametrize("raw", ["abc", "", "1,23,456", "12.34.5", "--3", "1..2", None])
def test_parse_number_rejects_garbage(raw):
    assert parse_number(raw) is None


def test_find_money_ignores_percent_and_dates():
    vals = [m[0] for m in find_money("Tax 10%  on 14/03/2026  Total 1,200.00")]
    assert vals == [D("1200.00")]


def test_dates_unambiguous_and_ambiguous():
    assert find_dates("2026-03-14")[0]["iso"] == "2026-03-14"
    d = find_dates("14/03/2026")[0]
    assert d["iso"] == "2026-03-14" and not d["ambiguous"]
    d = find_dates("03/28/2026")[0]
    assert d["iso"] == "2026-03-28" and not d["ambiguous"]
    d = find_dates("03/04/2026", "DMY")[0]
    assert d["iso"] == "2026-04-03" and d["ambiguous"]
    d = find_dates("03/04/2026", "MDY")[0]
    assert d["iso"] == "2026-03-04" and d["ambiguous"]


@pytest.mark.parametrize("raw,iso", [("March 14, 2026", "2026-03-14"), ("14-Mar-2026", "2026-03-14"), ("3rd Apr 2026", "2026-04-03"),
                                     ("13.10.2026", "2026-10-13")])
def test_text_dates(raw, iso):
    assert parse_date(raw)[0] == iso


def test_impossible_date_is_not_invented():
    assert parse_date("31/02/2026")[0] is None
    assert parse_date("not a date")[0] is None


def test_currency_and_keys():
    assert detect_currency("£1,200") == "GBP" and detect_currency("Total EUR 5") == "EUR" and detect_currency("Tk. 500") == "BDT"
    assert normalize_key("inv-2026/0042 ") == "INV20260042"
    assert normalize_name("Acme Industrial Supplies Inc.") == normalize_name("ACME industrial supplies, LLC")
