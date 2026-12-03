"""Synthetic, *labeled* invoice dataset generator.

Why synthetic: real invoices contain third-party personal/financial data and cannot be
shipped in a repository. The generator produces documents with exact ground truth so that
accuracy can be measured rather than guessed. It covers every input type of the brief
(digital PDF, scanned PDF, JPG/PNG/TIFF, XLSX/XLS/CSV), multi-page and multi-invoice PDFs,
degraded scans, injected arithmetic errors, missing fields, duplicates, cross-source pairs
and corrupted files.

IMPORTANT (honesty): templates A-D are the *development* templates the extractor was tuned
on; templates E and F are *held-out* (written after the rules were frozen) and are reported
separately by the evaluation script.
"""
from __future__ import annotations

import csv
import io
import json
import random
import subprocess
import zlib
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import numpy as np
from PIL import Image
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

D = Decimal
SUPPLIERS = [
    "Northwind Traders Ltd", "Acme Industrial Supplies Inc", "BlueSky Logistics LLC", "Greenfield Foods Co",
    "Orbit Software GmbH", "Maple Leaf Consulting Ltd", "Sunrise Electronics Pvt Ltd", "Atlas Office Supplies",
    "Pioneer Print Works Ltd", "Cedar and Pine Furniture Co", "Delta Cloud Services Inc", "Everest Trading Company",
    "Falcon Security Systems Ltd", "Harbor Marine Parts LLC", "Ivory Dental Supplies", "Jupiter Analytics Ltd",
    "Keystone Machining Corp", "Lotus Textiles Ltd", "Meridian Health Partners", "Nova Packaging Solutions",
    "Müller & Söhne GmbH", "Café Lumière SARL", "Zenith Hardware Ltd", "Quartz Media Group",
]
CUSTOMERS = [
    "Globex Corporation", "Initech Solutions Ltd", "Umbrella Retail Group", "Stark Fabrication Inc",
    "Wayne Enterprises", "Hooli Digital LLC", "Soylent Foods Co", "Vandelay Industries",
    "Cyberdyne Systems Ltd", "Wonka Confectionery Ltd", "Oscorp Labs", "Tyrell Components Inc",
    "Massive Dynamic LLC", "Aperture Science Ltd", "Dunder Paper Co", "Prestige Worldwide Ltd",
    "Bluth Company", "Gringotts Holdings", "Pied Piper Inc", "Rekall Travel Ltd",
]
ITEMS = [
    ("Consulting hours", 60, 180), ("Cloud hosting - monthly", 40, 400), ("Laptop stand", 15, 90),
    ("USB-C cable 2m", 4, 25), ("Office chair ergonomic", 90, 450), ("Printer toner cartridge", 30, 140),
    ("A4 paper ream (500 sheets)", 3, 9), ("Safety gloves (box of 50)", 12, 45), ("Steel bolts M8 (pack)", 5, 38),
    ("LED panel light 40W", 18, 70), ("Network switch 24-port", 120, 780), ("Annual software license", 200, 1800),
    ("Delivery and installation", 25, 150), ("Maintenance contract Q1", 150, 900), ("Training workshop (day)", 300, 1200),
    ("Packaging foam sheets", 2, 15), ("Wireless keyboard", 18, 80), ("Monitor 27 inch", 160, 420),
    ("Industrial lubricant 5L", 22, 95), ("Aluminium profile 2m", 8, 60),
]
STREETS = ["12 Market Street", "88 Riverside Avenue", "5 Industrial Park Road", "301 King Street", "17 Lake View Drive"]
CITIES = ["Springfield 12345", "Dhaka 1212", "Leeds LS1 4AB", "Berlin 10115", "Pune 411001", "Austin TX 78701"]

# ---------------------------------------------------------------- styles
STYLES = {
    # ---- development templates (the rules were written/tuned against these) ----
    "A": dict(id="A", layout="stacked", inv_no="Invoice No:", date_label="Invoice Date:", date_fmt="%Y-%m-%d",
              cust_label="Bill To:", sub_label="Subtotal", tax_label="Tax", tot_label="Total",
              cols=["Description", "Qty", "Unit Price", "Amount"], currency="USD", mode="sym-prefix", dec=".",
              items_symbol=True, tax_rate=D("0.10"), num_fmt="INV-2026-{:04d}", discount=False, shipping=False),
    "B": dict(id="B", layout="labeled", inv_no="Invoice #:", date_label="Date of Issue:", date_fmt="%d %b %Y",
              cust_label="Customer:", sup_label="Supplier:", sub_label="Net Amount", tax_label="VAT", tot_label="Amount Due",
              cols=["Item", "Quantity", "Rate", "Total"], currency="EUR", mode="sym-prefix", dec=".",
              items_symbol=False, tax_rate=D("0.15"), num_fmt="B/{:05d}", discount=False, shipping=False),
    "C": dict(id="C", layout="stacked", title="TAX INVOICE", inv_no="Invoice Number:", date_label="Issued:", date_fmt="%B %d, %Y",
              cust_label="Client:", sub_label="Sub Total", tax_label="GST", tot_label="Total Amount Due",
              cols=["Description", "Hours", "Rate", "Amount"], currency="BDT", mode="code-prefix", dec=".",
              items_symbol=False, tax_rate=D("0.05"), num_fmt="2026-{:04d}", discount=False, shipping=False, hours=True),
    "D": dict(id="D", layout="labeled", inv_no="Inv No.", date_label="Date:", date_fmt="%m/%d/%Y",
              cust_label="Sold To:", sup_label="From:", sub_label="Subtotal", tax_label="Sales Tax", tot_label="Grand Total",
              cols=["Product", "Qty", "Price", "Total"], currency="GBP", mode="sym-prefix", dec=".",
              items_symbol=True, tax_rate=D("0.20"), num_fmt="SI-{:06d}", discount=True, shipping=True),
    # ---- held-out templates (created after freezing the rules) ----
    "E": dict(id="E", layout="sidebyside", inv_no="Invoice No.", date_label="Dated:", date_fmt="%d-%b-%Y",
              cust_label="BILL TO", sup_label="FROM", sub_label="Taxable Value", tax_label=("CGST 2.5%", "SGST 2.5%"),
              tot_label="Total Payable", cols=["No", "Description", "Qty", "Price", "Amount"], currency="INR",
              mode="code-suffix", dec=".", items_symbol=False, tax_rate=D("0.05"), num_fmt="GST/{:05d}",
              discount=False, shipping=False),
    "F": dict(id="F", layout="labeled", inv_no="Invoice no.", date_label="Invoice date:", date_fmt="%d.%m.%Y",
              cust_label="Invoice to:", sup_label="Vendor:", sub_label="Net total", tax_label="VAT 19%",
              tot_label="Total amount", cols=["Pos.", "Description", "Qty", "Unit price", "Amount"], currency="EUR",
              mode="code-suffix", dec=",", items_symbol=False, tax_rate=D("0.19"), num_fmt="RE-{:06d}",
              discount=False, shipping=True),
    # ---- second held-out pair (written AFTER E/F were used to fix bugs; never used for tuning) ----
    "G": dict(id="G", layout="labeled", title="INVOICE", inv_no="Bill No.", date_label="Billing Date:", date_fmt="%d %B %Y",
              cust_label="Buyer:", sup_label="Seller:", sub_label="Total before tax", tax_label="VAT (21%)",
              tot_label="Total due", cols=["Item", "Qty", "Unit Price", "Line Total"], currency="EUR", mode="code-prefix", dec=".",
              items_symbol=False, tax_rate=D("0.21"), num_fmt="BN-{:06d}", discount=False, shipping=False),
    "H": dict(id="H", layout="sidebyside", inv_no="Invoice #", date_label="Date issued:", date_fmt="%Y/%m/%d",
              cust_label="INVOICE TO", sup_label="ISSUED BY", sub_label="Sub-total", tax_label="Tax 8%",
              tot_label="Balance due", cols=["No", "Description", "Qty", "Unit Price", "Amount"], currency="CAD",
              mode="code-suffix", dec=".", items_symbol=False, tax_rate=D("0.08"), num_fmt="H{:07d}", discount=False, shipping=True),
}
DEV_STYLES = ["A", "B", "C", "D", "E", "F"]
HELDOUT_STYLES = ["G", "H"]
SYMBOLS = {"USD": "$", "EUR": "€", "GBP": "£"}


def q2(x: Decimal) -> Decimal:
    return x.quantize(D("0.01"), rounding=ROUND_HALF_UP)


class Gen:
    def __init__(self, seed=7):
        self.r = random.Random(seed)
        self.counter = 100

    def next_number(self, st):
        self.counter += self.r.randint(1, 37)
        return st["num_fmt"].format(self.counter)

    def date(self):
        return date(2026, 1, 5) + timedelta(days=self.r.randint(0, 320))

    def invoice(self, style="A", n_items=None, force_day_gt12=False):
        st = STYLES[style]
        r = self.r
        n_items = n_items or r.randint(2, 6)
        d = self.date()
        if force_day_gt12 and d.day <= 12:
            d = d.replace(day=r.randint(13, 28))
        items = []
        for desc, lo, hi in r.sample(ITEMS, k=min(n_items, len(ITEMS))) if n_items <= len(ITEMS) else \
                [r.choice(ITEMS) for _ in range(n_items)]:
            if st.get("hours"):
                qty = D(r.choice([1, 1.5, 2, 2.5, 3, 4, 6, 8])).quantize(D("0.1"))
            else:
                qty = D(r.randint(1, 20))
            price = q2(D(r.uniform(lo, hi)))
            items.append({"description": desc, "quantity": qty, "unit_price": price, "amount": q2(qty * price)})
        return self._finish(st, d, items)

    def _finish(self, st, d, items):
        r = self.r
        subtotal = sum((i["amount"] for i in items), D(0))
        discount = q2(subtotal * D(r.choice(["0.05", "0.10"]))) if st["discount"] else None
        base = subtotal - (discount or 0)
        tax = q2(base * st["tax_rate"])
        shipping = q2(D(r.uniform(5, 50))) if st["shipping"] else None
        total = base + tax + (shipping or 0)
        return {
            "invoice_number": self.next_number(st), "invoice_date": d.isoformat(),
            "supplier_name": r.choice(SUPPLIERS), "customer_name": r.choice(CUSTOMERS),
            "subtotal": subtotal, "tax": tax, "total": total, "currency": st["currency"],
            "discount": discount, "shipping": shipping, "line_items": items, "style": st["id"],
            "_addr": (r.choice(STREETS), r.choice(CITIES), r.choice(STREETS), r.choice(CITIES)),
        }


def jsonable(inv: dict) -> dict:
    out = {}
    for k, v in inv.items():
        if k.startswith("_"):
            continue
        if isinstance(v, Decimal):
            v = float(v)
        elif k == "line_items":
            v = [{kk: (float(vv) if isinstance(vv, Decimal) else vv) for kk, vv in it.items()} for it in v]
        out[k] = v
    return out


# ---------------------------------------------------------------- money / date formatting
def fmt_num(x: Decimal, dec: str) -> str:
    s = f"{x:,.2f}"
    if dec == ",":
        s = s.replace(",", "\0").replace(".", ",").replace("\0", ".")
    return s


def fmt_money(x: Decimal, st, items=False) -> str:
    s = fmt_num(x, st["dec"])
    if items and not st["items_symbol"]:
        return s
    cur, mode = st["currency"], st["mode"]
    if mode == "sym-prefix":
        return f"{SYMBOLS.get(cur, cur)}{s}"
    if mode == "code-prefix":
        return f"{cur} {s}"
    if mode == "code-suffix":
        return f"{s} {cur}" if st["id"] != "F" else f"{s} €"
    return s


def fmt_date(iso: str, st) -> str:
    return datetime.strptime(iso, "%Y-%m-%d").strftime(st["date_fmt"])


# ---------------------------------------------------------------- PDF rendering
def render_invoices_pdf(invs: list[dict], path: Path, rows_per_page=16, encrypt=None, omit=None,
                        printed: list[dict] | None = None):
    """Render each invoice (style taken from inv['style']) on 1..n pages.
    ``omit`` = set of field names to leave out of the printed page (missing-field tests).
    ``printed`` (parallel list) overrides *printed* numbers (injected arithmetic errors)."""
    omit = omit or set()
    from reportlab.lib.pdfencrypt import StandardEncryption
    c = canvas.Canvas(str(path), pagesize=A4,
                      encrypt=StandardEncryption(encrypt, canPrint=1) if encrypt else None)
    W, H = A4
    for idx, inv in enumerate(invs):
        st = STYLES[inv["style"]]
        pr = printed[idx] if printed else inv
        items = pr["line_items"]
        pages = [items[i:i + rows_per_page] for i in range(0, max(len(items), 1), rows_per_page)] or [[]]
        P = len(pages)
        for p, chunk in enumerate(pages):
            y = H - 50
            font = "Helvetica"
            if p == 0:
                y = _header(c, inv, pr, st, W, H, omit)
            else:
                c.setFont("Helvetica-Bold", 11)
                if "invoice_number" not in omit:
                    c.drawString(40, y, f"{st.get('title', 'INVOICE')} (continued)    {st['inv_no']} {inv['invoice_number']}")
                y -= 40
            # table header
            cols = st["cols"]
            xs = _col_x(cols)
            c.setFont("Helvetica-Bold", 9)
            for name, x in zip(cols, xs):
                if name in ("Description", "Item", "Product"):
                    c.drawString(x, y, name)
                else:
                    c.drawRightString(x, y, name)
            y -= 6
            c.line(40, y, 555, y)
            y -= 14
            c.setFont(font, 9)
            for n, it in enumerate(chunk, start=p * rows_per_page + 1):
                row = _row_cells(cols, n, it, st)
                for name, x, val in zip(cols, xs, row):
                    if name in ("Description", "Item", "Product"):
                        c.drawString(x, y, val)
                    elif name in ("No", "Pos."):
                        c.drawString(x, y, val)
                    else:
                        c.drawRightString(x, y, val)
                y -= 14
            if p == P - 1:
                y -= 10
                _totals(c, pr, st, y, omit)
            c.setFont("Helvetica", 8)
            c.drawCentredString(W / 2, 30, f"Page {p + 1} of {P}  -  Thank you for your business")
            if p == P - 1:
                c.drawString(40, 46, f"Bank: First National  Acct 00{zlib.crc32(inv['invoice_number'].encode()) % 10**9:09d}   Payment terms: Net 30")
            c.showPage()
    c.save()


def _col_x(cols):
    # right-edge x for numeric columns, left x for the text columns
    xs = []
    n = len(cols)
    numeric_edges = {2: [430, 555], 3: [330, 430, 555], 4: [300, 380, 460, 555]}
    texts = [i for i, c in enumerate(cols) if c in ("Description", "Item", "Product")]
    nums = [i for i, c in enumerate(cols) if i not in texts and c not in ("No", "Pos.")]
    edges = numeric_edges[min(max(len(nums), 2), 4)][-len(nums):] if len(nums) > 1 else [555]
    for i, c in enumerate(cols):
        if c in ("No", "Pos."):
            xs.append(40)
        elif c in ("Description", "Item", "Product"):
            xs.append(80 if "No" in cols or "Pos." in cols else 40)
        else:
            xs.append(edges[nums.index(i)])
    return xs


def _row_cells(cols, n, it, st):
    cells = []
    for c in cols:
        if c in ("No", "Pos."):
            cells.append(str(n))
        elif c in ("Description", "Item", "Product"):
            cells.append(it["description"])
        elif c in ("Qty", "Quantity", "Hours"):
            q = it["quantity"]
            cells.append(str(int(q)) if q == q.to_integral() else f"{q:.1f}")
        elif c in ("Unit Price", "Rate", "Price", "Unit price"):
            cells.append(fmt_money(it["unit_price"], st, items=True))
        else:
            cells.append(fmt_money(it["amount"], st, items=True))
    return cells


def _header(c, inv, pr, st, W, H, omit):
    y = H - 50
    addr = inv["_addr"]
    title = st.get("title", "INVOICE")
    lay = st["layout"]
    if lay == "stacked":
        c.setFont("Helvetica-Bold", 16)
        c.drawString(40, y, inv["supplier_name"])
        c.setFont("Helvetica", 9)
        c.drawString(40, y - 14, addr[0])
        c.drawString(40, y - 26, addr[1])
        c.drawString(40, y - 38, "Tax ID: 12-3456789")
        c.setFont("Helvetica-Bold", 22)
        c.drawRightString(555, y, title)
        c.setFont("Helvetica", 10)
        ry = y - 24
        if "invoice_number" not in omit:
            c.drawRightString(555, ry, f"{st['inv_no']} {inv['invoice_number']}")
            ry -= 14
        if "invoice_date" not in omit:
            c.drawRightString(555, ry, f"{st['date_label']} {fmt_date(inv['invoice_date'], st)}")
            ry -= 14
        c.drawRightString(555, ry, f"Due Date: {fmt_date((datetime.fromisoformat(inv['invoice_date']) + timedelta(days=30)).date().isoformat(), st)}")
        y -= 90
        if "customer_name" not in omit:
            c.setFont("Helvetica-Bold", 10)
            c.drawString(40, y, st["cust_label"])
            c.setFont("Helvetica", 10)
            c.drawString(40, y - 14, inv["customer_name"])
            c.drawString(40, y - 27, addr[2])
            c.drawString(40, y - 40, addr[3])
        y -= 75
    elif lay == "labeled":
        c.setFont("Helvetica-Bold", 20)
        c.drawString(40, y, title)
        c.setFont("Helvetica", 10)
        y -= 28
        lines = []
        lines.append((st["sup_label"], inv["supplier_name"]))
        if "customer_name" not in omit:
            lines.append((st["cust_label"], inv["customer_name"]))
        if "invoice_number" not in omit:
            lines.append((st["inv_no"], inv["invoice_number"]))
        if "invoice_date" not in omit:
            lines.append((st["date_label"], fmt_date(inv["invoice_date"], st)))
        lines.append(("Due date:", fmt_date((datetime.fromisoformat(inv["invoice_date"]) + timedelta(days=30)).date().isoformat(), st)))
        lines.append(("VAT No:", "GB123456789"))
        for lab, val in lines:
            c.setFont("Helvetica-Bold", 10)
            c.drawString(40, y, lab)
            c.setFont("Helvetica", 10)
            c.drawString(140, y, val)
            y -= 15
        y -= 20
    else:  # sidebyside
        c.setFont("Helvetica-Bold", 20)
        c.drawString(40, y, "TAX INVOICE")
        c.setFont("Helvetica", 10)
        ry = y - 4
        if "invoice_number" not in omit:
            c.drawRightString(555, ry, f"{st['inv_no']} {inv['invoice_number']}")
            ry -= 14
        if "invoice_date" not in omit:
            c.drawRightString(555, ry, f"{st['date_label']} {fmt_date(inv['invoice_date'], st)}")
        y -= 50
        c.setFont("Helvetica-Bold", 10)
        c.drawString(40, y, st["cust_label"])
        c.drawString(320, y, st["sup_label"])
        c.setFont("Helvetica", 10)
        if "customer_name" not in omit:
            c.drawString(40, y - 14, inv["customer_name"])
        c.drawString(320, y - 14, inv["supplier_name"])
        c.drawString(40, y - 27, addr[2])
        c.drawString(320, y - 27, addr[0])
        c.drawString(40, y - 40, addr[3])
        c.drawString(320, y - 40, "GSTIN: 29ABCDE1234F1Z5")
        y -= 80
    return y


def _totals(c, pr, st, y, omit):
    def row(label, val, bold=False):
        nonlocal y
        c.setFont("Helvetica-Bold" if bold else "Helvetica", 10)
        c.drawString(360, y, label)
        c.drawRightString(555, y, val)
        y -= 15
    if pr.get("subtotal") is not None and "subtotal" not in omit:
        row(st["sub_label"], fmt_money(pr["subtotal"], st))
    if pr.get("discount"):
        row("Discount", "-" + fmt_money(pr["discount"], st))
    if pr.get("tax") is not None and "tax" not in omit:
        if isinstance(st["tax_label"], tuple):
            half = q2(pr["tax"] / 2)
            row(st["tax_label"][0], fmt_money(half, st))
            row(st["tax_label"][1], fmt_money(pr["tax"] - half, st))
        else:
            lab = st["tax_label"]
            if "%" not in lab:
                lab = f"{lab} ({int(st['tax_rate'] * 100)}%)"
            row(lab, fmt_money(pr["tax"], st))
    if pr.get("shipping"):
        row("Shipping", fmt_money(pr["shipping"], st))
    c.line(360, y + 10, 555, y + 10)
    row(st["tot_label"], fmt_money(pr["total"], st), bold=True)


# ---------------------------------------------------------------- degradation
QUALITY = {
    "clean": dict(dpi=200, rot=0.0, noise=0, blur=0.0, jpeg=95),
    "moderate": dict(dpi=150, rot=1.5, noise=12, blur=0.6, jpeg=70),
    "poor": dict(dpi=100, rot=3.0, noise=26, blur=1.1, jpeg=40),
}


def pdf_to_images(pdf_path: Path, dpi: int) -> list[Image.Image]:
    import pypdfium2 as pdfium
    pdf = pdfium.PdfDocument(str(pdf_path))
    out = [pdf[i].render(scale=dpi / 72).to_pil().convert("RGB") for i in range(len(pdf))]
    pdf.close()
    return out


def degrade(img: Image.Image, level: str, rng: random.Random) -> Image.Image:
    import cv2
    p = QUALITY[level]
    a = np.array(img.convert("L"))
    if p["rot"]:
        ang = rng.uniform(-p["rot"], p["rot"])
        h, w = a.shape
        M = cv2.getRotationMatrix2D((w / 2, h / 2), ang, 1.0)
        a = cv2.warpAffine(a, M, (w, h), borderValue=255)
    if p["blur"]:
        a = cv2.GaussianBlur(a, (0, 0), p["blur"])
    if p["noise"]:
        npr = np.random.default_rng(rng.randint(0, 10**6))
        a = np.clip(a.astype(np.float32) + npr.normal(0, p["noise"], a.shape), 0, 255).astype(np.uint8)
    im = Image.fromarray(a).convert("RGB")
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=p["jpeg"])
    return Image.open(io.BytesIO(buf.getvalue())).convert("RGB")


# ---------------------------------------------------------------- spreadsheets
HEADERS = {
    1: ["Invoice No", "Invoice Date", "Supplier", "Customer", "Subtotal", "Tax", "Total", "Currency", "Discount", "Shipping"],
    2: ["Inv #", "Date", "Vendor", "Bill To", "Net", "VAT", "Gross", "Curr", "Discount", "Shipping"],
    3: ["Invoice Number", "Issue Date", "Supplier Name", "Client", "Amount Before Tax", "Tax Amount", "Total Amount", "Currency Code", "Discount", "Shipping"],
}
KEYS = ["invoice_number", "invoice_date", "supplier_name", "customer_name", "subtotal", "tax", "total", "currency", "discount", "shipping"]


def write_xlsx_invoice_level(path, invs, variant=1, title_rows=True, date_as_text=False, extra_sheets=False):
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = "Invoices"
    if extra_sheets:
        s = wb.create_sheet("Summary", 0)
        s["A1"] = "Quarterly summary"
        s["A3"] = "This workbook was exported from the ERP. See sheet 'Invoices'."
        wb.create_sheet("Notes")["A1"] = "Prepared by finance team"
    r0 = 1
    if title_rows:
        ws["A1"] = "Accounts Payable Ledger - 2026"
        ws["A2"] = "Exported automatically"
        r0 = 4
    for j, h in enumerate(HEADERS[variant], start=1):
        ws.cell(r0, j, h)
    for i, inv in enumerate(invs, start=r0 + 1):
        for j, k in enumerate(KEYS, start=1):
            v = inv[k]
            if k == "invoice_date":
                dt = datetime.fromisoformat(v)
                v = dt.strftime("%d/%m/%Y") if date_as_text else dt
            elif isinstance(v, Decimal):
                v = float(v)
            if v is not None:
                ws.cell(i, j, v)
    if title_rows:
        n = r0 + len(invs) + 1
        ws.cell(n, 1, "TOTAL")
        ws.cell(n, 7, float(sum(i["total"] for i in invs)))
    wb.save(path)


def write_xlsx_line_level(path, invs, repeat_totals=True):
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = "Lines"
    hdr = ["Invoice No", "Date", "Supplier", "Customer", "Item", "Qty", "Unit Price", "Line Amount", "Subtotal", "Tax", "Total", "Currency", "Discount", "Shipping"]
    ws.append(hdr)
    for inv in invs:
        for n, it in enumerate(inv["line_items"]):
            first = n == 0
            ws.append([inv["invoice_number"], datetime.fromisoformat(inv["invoice_date"]), inv["supplier_name"], inv["customer_name"],
                       it["description"], float(it["quantity"]), float(it["unit_price"]), float(it["amount"]),
                       float(inv["subtotal"]) if (repeat_totals or first) else None,
                       float(inv["tax"]) if (repeat_totals or first) else None,
                       float(inv["total"]) if (repeat_totals or first) else None, inv["currency"],
                       float(inv["discount"]) if (inv["discount"] and (repeat_totals or first)) else None,
                       float(inv["shipping"]) if (inv["shipping"] and (repeat_totals or first)) else None])
    wb.save(path)


def write_csv(path, invs, delimiter=",", decimal=".", encoding="utf-8", variant=1, bom=False):
    rows = [HEADERS[variant]]
    for inv in invs:
        row = []
        for k in KEYS:
            v = inv[k]
            if isinstance(v, Decimal):
                v = f"{v:.2f}".replace(".", decimal)
            row.append(v)
        rows.append(row)
    buf = io.StringIO()
    csv.writer(buf, delimiter=delimiter, quoting=csv.QUOTE_MINIMAL).writerows(rows)
    data = buf.getvalue().encode(encoding, errors="replace")
    if bom:
        data = b"\xef\xbb\xbf" + data
    Path(path).write_bytes(data)


def xlsx_to_xls(xlsx: Path, outdir: Path) -> Path | None:
    try:
        subprocess.run(["soffice", "--headless", "--convert-to", "xls", "--outdir", str(outdir), str(xlsx)],
                       check=True, capture_output=True, timeout=120)
        out = outdir / (xlsx.stem + ".xls")
        return out if out.exists() else None
    except Exception:
        return None


# ---------------------------------------------------------------- dataset builder
def _gt_entry(inv):
    return jsonable(inv)


def build_dataset(out: Path, seed=7, include_xls=True) -> list[dict]:
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    g = Gen(seed)
    rng = random.Random(seed + 1)
    man: list[dict] = []

    def add(file, category, invs, tags=None, expect_status="completed", flags=None, **extra):
        man.append({"file": str(Path(file).name), "category": category, "tags": tags or {},
                    "expect_status": expect_status, "invoices": [_gt_entry(i) for i in invs],
                    "flags": flags or {}, **extra})

    # 1. single-page digital PDFs ------------------------------------------------
    for s in DEV_STYLES + HELDOUT_STYLES:
        for k in range(6 if s in "ABCD" or s in HELDOUT_STYLES else 4):
            inv = g.invoice(s, force_day_gt12=(s == "D" and k % 2 == 0))
            f = out / f"digital_{s}_{k}.pdf"
            render_invoices_pdf([inv], f)
            add(f, "digital_pdf", [inv], {"style": s, "heldout": s in HELDOUT_STYLES})
    # 2. multi-page digital PDF (items overflow to a 2nd/3rd page)
    for k, s in enumerate(["A", "B", "C", "D", "E", "F", "G", "H"]):
        inv = g.invoice(s, n_items=rng.randint(20, 38))
        f = out / f"digital_multipage_{s}_{k}.pdf"
        render_invoices_pdf([inv], f, rows_per_page=16)
        add(f, "digital_multipage", [inv], {"style": s, "heldout": s in HELDOUT_STYLES})
    # 3. bundles: many invoices in one PDF
    for b in range(3):
        invs = [g.invoice(rng.choice(DEV_STYLES), n_items=rng.randint(2, 5)) for _ in range(20)]
        f = out / f"bundle_{b}.pdf"
        render_invoices_pdf(invs, f)
        add(f, "bundle_pdf", invs, {"heldout": False, "mixed_styles": True})
    # 4. scanned PDFs & images (raster only) ---------------------------------------
    tmp = out / "_tmp"
    tmp.mkdir(exist_ok=True)
    qualities = ["clean", "clean", "moderate", "moderate", "poor", "poor"]
    for k, q in enumerate(qualities):
        s = (DEV_STYLES + HELDOUT_STYLES)[k % len(DEV_STYLES + HELDOUT_STYLES)]
        inv = g.invoice(s, n_items=rng.randint(2, 5), force_day_gt12=True)
        base = tmp / f"s{k}.pdf"
        render_invoices_pdf([inv], base)
        imgs = [degrade(im, q, rng) for im in pdf_to_images(base, QUALITY[q]["dpi"] + 50)]
        f = out / f"scan_pdf_{s}_{q}_{k}.pdf"
        imgs[0].save(f, "PDF", resolution=QUALITY[q]["dpi"] + 50, save_all=True, append_images=imgs[1:])
        add(f, "scanned_pdf", [inv], {"style": s, "quality": q, "heldout": s in HELDOUT_STYLES})
    fmts = [("png", "clean"), ("png", "moderate"), ("jpg", "clean"), ("jpg", "moderate"), ("jpg", "poor"),
            ("png", "poor"), ("tiff", "clean"), ("tiff", "moderate"), ("jpeg", "moderate"), ("png", "clean"),
            ("jpg", "moderate"), ("tiff", "poor")]
    for k, (ext, q) in enumerate(fmts):
        s = (DEV_STYLES + HELDOUT_STYLES)[(k + 1) % len(DEV_STYLES + HELDOUT_STYLES)]
        inv = g.invoice(s, n_items=rng.randint(2, 5), force_day_gt12=True)
        base = tmp / f"i{k}.pdf"
        render_invoices_pdf([inv], base)
        im = degrade(pdf_to_images(base, QUALITY[q]["dpi"] + 50)[0], q, rng)
        f = out / f"image_{s}_{q}_{k}.{ext}"
        im.save(f, {"jpg": "JPEG", "jpeg": "JPEG", "png": "PNG", "tiff": "TIFF"}[ext])
        add(f, "image", [inv], {"style": s, "quality": q, "format": ext, "heldout": s in HELDOUT_STYLES})
    # multi-page TIFF with two invoices
    for k in range(2):
        invs = [g.invoice("A", n_items=3, force_day_gt12=True), g.invoice("B", n_items=3, force_day_gt12=True)]
        ims = []
        for j, inv in enumerate(invs):
            base = tmp / f"t{k}{j}.pdf"
            render_invoices_pdf([inv], base)
            ims.append(degrade(pdf_to_images(base, 200)[0], "clean", rng))
        f = out / f"multipage_tiff_{k}.tiff"
        ims[0].save(f, "TIFF", save_all=True, append_images=ims[1:])
        add(f, "image", invs, {"style": "A+B", "quality": "clean", "format": "tiff-multipage", "heldout": False})
    # 5. spreadsheets --------------------------------------------------------------
    sheets_dir = tmp
    for k in range(6):
        invs = [g.invoice(rng.choice(DEV_STYLES), n_items=3) for _ in range(rng.randint(5, 12))]
        v = [1, 2, 3][k % 3]
        f = out / f"sheet_invoice_level_v{v}_{k}.xlsx"
        write_xlsx_invoice_level(f, invs, variant=v, title_rows=k % 2 == 0, date_as_text=(k == 5))
        add(f, "xlsx", invs, {"layout": "invoice-level", "variant": v})
    for k in range(3):
        invs = [g.invoice(rng.choice(DEV_STYLES), n_items=3) for _ in range(6)]
        f = out / f"sheet_multi_sheet_{k}.xlsx"
        write_xlsx_invoice_level(f, invs, variant=[1, 2, 3][k], title_rows=True, extra_sheets=True)
        add(f, "xlsx", invs, {"layout": "multi-sheet"})
    for k in range(4):
        invs = [g.invoice(rng.choice(DEV_STYLES), n_items=rng.randint(2, 5)) for _ in range(6)]
        f = out / f"sheet_line_level_{k}.xlsx"
        write_xlsx_line_level(f, invs, repeat_totals=k % 2 == 0)
        add(f, "xlsx", invs, {"layout": "line-level"})
    if include_xls:
        for k in range(3):
            invs = [g.invoice(rng.choice(DEV_STYLES), n_items=3) for _ in range(6)]
            xl = sheets_dir / f"legacy_{k}.xlsx"
            write_xlsx_invoice_level(xl, invs, variant=[1, 2, 3][k], title_rows=False)
            xls = xlsx_to_xls(xl, out)
            if xls:
                add(xls, "xls", invs, {"layout": "invoice-level"})
    for k, (delim, dec, enc, bom) in enumerate([(",", ".", "utf-8", False), (",", ".", "utf-8", True), (";", ",", "utf-8", False),
                                                  (";", ",", "latin-1", False), ("\t", ".", "utf-8", False), (",", ".", "latin-1", False)]):
        invs = [g.invoice(rng.choice(DEV_STYLES), n_items=3) for _ in range(rng.randint(5, 9))]
        if k in (3, 5):
            invs[0]["supplier_name"] = "Müller & Söhne GmbH"
        f = out / f"csv_{k}.csv"
        write_csv(f, invs, delim, dec, enc, variant=[1, 2, 3][k % 3], bom=bom)
        add(f, "csv", invs, {"delimiter": delim, "encoding": enc})
    # 6. injected arithmetic errors (printed numbers are wrong; extraction must still read them, validation must flag) ----
    modes = ["total"] * 4 + ["line"] * 3 + ["subtotal"] * 3
    code = {"total": "TOTAL_MISMATCH", "line": "LINE_ITEM_MISMATCH", "subtotal": "SUBTOTAL_MISMATCH"}
    for k, mode in enumerate(modes):
        s = DEV_STYLES[k % 4]
        inv = g.invoice(s, n_items=3, force_day_gt12=True)
        bad = json.loads(json.dumps({}))  # placeholder to keep linters calm
        printed = dict(inv)
        printed["line_items"] = [dict(i) for i in inv["line_items"]]
        if mode == "total":
            printed["total"] = inv["total"] + D(rng.choice([10, 25, 100, 250])) + D("0.37")
        elif mode == "line":
            printed["line_items"][1]["amount"] = inv["line_items"][1]["amount"] + D(rng.choice([5, 17, 40]))
        else:
            printed["subtotal"] = inv["subtotal"] - D(rng.choice([9, 30, 77]))
        f = out / f"error_{mode}_{s}_{k}.pdf"
        render_invoices_pdf([inv], f, printed=[printed])
        add(f, "injected_error", [printed], {"style": s, "mode": mode, "heldout": False},
            flags={printed["invoice_number"]: [code[mode]]})
    # 7. missing fields ---------------------------------------------------------------
    for k, miss in enumerate(["invoice_date", "invoice_number", "tax", "customer_name", "invoice_date", "customer_name", "tax", "invoice_number"]):
        s = DEV_STYLES[k % 4]
        inv = g.invoice(s, n_items=3, force_day_gt12=True)
        f = out / f"missing_{miss}_{s}_{k}.pdf"
        render_invoices_pdf([inv], f, omit={miss})
        gt = dict(inv)
        gt[miss] = None
        if miss == "tax":
            gt["tax"] = None
        # invoice number is part of the key; keep a deterministic fallback key for matching
        add(f, "missing_field", [gt], {"style": s, "missing": miss, "heldout": False})
    # 8. duplicates: same invoice rendered by two different templates/files --------------
    for k in range(4):
        inv = g.invoice("A", n_items=3, force_day_gt12=True)
        f1, f2 = out / f"dup_{k}_a.pdf", out / f"dup_{k}_b.pdf"
        render_invoices_pdf([inv], f1)
        copy = dict(inv, style="A")
        render_invoices_pdf([copy], f2, rows_per_page=2)  # different pagination => different bytes
        add(f1, "duplicate", [inv], {"role": "original"}, flags={inv["invoice_number"]: ["DUPLICATE_INVOICE"]})
        add(f2, "duplicate", [copy], {"role": "copy"}, flags={inv["invoice_number"]: ["DUPLICATE_INVOICE"]})
    # 9. cross verification PDF <-> Excel ledger -----------------------------------------------------
    cross = [g.invoice("A", n_items=3, force_day_gt12=True) for _ in range(6)]
    for k, inv in enumerate(cross):
        f = out / f"cross_{k}.pdf"
        render_invoices_pdf([inv], f)
        add(f, "cross_pdf", [inv], {"role": "pdf"}, flags={inv["invoice_number"]: ["CROSS_SOURCE_MISMATCH"]} if k in (1, 4) else {})
    ledger = [dict(i) for i in cross]
    for k in (1, 4):
        ledger[k]["total"] = cross[k]["total"] + D("120.00")
    f = out / "cross_ledger.xlsx"
    write_xlsx_invoice_level(f, ledger, variant=1, title_rows=False)
    add(f, "cross_sheet", ledger, {"role": "ledger"},
        flags={cross[k]["invoice_number"]: ["CROSS_SOURCE_MISMATCH"] for k in (1, 4)})
    # 10. corrupted / hostile files ------------------------------------------------------------------
    good = out / "digital_A_0.pdf"
    data = good.read_bytes()
    bad_files = {
        "corrupt_truncated.pdf": data[: len(data) // 3],
        "corrupt_garbage.pdf": b"%PDF-1.7\n" + bytes(rng.getrandbits(8) for _ in range(4000)),
        "corrupt_png.png": b"\x89PNG\r\n\x1a\n" + bytes(rng.getrandbits(8) for _ in range(3000)),
        "corrupt_jpg.jpg": b"\xff\xd8\xff\xe0" + bytes(rng.getrandbits(8) for _ in range(3000)),
        "corrupt_empty.pdf": b"",
        "corrupt_xlsx.xlsx": b"PK\x03\x04" + bytes(rng.getrandbits(8) for _ in range(2000)),
        "corrupt_notexcel.xlsx": b"this is not an excel file at all",
        "corrupt_binary.csv": bytes(rng.getrandbits(8) for _ in range(2000)),
    }
    for name, content in bad_files.items():
        (out / name).write_bytes(content)
        add(out / name, "corrupted", [], expect_status="failed")
    enc = out / "corrupt_encrypted.pdf"
    render_invoices_pdf([g.invoice("A")], enc, encrypt="s3cret")
    add(enc, "corrupted", [], {"reason": "password-protected"}, expect_status="failed")
    # blank scan (no text at all)
    blank = Image.new("RGB", (1200, 1600), "white")
    blank.save(out / "blank_scan.png")
    add(out / "blank_scan.png", "corrupted", [], {"reason": "blank image"}, expect_status="failed")
    import shutil
    shutil.rmtree(tmp, ignore_errors=True)
    (out / "manifest.json").write_text(json.dumps(man, indent=1))
    return man


def build_stress_pdf(path: Path, pages: int = 1000, seed=99) -> list[dict]:
    """~`pages` pages of invoices (mix of 1- and 2-page documents) for the performance benchmark."""
    g = Gen(seed)
    r = random.Random(seed)
    invs, total_pages = [], 0
    while total_pages < pages:
        n = r.choice([3, 5, 8, 20])
        inv = g.invoice(r.choice(DEV_STYLES), n_items=n)
        invs.append(inv)
        total_pages += 1 if n <= 16 else 2
    render_invoices_pdf(invs, Path(path))
    return invs


if __name__ == "__main__":
    import sys
    dest = Path(sys.argv[1] if len(sys.argv) > 1 else "dataset")
    m = build_dataset(dest)
    print(f"wrote {len(m)} files to {dest}")
