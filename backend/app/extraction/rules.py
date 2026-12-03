"""Deterministic, label-driven invoice field extractor.

It is the fast path (no network, no cost) and the safety net for the LLM path.
Principles:
  * every value is read from the text and carries its evidence snippet;
  * a field that cannot be found stays ``None`` with confidence 0 (never invented);
  * confidence reflects how explicit the label was (explicit label > positional guess).
"""
from __future__ import annotations

import re
import unicodedata
from decimal import Decimal

from ..models import ExtractedInvoice, FieldValue, LineItem
from .parsing import (ISO_CURRENCIES, detect_currency, find_dates, find_money, normalize_key,
                      parse_number)

# --------------------------------------------------------------------------- labels
INV_NO_RE = re.compile(
    r"(?i)\b(?:tax\s+)?(?:invoice|inv|bill)\s*(?:no\.?|number|num\.?|#|id|ref(?:erence)?)\s*[:#.\-]?\s*"
    r"(?P<v>[A-Z0-9][A-Z0-9\-/_.]*)")
INV_COLON_RE = re.compile(r"(?i)\binvoice\s*[:#]\s*(?P<v>[A-Z0-9][A-Z0-9\-/_.]*)")
INV_TITLE_NO_RE = re.compile(r"(?i)^\s*(?:no\.?|number|#)\s*[:.]?\s*(?P<v>[A-Z0-9][A-Z0-9\-/_.]*)\s*$")

DATE_LABELS = [  # (regex, base confidence) – earlier = stronger
    (re.compile(r"(?i)\binvoice\s*date\b|\bdate\s+of\s+invoice\b|\bbill\s*date\b"), 0.97),
    (re.compile(r"(?i)\bdate\s+of\s+issue\b|\bissue\s*date\b|\bissued(?:\s+on)?\b"), 0.92),
    (re.compile(r"(?i)\bdated?\b(?!\s*of\s*birth)"), 0.85),
]
DATE_EXCLUDE = re.compile(r"(?i)\bdue\b|\bpayment\s+terms\b|\bdelivery\b|\bship(?:ping|ped)?\s+date\b|\border\s+date\b|\bservice\s+date\b|\bperiod\b")

SUPPLIER_LABELS = r"(?:from|supplier|vendor|seller|sold\s+by|issued\s+by|billed\s+from|remit\s+to|payee)"
CUSTOMER_LABELS = r"(?:bill(?:ed)?\s+to|invoice\s+to|customer|client|sold\s+to|buyer|bill\s+to\s+party)"
SHIPTO_LABELS = r"(?:ship(?:ped)?\s+to|deliver(?:ed)?\s+to|consignee)"
PARTY_LABEL_RE = re.compile(
    rf"(?i)\b(?P<sup>{SUPPLIER_LABELS})\b\s*(?:name)?\s*:?|\b(?P<cus>{CUSTOMER_LABELS})\b\s*(?:name)?\s*:?|\b(?P<shp>{SHIPTO_LABELS})\b\s*:?")

COMPANY_SUFFIX = re.compile(r"(?i)\b(ltd|limited|llc|inc|corp|corporation|gmbh|plc|pty|pvt|co|company|traders|enterprise|enterprises|industries|solutions|services|group|holdings|technologies|systems|associates|partners|studio|labs|supplies|trading|logistics|consulting)\b\.?")
NOT_A_NAME = re.compile(r"(?i)^(?:tax\s+)?invoice\b|^receipt\b|^credit\s+note|^bill\b|^statement\b|^page\b|^\d|^date\b|^original\b|^copy\b|^duplicate\b")

TOTAL_TIERS = [  # strongest first
    re.compile(r"(?i)\bgrand\s*total\b"),
    re.compile(r"(?i)\b(?:total\s+amount(?:\s+(?:due|payable))?|invoice\s+total|total\s+payable|total\s+due|amount\s+(?:due|payable)|balance\s+due|amount\s+to\s+pay)\b"),
    re.compile(r"(?i)^\W*total\W*(?:[:\-])?\s*(?:[A-Z]{3}\s*)?[\W\d]"),
]
SUBTOTAL_RE = re.compile(r"(?i)\b(?:sub[\s\-]?total|net\s+(?:amount|total|value)|total\s+(?:before|excl(?:uding|\.)?)\s+(?:tax|vat|gst)|amount\s+before\s+tax|taxable\s+(?:amount|value)|total\s+excl\.?\s*(?:tax|vat|gst))\b")
TAX_LINE_RE = re.compile(r"(?i)^\W*(?:total\s+)?(?:(?:sales\s+)?tax|vat|gst|hst|pst|igst|cgst|sgst|service\s+tax|state\s+tax)\b")
TAX_EXCLUDE = re.compile(r"(?i)\b(?:id|no\.?|number|reg(?:istration)?|invoice|tin|bin|nr)\b\s*[:#]|\btax\s+invoice\b|\bvat\s*(?:no|id|reg)|\binclusive\b|\bincl\b")
DISCOUNT_RE = re.compile(r"(?i)^\W*(?:total\s+)?(?:discount|rebate|less)\b")
SHIPPING_RE = re.compile(r"(?i)^\W*(?:(?:shipping|freight|postage|handling)(?:\s*(?:&|and)\s*handling)?(?:\s+(?:charges?|fee|cost))?|delivery\s+(?:charges?|fee|cost))\b")
CURRENCY_LABEL_RE = re.compile(r"(?i)\bcurrency\b\s*[:\-]?\s*(?P<v>[A-Z]{3})\b")
RATE_RE = re.compile(r"(\d{1,2}(?:[.,]\d{1,2})?)\s*%")

HEADER_COLS = {
    "description": r"descr\w*|item|product|particulars|service|details?|goods",
    "quantity": r"qty\.?|quantity|units?|hrs?|hours|pcs|nos",
    "unit_price": r"unit\s*(?:price|cost|rate)|price|rate|unit",
    "tax": r"tax(?:\s*%)?|vat(?:\s*%)?|gst(?:\s*%)?",
    "discount": r"disc(?:ount)?\.?(?:\s*%)?",
    "amount": r"line\s*total|amount|total|ext(?:ended)?\.?|net",
}
TOTALS_STOP_RE = re.compile(
    r"(?i)^\W*(?:sub[\s\-]?total|total|grand\s+total|tax|vat|gst|discount|shipping|freight|amount\s+due|balance|net\s+total|payment|notes?|terms|thank|bank|please|cgst|sgst|igst|rounding|handling)\b")


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKC", text.replace(" ", " ").replace(" ", " "))
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", "   ")
    return text


def _clean_value(v: str) -> str:
    return re.sub(r"\s+", " ", v).strip(" :-–—|\t")


def _lines(text: str) -> list[str]:
    return [ln.rstrip() for ln in text.split("\n")]


# ------------------------------------------------------------------ individual fields
def extract_invoice_number(lines: list[str]) -> FieldValue:
    best = FieldValue()
    for i, ln in enumerate(lines[:80]):
        for rx, conf in ((INV_NO_RE, 0.95), (INV_COLON_RE, 0.85)):
            for m in rx.finditer(ln):
                v = m.group("v").strip(".-/_")
                if not re.search(r"\d", v) or v.lower() in {"date", "no", "number"}:
                    continue
                if re.fullmatch(r"(?i)(?:19|20)\d{2}[-/.]\d{1,2}[-/.]\d{1,2}", v):
                    continue
                if conf > best.confidence:
                    best = FieldValue(v, conf, ln.strip())
        if best.confidence >= 0.95:
            return best
        # "INVOICE" title on one line, "No. 1234" on the next
        if re.match(r"(?i)^\W*(?:tax\s+)?invoice\W*$", ln) and i + 1 < len(lines):
            m = INV_TITLE_NO_RE.match(lines[i + 1])
            if m and re.search(r"\d", m.group("v")) and 0.8 > best.confidence:
                best = FieldValue(m.group("v"), 0.8, lines[i + 1].strip())
    return best


def infer_date_order(text: str, default: str) -> tuple[str, bool]:
    """A document uses one numeric date format throughout. If any date in it is unambiguous
    (e.g. 04/27/2026 or 27/04/2026) that reveals the order for the ambiguous ones."""
    dmy = mdy = False
    for m in re.finditer(r"(?<![\d/.\-])(\d{1,2})([-/.])(\d{1,2})\2(\d{4})(?!\d)", text):
        a, b = int(m.group(1)), int(m.group(3))
        if a > 12 and b <= 12:
            dmy = True
        elif b > 12 and a <= 12:
            mdy = True
    if dmy and not mdy:
        return "DMY", True
    if mdy and not dmy:
        return "MDY", True
    return default, False


def extract_date(lines: list[str], order: str, inferred: bool = False) -> tuple[FieldValue, bool]:
    best, best_amb = FieldValue(), False
    for i, ln in enumerate(lines[:100]):
        if DATE_EXCLUDE.search(ln) and not re.search(r"(?i)invoice\s*date", ln):
            continue
        for rx, base in DATE_LABELS:
            m = rx.search(ln)
            if not m:
                continue
            seg = ln[m.end():]
            ds = find_dates(seg, order)
            if not ds and i + 1 < len(lines):  # value on the next line
                ds = find_dates(lines[i + 1], order)
                seg = lines[i + 1]
            if ds:
                d = dict(ds[0])
                if inferred:
                    d["ambiguous"] = False
                conf = base - (0.15 if d["ambiguous"] else 0)
                if conf > best.confidence:
                    best = FieldValue(d["iso"], conf, (ln.strip() + (" | " + seg.strip() if seg != ln[m.end():] else "")))
                    best_amb = d["ambiguous"]
            break
    if best.value is None:  # unlabeled date near the top of the document
        for ln in lines[:20]:
            ds = find_dates(ln, order)
            if ds and not DATE_EXCLUDE.search(ln):
                amb0 = ds[0]["ambiguous"] and not inferred
                best = FieldValue(ds[0]["iso"], 0.5 - (0.15 if amb0 else 0), ln.strip())
                best_amb = amb0
                break
    return best, best_amb


def _split_cells(line: str) -> list[tuple[int, str]]:
    """Split a line into cells separated by 3+ spaces, keeping start offsets."""
    return [(m.start(), m.group(0).strip()) for m in re.finditer(r"\S(?:.*?\S)?(?=\s{3,}|$)", line)]


def _party_from_lines(lines: list[str], idx: int, m: re.Match, label_matches: list[re.Match]) -> str | None:
    """Value for the label ``m`` found on ``lines[idx]``."""
    ln = lines[idx]
    # value on the same line: from label end up to the next label on that line / next big gap
    nxt = [x for x in label_matches if x.start() > m.start()]
    end = nxt[0].start() if nxt else len(ln)
    inline = _clean_value(ln[m.end():end])
    inline = re.split(r"\s{3,}", inline)[0] if not nxt else inline
    if inline and not re.fullmatch(r"[:\-\s]*", inline) and not NOT_A_NAME.match(inline):
        return inline
    # label alone (or side-by-side labels): the value is on the next non-empty line
    j = idx + 1
    while j < len(lines) and not lines[j].strip():
        j += 1
    if j >= len(lines):
        return None
    below = lines[j]
    if len(label_matches) > 1:  # columns: align by cell order, then by character offset
        label_cells = [(x.start(), x) for x in label_matches]
        cells = _split_cells(below)
        if len(cells) == len(label_cells):
            k = [x for _, x in label_cells].index(m)
            return _clean_value(cells[k][1]) or None
        start = m.start()
        stop = nxt[0].start() if nxt else len(below)
        seg = _clean_value(below[start:stop]) if len(below) > start else ""
        return seg or None
    first = _clean_value(re.split(r"\s{3,}", below.strip())[0])
    return first if first and not PARTY_LABEL_RE.match(first) else None


def extract_parties(lines: list[str]) -> tuple[FieldValue, FieldValue]:
    sup, cus = FieldValue(), FieldValue()
    for idx, ln in enumerate(lines[:60]):
        ms = list(PARTY_LABEL_RE.finditer(ln))
        for m in ms:
            kind = "sup" if m.group("sup") else "cus" if m.group("cus") else None
            if not kind:
                continue
            lab = (m.group("sup") or m.group("cus")).lower()
            # "company" alone is weak; "customer"/"client" followed by id are not names
            val = _party_from_lines(lines, idx, m, ms)
            if not val or len(val) < 2 or len(val) > 90:
                continue
            if re.match(r"(?i)^(?:id|no\.?|number|code|ref|address|email|phone|tel|vat|tax)\b", val):
                continue
            conf = 0.5 if lab == "company" else 0.93
            if kind == "sup" and conf > sup.confidence:
                sup = FieldValue(val, conf, ln.strip())
            if kind == "cus" and conf > cus.confidence:
                cus = FieldValue(val, conf, ln.strip())
    if sup.value is None:  # first plausible line of the document = letterhead
        for ln in lines[:12]:
            s = _clean_value(re.split(r"\s{3,}", ln.strip())[0]) if ln.strip() else ""
            if not s or NOT_A_NAME.match(s) or len(s) > 70 or len(s) < 3:
                continue
            if PARTY_LABEL_RE.search(s) or re.search(r"(?i)invoice|@|www\.|http|\bphone\b|\btel\b", s):
                continue
            conf = 0.8 if COMPANY_SUFFIX.search(s) else 0.5
            sup = FieldValue(s, conf, ln.strip())
            break
    return sup, cus


def _last_amount(line: str, after: int = 0):
    ms = [x for x in find_money(line) if x[1] >= after]
    # ignore percentages' numbers: they are excluded by the token regex already
    return ms[-1] if ms else None


def _amount_for_label(lines: list[str], i: int, m_end: int) -> tuple[Decimal, str] | None:
    am = _last_amount(lines[i], m_end)
    if am:
        return am[0], lines[i].strip()
    # value on the following line
    if i + 1 < len(lines):
        ms = find_money(lines[i + 1])
        if len(ms) == 1 and len(lines[i + 1].split()) <= 3:
            return ms[0][0], (lines[i].strip() + " | " + lines[i + 1].strip())
    return None


def extract_amounts(lines: list[str]) -> dict[str, FieldValue]:
    out: dict[str, FieldValue] = {}
    tax_parts: list[tuple[Decimal, str, Decimal | None]] = []  # (amount, evidence, rate % on that line)
    total_cands: list[tuple[int, int, Decimal, str]] = []  # (tier, line_idx, value, evidence)
    for i, ln in enumerate(lines):
        if not ln.strip():
            continue
        # --- subtotal
        m = SUBTOTAL_RE.search(ln)
        if m:
            r = _amount_for_label(lines, i, m.end())
            if r:
                out["subtotal"] = FieldValue(r[0], 0.95, r[1])  # last one wins (multi-page)
            continue
        # --- discount / shipping
        if DISCOUNT_RE.match(ln) and len(find_money(ln)) <= 1:
            r = _amount_for_label(lines, i, 0)
            if r:
                out["discount"] = FieldValue(abs(r[0]), 0.9, r[1])
            continue
        if SHIPPING_RE.match(ln) and len(find_money(ln)) <= 1:  # a table row has qty/price/amount
            r = _amount_for_label(lines, i, 0)
            if r:
                out["shipping"] = FieldValue(r[0], 0.9, r[1])
            continue
        # --- tax lines (may be several: CGST + SGST)
        if TAX_LINE_RE.match(ln) and not TAX_EXCLUDE.search(ln):
            ms = find_money(ln)
            # drop the rate token ("VAT 10%" is not money; regex already skips %), keep the last number
            if ms:
                rm = RATE_RE.search(ln)
                tax_parts.append((ms[-1][0], ln.strip(), (parse_number(rm.group(1)) if rm else None)))
            continue
        # --- totals
        for tier, rx in enumerate(TOTAL_TIERS):
            m = rx.search(ln)
            if m and not SUBTOTAL_RE.search(ln) and not re.search(r"(?i)\btotal\s+(?:tax|vat|gst|discount|qty|quantity|items|units|hours)", ln):
                r = _amount_for_label(lines, i, m.end() if tier < 2 else 0)
                if r:
                    total_cands.append((tier, i, r[0], r[1]))
                break
    if total_cands:
        best_tier = min(t for t, *_ in total_cands)
        pick = [c for c in total_cands if c[0] == best_tier][-1]
        conf = {0: 0.97, 1: 0.93, 2: 0.88}[best_tier]
        out["total"] = FieldValue(pick[2], conf, pick[3])
    if tax_parts:
        # a repeated identical tax line (multi-page repeat) should not be double counted
        uniq = list(dict.fromkeys(tax_parts))
        out["tax"] = FieldValue(sum((v for v, _, _ in uniq), Decimal(0)), 0.93 if len(uniq) == 1 else 0.85,
                                " ; ".join(e for _, e, _ in uniq))
        rates = [r for _, _, r in uniq]
        if rates and all(r is not None for r in rates):  # only when EVERY tax line states its rate
            out["tax_rate"] = FieldValue(sum(rates, Decimal(0)), 0.8, uniq[0][1])
    return out


def extract_currency(text: str, lines: list[str], total_evidence: str | None) -> FieldValue:
    m = CURRENCY_LABEL_RE.search(text)
    if m and m.group("v").upper() in ISO_CURRENCIES:
        return FieldValue(m.group("v").upper(), 0.97, m.group(0))
    if total_evidence:
        c = detect_currency(total_evidence)
        if c:
            return FieldValue(c, 0.9 if not total_evidence.strip().startswith("$") or re.search(r"\bUSD\b", total_evidence) else 0.7, total_evidence)
    counts: dict[str, int] = {}
    for ln in lines:
        for code in re.findall(r"\b([A-Z]{3})\b", ln):
            if code in ISO_CURRENCIES:
                counts[code] = counts.get(code, 0) + 1
        for sym, iso in {"$": "USD", "€": "EUR", "£": "GBP", "₹": "INR", "৳": "BDT", "¥": "JPY"}.items():
            if sym in ln:
                counts[iso] = counts.get(iso, 0) + 1
    if counts:
        cur = max(counts, key=counts.get)
        symbol_only = not re.search(rf"\b{cur}\b", text)
        return FieldValue(cur, 0.65 if (symbol_only and cur == "USD") else 0.8, f"currency indicators seen {counts[cur]}x")
    return FieldValue()


# ------------------------------------------------------------------------ line items
def _header_columns(line: str) -> list[str] | None:
    low = line.lower()
    hits = []
    for name, pat in HEADER_COLS.items():
        for m in re.finditer(rf"(?<![a-z]){pat}(?![a-z])", low):
            hits.append((m.start(), name, m.end()))
            break
    if not any(n == "description" for _, n, _ in hits):
        return None
    hits.sort()
    # drop overlapping hits (e.g. "unit price" also matches "price"/"unit")
    cols, last_end = [], -1
    full = sorted(hits)
    for pos, name, end in full:
        if pos >= last_end:
            cols.append(name)
            last_end = end
    # 'unit price' handled: the more specific pattern consumed the span first only if sorted by pos
    nums = [c for c in cols if c != "description"]
    if "amount" not in nums and "unit_price" not in nums:
        return None
    return cols


def extract_line_items(lines: list[str]) -> list[LineItem]:
    items: list[LineItem] = []
    i = 0
    n = len(lines)
    while i < n:
        cols = _header_columns(lines[i]) if len(lines[i].split()) >= 2 else None
        if not cols:
            i += 1
            continue
        numeric_cols = [c for c in cols if c != "description"]
        # an unlabeled leading "#" / "no" column is simply ignored
        j = i + 1
        block: list[LineItem] = []
        while j < n:
            ln = lines[j]
            if not ln.strip():
                j += 1
                if block and j < n and (TOTALS_STOP_RE.match(lines[j]) or SUBTOTAL_RE.search(lines[j])):
                    break
                continue
            if TOTALS_STOP_RE.match(ln) or SUBTOTAL_RE.search(ln) or _header_columns(ln):
                break
            row = _parse_row(ln, numeric_cols)
            if row is None:
                if block and not find_money(ln) and len(ln.strip()) < 80 and not re.match(r"(?i)\s*(?:page|invoice|continued|bill|from|date)\b", ln):
                    prev = block[-1]
                    prev.description = _clean_value((prev.description or "") + " " + ln.strip())
                j += 1
                continue
            block.append(row)
            j += 1
        if block:
            items.extend(block)
            i = j
        else:
            i += 1
    return items


def _parse_row(line: str, numeric_cols: list[str]) -> LineItem | None:
    toks = line.split()
    if not toks:
        return None
    # take numeric tokens from the right
    need = len(numeric_cols)
    nums: list[Decimal] = []
    k = len(toks)
    while k > 0 and len(nums) < need:
        t = toks[k - 1]
        if t.upper() in ISO_CURRENCIES or t in {"$", "€", "£", "₹", "৳", "¥", "x", "X"}:
            k -= 1
            continue
        t_clean = t.rstrip("%")
        v = parse_number(t_clean) if not t.endswith("%") or "tax" in numeric_cols or "discount" in numeric_cols else None
        if v is None:
            break
        nums.append(v)
        k -= 1
    nums.reverse()
    desc_toks = toks[:k]
    if not nums or not desc_toks:
        return None
    if len(nums) < need:
        # tolerate rows that miss optional columns (e.g. no tax / no discount): drop them
        cols = list(numeric_cols)
        for opt in ("tax", "discount"):
            while len(cols) > len(nums) and opt in cols:
                cols.remove(opt)
        if len(cols) != len(nums):
            if len(nums) >= 1 and "amount" in numeric_cols:
                cols = ["amount"] if len(nums) == 1 else cols[-len(nums):]
            else:
                return None
    else:
        cols = list(numeric_cols)
    mapped = dict(zip(cols, nums))
    desc = " ".join(desc_toks)
    desc = re.sub(r"^\(?\d{1,3}[.)]?\s+(?=\D)", "", desc)  # leading row number
    desc = _clean_value(desc)
    if not desc or not re.search(r"[A-Za-z]", desc):
        return None
    amount = mapped.get("amount")
    unit_price = mapped.get("unit_price")
    qty = mapped.get("quantity")
    return LineItem(description=desc, quantity=qty, unit_price=unit_price, amount=amount, confidence=0.85)


# ------------------------------------------------------------------------ entry point
def extract_with_rules(text: str, date_order: str = "DMY") -> ExtractedInvoice:
    text = _norm(text)
    lines = _lines(text)
    inv = ExtractedInvoice(method="rules", text=text)
    f = inv.fields
    f["invoice_number"] = extract_invoice_number(lines)
    order, inferred = infer_date_order(text, date_order)
    f["invoice_date"], amb = extract_date(lines, order, inferred)
    if amb:
        inv.notes.append("ambiguous_date")
    f["supplier_name"], f["customer_name"] = extract_parties(lines)
    amounts = extract_amounts(lines)
    for k in ("subtotal", "tax", "total", "discount", "shipping", "tax_rate"):
        f[k] = amounts.get(k, FieldValue())
    f["currency"] = extract_currency(text, lines, f["total"].evidence if f["total"].value is not None else None)
    inv.line_items = extract_line_items(lines)
    return inv


def find_invoice_number(text: str) -> str | None:
    """Cheap probe used by the segmenter (which page starts a new invoice?)."""
    fv = extract_invoice_number(_lines(_norm(text)))
    return fv.value if fv.confidence >= 0.8 else None
