"""Anti-hallucination guard. Any value proposed by an LLM must be *found in the source text*
(strings: normalised substring; amounts: an equal number printed in the text; dates: a date
that parses to the same day; currency: an ISO code or symbol present). Otherwise it is
discarded and the field stays empty, so the record is routed to manual review instead of
silently carrying an invented value."""
from __future__ import annotations

import re
import unicodedata
from decimal import Decimal, InvalidOperation

from .parsing import CURRENCY_SYMBOLS, ISO_CURRENCIES, find_dates, find_money


def _squash(s: str) -> str:
    s = unicodedata.normalize("NFKC", str(s)).casefold()
    return re.sub(r"[^0-9a-zÀ-￿]+", "", s)


class Grounder:
    def __init__(self, text: str):
        self.text = text
        self.squashed = _squash(text)
        self._amounts = None
        self._dates = None

    def string(self, v) -> bool:
        if v is None or not str(v).strip():
            return False
        q = _squash(v)
        return len(q) >= 2 and q in self.squashed

    @property
    def amounts(self) -> set[Decimal]:
        if self._amounts is None:
            vals = set()
            for ln in self.text.split("\n"):
                for val, *_ in find_money(ln):
                    vals.add(abs(val))
            self._amounts = vals
        return self._amounts

    def amount(self, v) -> bool:
        try:
            d = abs(Decimal(str(v)))
        except (InvalidOperation, ValueError):
            return False
        return any(abs(d - a) < Decimal("0.005") for a in self.amounts)

    @property
    def dates(self) -> set[str]:
        if self._dates is None:
            self._dates = {d["iso"] for o in ("DMY", "MDY") for d in find_dates(self.text, o)}
        return self._dates

    def date(self, iso) -> bool:
        return bool(iso) and str(iso) in self.dates

    def currency(self, code) -> bool:
        if not code or str(code).upper() not in ISO_CURRENCIES:
            return False
        code = str(code).upper()
        if re.search(rf"\b{code}\b", self.text):
            return True
        return any(sym in self.text for sym, iso in CURRENCY_SYMBOLS.items() if iso == code)
