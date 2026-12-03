"""Number / date / currency parsing helpers. Pure functions, heavily unit-tested.

Design rule: when something is ambiguous we *report* the ambiguity instead of
silently guessing, so that the validation layer can send the record to review."""
from __future__ import annotations

import re
from datetime import date
from decimal import Decimal, InvalidOperation

CURRENCY_SYMBOLS = {"$": "USD", "€": "EUR", "£": "GBP", "₹": "INR", "৳": "BDT", "¥": "JPY",
                    "₩": "KRW", "₽": "RUB", "₺": "TRY", "₫": "VND"}
# ISO 4217 subset that is plausible on business invoices
ISO_CURRENCIES = {
    "USD", "EUR", "GBP", "JPY", "CNY", "INR", "BDT", "AUD", "CAD", "CHF", "SEK", "NOK", "DKK",
    "NZD", "SGD", "HKD", "AED", "SAR", "QAR", "KWD", "MYR", "THB", "IDR", "PHP", "VND", "KRW",
    "PKR", "LKR", "NPR", "ZAR", "NGN", "KES", "EGP", "TRY", "RUB", "PLN", "CZK", "HUF", "RON",
    "BRL", "MXN", "ARS", "CLP", "COP", "PEN", "ILS", "TWD", "UAH", "BGN", "ISK",
}
ZERO_DECIMAL = {"JPY", "KRW", "VND", "CLP", "ISK", "HUF"}
_CUR_ALT = "|".join(sorted(ISO_CURRENCIES))
_SYM = "".join(re.escape(s) for s in CURRENCY_SYMBOLS)

# a money-ish token: optional parens/minus, optional currency, digits with , or . separators
MONEY_TOKEN_RE = re.compile(
    rf"(?<![\w.,/:\-])(\()?(-)?\s?(?:(?:{_CUR_ALT})\s?|[{_SYM}]\s?|Tk\.?\s?|Rs\.?\s?)?(-)?(\d+(?:[.,]\d+)*)(\))?(?![\w/%\-])"
)


def parse_number(token: str) -> Decimal | None:
    """Parse '1,234.56', '1.234,56', '(12.00)', '-5', '$ 9.99', '1234,5' -> Decimal.
    Returns None if the token is not a well-formed number."""
    if token is None:
        return None
    s = str(token).strip().replace(" ", " ").replace(" ", " ")
    neg = False
    if s.startswith("(") and s.endswith(")"):
        neg, s = True, s[1:-1].strip()
    s = re.sub(rf"^(?:{_CUR_ALT}|Tk\.?|Rs\.?|[{_SYM}])\s*", "", s, flags=re.I)
    if s.startswith("-"):
        neg, s = True, s[1:].strip()
    s = re.sub(rf"^(?:{_CUR_ALT}|[{_SYM}])\s*", "", s, flags=re.I)
    s = re.sub(rf"\s*(?:{_CUR_ALT})$", "", s, flags=re.I)
    if not re.fullmatch(r"\d[\d.,]*", s):
        return None
    has_c, has_d = "," in s, "." in s
    if has_c and has_d:
        dec, thou = ("," , ".") if s.rfind(",") > s.rfind(".") else (".", ",")
    elif has_c:
        parts = s.split(",")
        dec, thou = (None, ",") if (len(parts) > 2 or len(parts[-1]) == 3) else (",", None)
    elif has_d:
        parts = s.split(".")
        dec, thou = (None, ".") if (len(parts) > 2) else (".", None)
        if len(parts) > 2 and not all(len(p) == 3 for p in parts[1:]):
            return None
    else:
        dec = thou = None
    if thou:
        pieces = s.split(dec)[0].split(thou) if dec else s.split(thou)
        if not (1 <= len(pieces[0]) <= 3 and all(len(p) == 3 for p in pieces[1:])):
            return None
        s = s.replace(thou, "")
    if dec:
        if s.count(dec) != 1:
            return None
        s = s.replace(dec, ".")
    try:
        val = Decimal(s)
    except InvalidOperation:
        return None
    return -val if neg else val


def find_money(line: str) -> list[tuple[Decimal, int, int, str]]:
    """All money-like numbers on a line: (value, start, end, token)."""
    out = []
    for m in MONEY_TOKEN_RE.finditer(line):
        tok = m.group(0).strip()
        paren_neg = bool(m.group(1) and m.group(5))
        val = parse_number(m.group(4))
        if val is None:
            continue
        if paren_neg or m.group(2) or m.group(3):
            val = -abs(val)
        out.append((val, m.start(), m.end(), tok))
    return out


def detect_currency(token_or_text: str) -> str | None:
    for sym, iso in CURRENCY_SYMBOLS.items():
        if sym in token_or_text:
            return iso
    m = re.search(rf"\b({_CUR_ALT})\b", token_or_text)
    if m:
        return m.group(1)
    if re.search(r"\bTk\.?\b", token_or_text):
        return "BDT"
    return None


MONTHS = {m: i + 1 for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}
_MON = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"

DATE_PATTERNS = [
    ("ymd", re.compile(r"(?<![\d/.\-])(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?![\d/.\-]\d)")),
    ("num", re.compile(r"(?<![\d/.\-])(\d{1,2})[-/.](\d{1,2})[-/.](\d{4}|\d{2})(?![\d/.\-]\d)")),
    ("dmy_text", re.compile(rf"(?<!\d)(\d{{1,2}})(?:st|nd|rd|th)?[\s\-./,]*{_MON}[\s\-./,]*(\d{{4}})(?!\d)", re.I)),
    ("mdy_text", re.compile(rf"\b{_MON}\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(\d{{4}})(?!\d)", re.I)),
]


def _mk(y, m, d):
    try:
        return date(int(y), int(m), int(d))
    except ValueError:
        return None


def find_dates(text: str, order: str = "DMY") -> list[dict]:
    """Return [{iso, ambiguous, start, end, raw}] in order of appearance."""
    found = []
    for kind, rx in DATE_PATTERNS:
        for m in rx.finditer(text):
            amb = False
            if kind == "ymd":
                d = _mk(m.group(1), m.group(2), m.group(3))
            elif kind == "num":
                a, b, y = int(m.group(1)), int(m.group(2)), m.group(3)
                if len(y) == 2:
                    y, amb = "20" + y, True
                if a > 12 and b <= 12:
                    d = _mk(y, b, a)
                elif b > 12 and a <= 12:
                    d = _mk(y, a, b)
                elif a == b:
                    d = _mk(y, a, b)
                else:
                    amb = True
                    d = _mk(y, b, a) if order == "DMY" else _mk(y, a, b)
                    if d is None:  # try the other reading
                        d = _mk(y, a, b) if order == "DMY" else _mk(y, b, a)
                        amb = d is not None and amb
            elif kind == "dmy_text":
                d = _mk(m.group(3), MONTHS[m.group(2).lower()[:3]], m.group(1))
            else:
                d = _mk(m.group(3), MONTHS[m.group(1).lower()[:3]], m.group(2))
            if d:
                found.append({"iso": d.isoformat(), "ambiguous": amb, "start": m.start(),
                              "end": m.end(), "raw": m.group(0)})
    found.sort(key=lambda x: x["start"])
    # drop overlapping matches (e.g. ymd vs num matching the same span)
    clean, last_end = [], -1
    for f in found:
        if f["start"] >= last_end:
            clean.append(f)
            last_end = f["end"]
    return clean


def parse_date(value, order: str = "DMY") -> tuple[str | None, bool]:
    """Parse a cell/text value into (iso_date, ambiguous)."""
    if value is None:
        return None, False
    if hasattr(value, "year") and hasattr(value, "month") and hasattr(value, "day"):
        return date(value.year, value.month, value.day).isoformat(), False
    ds = find_dates(str(value), order)
    if not ds:
        return None, False
    return ds[0]["iso"], ds[0]["ambiguous"]


def normalize_key(s: str | None) -> str:
    """Canonical key for invoice numbers / names (case, punctuation, whitespace-insensitive)."""
    if not s:
        return ""
    return re.sub(r"[^A-Z0-9]", "", str(s).upper())


_SUFFIXES = r"\b(?:ltd|limited|llc|inc|incorporated|corp|corporation|co|company|gmbh|plc|pty|pvt|private|sa|srl|bv|ag|llp|lp)\b\.?"


def normalize_name(s: str | None) -> str:
    if not s:
        return ""
    s = re.sub(_SUFFIXES, " ", str(s).lower())
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def quantize(d: Decimal | None, currency: str | None = None) -> Decimal | None:
    if d is None:
        return None
    places = Decimal(1) if (currency in ZERO_DECIMAL) else Decimal("0.01")
    return d.quantize(places) if abs(d.as_tuple().exponent) >= abs(places.as_tuple().exponent) else d
