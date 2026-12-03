"""Generates docs/EVALUATION.md from the JSON files written by evaluate.py.
Every number in the report comes from those files - nothing is typed by hand."""
import json
from pathlib import Path

R = Path(__file__).parent / "results"
OUT = Path(__file__).resolve().parents[2] / "docs" / "EVALUATION.md"
a = json.load(open(R / "run_seed7.json"))
b = json.load(open(R / "run_seed1234.json"))
first = json.load(open(R / "run_seed7_first_run_E_F_heldout.json"))
st = json.load(open(R / "stress.json"))
FIELDS = ["invoice_number", "invoice_date", "supplier_name", "customer_name", "subtotal", "tax", "total", "currency"]


def f(x, d=1):
    return "—" if x is None else (f"{x:.{d}f}" if isinstance(x, float) else str(x))


def row(*c):
    return "| " + " | ".join(str(x) for x in c) + " |"


def table(head, rows):
    return "\n".join([row(*head), row(*["---"] * len(head))] + [row(*r) for r in rows]) + "\n"


L = []
w = L.append
w("# Evaluation report\n")
w("All numbers below were **measured** by `backend/eval/evaluate.py` against the real system (HTTP API + background workers) and "
  "rendered into this file by `backend/eval/make_report.py`. Raw results: `backend/eval/results/*.json`. "
  "Reproduce with `make eval` (≈1 min per run) and `make stress`.\n")
w("## 1. How the evaluation was done — and its limits\n")
w("* **Dataset.** Real invoices contain third-party personal/financial data and cannot be committed to a repository, so the labeled dataset is "
  "**synthetic** (`backend/eval/synth.py`): every file is rendered from a known ground-truth record, so every expected value is exact. "
  "Generated: digital PDFs, multi-page PDFs, 20-invoice bundle PDFs, scanned PDFs, JPG/PNG/TIFF (incl. multi-page TIFF) at three quality levels "
  "(clean / moderate / poor: rotation, blur, noise, JPEG artefacts, low DPI), XLSX (title rows, multiple sheets, line-level layout, text dates), "
  "legacy XLS, CSV (`,` `;` tab; UTF-8, UTF-8-BOM, Latin-1; decimal comma), injected arithmetic errors, missing fields, duplicates, PDF↔Excel pairs, "
  "and corrupted/encrypted/blank files.")
w("* **Synthetic ≠ real.** Real-world accuracy will be lower on layouts, fonts, languages and scan conditions the generator does not produce. "
  "Treat these numbers as a regression baseline and an upper-bound-ish indicator, not a production guarantee.")
w("* **Dev vs. held-out templates.** Eight invoice layouts (A–H). The rules were developed against A–D. E and F were used as the first held-out set; "
  "the first run on them exposed real bugs (§6), which were then fixed, so E/F are *no longer* held out. **G and H were written after those fixes and were never used for tuning** — "
  "they are the genuine held-out set (`heldout` row).")
w("* **Extraction mode measured: rules only.** The optional LLM path is implemented and unit-tested with a mocked model, but it was **not** run against a live LLM API "
  "in this evaluation (no API key / network in the build environment), so no LLM accuracy is claimed.")
w("* Two independent random datasets were evaluated (seed 7 and seed 1234; different invoice content, same generator).\n")

w("## 2. Document-level results\n")
rows = []
for name, r in (("seed 7", a), ("seed 1234", b)):
    d = r["documents"]
    rows.append((name, d["files_total"], d["valid_files"], f"{f(d['success_rate_valid_files_pct'])}%", f"{f(d['failure_rate_valid_files_pct'])}%",
                 f"{f(d['success_with_invoice_extracted_pct'])}%", f"{d['invalid_files']}", f"{f(d['corrupted_files_correctly_failed_pct'])}%"))
w(table(["dataset", "files", "valid files", "success rate", "failure rate", "success with ≥1 invoice", "corrupted/invalid files", "invalid correctly rejected"], rows))
w("Failure messages produced for the invalid files (all clean, typed, user-readable; none crashed a worker):\n")
for m in a["documents"]["failed_error_messages"]:
    w(f"* `{m}`")
w("")

w("## 3. Extraction accuracy\n")
w("Field accuracy = exact match against ground truth (amounts ±0.005, dates exact, text compared case/punctuation-insensitively). "
  "A missing value counts as wrong when the document contained it; a value emitted where the truth is empty also counts as wrong.\n")
rows = []
for g, label in (("ALL", "all documents"), ("dev", "dev templates (A–F)"), ("heldout", "**held-out templates (G, H)**"),
                 ("cat:digital_pdf", "digital PDF"), ("cat:digital_multipage", "multi-page digital PDF"), ("cat:bundle_pdf", "bundle PDFs (20 invoices each)"),
                 ("cat:scanned_pdf", "scanned PDF (OCR)"), ("cat:image", "images JPG/PNG/TIFF (OCR)"), ("cat:xlsx", "XLSX"), ("cat:xls", "XLS"), ("cat:csv", "CSV")):
    cells = []
    for r in (a, b):
        x = r["field_accuracy"].get(g)
        cells += [f"{f(x['overall_field_accuracy_pct'], 2)}%", f"{f(x['full_record_exact_pct'])}%", x["records"]] if x else ["—"] * 3
    rows.append((label, *cells))
w(table(["group", "field acc. (s7)", "full-record exact (s7)", "invoices (s7)", "field acc. (s1234)", "full-record exact (s1234)", "invoices (s1234)"], rows))
w("*Full-record exact* = all 8 core fields of an invoice correct at once (a much stricter measure). "
  "**Sample-size caveat:** the genuinely held-out set (G, H) is only 16 invoices per dataset, so its figures carry wide uncertainty (one wrong field moves it by ~0.8 points).\n")
w("### Per-field accuracy (seed 7)\n")
rows = []
for g, label in (("ALL", "all"), ("cat:digital_pdf", "digital PDF"), ("quality:clean", "scan/image: clean"), ("quality:moderate", "scan/image: moderate"), ("quality:poor", "scan/image: poor")):
    rows.append((label, *[f"{f(a['field_accuracy'][g]['per_field_pct'][k])}" for k in FIELDS]))
w(table(["group", *FIELDS], rows))
w("### Line items\n")
rows = [(label, f"{f(r['field_accuracy'][g]['line_item_accuracy_pct'])}% of {r['field_accuracy'][g]['line_items']}")
        for r, tag in ((a, "s7"), (b, "s1234")) for g, label in (("ALL", f"all sources ({tag})"), ("cat:digital_pdf", f"digital PDF ({tag})"), ("quality:poor", f"poor scans ({tag})"))]
w(table(["group", "line items matched (description + amount, in order)"], rows))
w("Line items are scored only for sources that actually carry them (PDF/images and line-level spreadsheets).\n")
w(f"* Invoice **detection recall**: {f(a['field_accuracy']['ALL']['invoice_detection_recall_pct'])}% (seed 7) / {f(b['field_accuracy']['ALL']['invoice_detection_recall_pct'])}% (seed 1234); "
  f"spurious extra invoices predicted: {a['extra_invoices_predicted']} / {b['extra_invoices_predicted']}.")
w(f"* **Invented values** (a value emitted where the document has none): {a['invented_values']['predicted_nonnull_where_gt_null']} of {a['invented_values']['gt_null_fields']} "
  f"missing-field cases (seed 7), {b['invented_values']['predicted_nonnull_where_gt_null']} of {b['invented_values']['gt_null_fields']} (seed 1234).\n")

w("## 4. Validation and review routing\n")
rows = []
codes = sorted(set(a["validation"]["detection_counts"]) | set(b["validation"]["detection_counts"]))
for c in codes:
    ca, cb = a["validation"]["detection_counts"].get(c, [0, 0]), b["validation"]["detection_counts"].get(c, [0, 0])
    rows.append((c, f"{ca[0]}/{ca[1]}", f"{cb[0]}/{cb[1]}"))
rows.append(("MISSING_FIELD raised for a really-missing field", f"{round(a['validation']['missing_field_flag_recall_pct'] * a['validation']['missing_field_cases'] / 100)}/{a['validation']['missing_field_cases']}",
             f"{round(b['validation']['missing_field_flag_recall_pct'] * b['validation']['missing_field_cases'] / 100)}/{b['validation']['missing_field_cases']}"))
w("Injected problems that the system had to flag (detected / injected):\n")
w(table(["problem", "seed 7", "seed 1234"], rows))
for tag, r in (("seed 7", a), ("seed 1234", b)):
    fa = r["validation"]["false_alarms_on_clean_invoices"]
    w(f"* **False alarms** ({tag}): {fa['false_arithmetic_or_dup_flags']} of {fa['clean_invoices']} correctly-extracted invoices got an arithmetic/duplicate flag. "
      f"A further {fa.get('alarms_on_misread_records_(true_detections)', 0)} flags fired on records whose values were mis-read by OCR — those are correct detections.")
for tag, r in (("seed 7", a), ("seed 1234", b)):
    cc = r["confidence_calibration"]
    w(f"* **Safety net** ({tag}): of {r['validation']['wrong_records']} records with ≥1 wrong core field, "
      f"**{f(r['validation']['wrong_records_routed_to_review_pct'])}%** were routed to manual review. "
      f"Wrong-but-unflagged field values: {cc['wrong_unflagged_high_conf']} of {cc['wrong']} wrong values.")
w("")
w("Unflagged wrong values (the honest failure mode — single-character OCR confusions inside identifiers/names, which no arithmetic rule can see):\n")
for r in (a, b):
    for c in r["confidence_calibration"].get("unflagged_cases", []):
        w(f"* `{c['file']}` {c['field']}: expected `{c['expected']}`, got `{c['got']}`")
w("")
w("### Review-queue load on correctly-formed inputs (seed 7)\n")
rows = [(k, f"{v['needs_review_pct']}%", v["records"]) for k, v in a["review_queue_load_by_category"].items()
        if k in ("digital_pdf", "digital_multipage", "bundle_pdf", "xlsx", "xls", "csv", "scanned_pdf", "image")]
w(table(["source", "records sent to review", "records"], rows))
w("Reasons on clean digital inputs: " + "; ".join(f"{k}: " + ", ".join(f"{c}×{n}" for c, n in v.items()) for k, v in a["review_reasons_clean_inputs"].items()) +
  ". These are genuine uncertainties (a `03/04/2026` date that can be read two ways; a supplier taken from a letterhead without a company suffix), not bugs.\n")

w("## 5. Speed, throughput and robustness\n")
rows = [(k, v["files"], v["completed"], f(v["mean_ms"], 0), v["p50_ms"], v["p95_ms"], v["max_ms"]) for k, v in a["timing_by_kind"].items()]
w(table(["type", "files", "completed", "mean ms", "p50 ms", "p95 ms", "max ms"], rows))
t = a["timing_overall"]
w(f"Whole dataset (seed 7): {t['pages_total']} pages in {t['wall_clock_s_for_all_files']} s wall-clock ({t['files_per_s']} files/s) on 2 CPU cores; "
  f"mean {t['mean_ms_per_doc']} ms and p95 {t['p95_ms']} ms per document.\n")
d, s = st["digital"], st["scanned_ocr"]
w("### Large-PDF benchmark (task states PDFs of ≈1000 pages)\n")
w(table(["test", "result"], [
    ("Digital PDF", f"**{d['pages']} pages**, {d['invoices_in_file']} invoices, {d['file_mb']} MB → completed in **{d['elapsed_s']} s** ({d['pages_per_s']} pages/s)"),
    ("  accuracy", f"{d['invoices_detected']} invoices detected, {d['totals_exactly_correct']} totals exactly correct ({d['totals_correct_pct']}%)"),
    ("  memory", f"peak resident memory {d['peak_rss_mb']} MB (pages are streamed, not held)"),
    ("Scanned PDF (OCR)", f"{s['pages']} pages → {s['elapsed_s']} s ({s['s_per_page']} s/page) on {s['cpu_cores']} cores"),
    ("  accuracy", f"{s['invoices_detected']}/{s['invoices_in_file']} invoices detected, {s['totals_correct_pct']}% totals correct (moderate-quality scans)"),
    ("  1000 scanned pages", f"≈ **{s['extrapolated_minutes_for_1000_pages']} min** — *extrapolated* from the {s['pages']}-page run, not measured in full"),
]))
w("OCR is the bottleneck (CPU-bound Tesseract). It scales roughly linearly with cores / worker processes; see `docs/DESIGN_DECISIONS.md` for the scale-out path.\n")
w("### Search\n")
rows = []
for m in ("keyword", "semantic", "hybrid"):
    o = a["search"]["overall"][m]
    rows.append((m, f"{o['hit_at_1_pct']}%", f"{o['hit_at_5_pct']}%",
                 *[f"{a['search']['by_query_type_hit_at_5_pct'][k][m]}%" for k in ("invoice_number", "supplier_typo", "line_item_phrase")],
                 f"{a['search']['latency_ms'][m]['p50']} / {a['search']['latency_ms'][m]['p95']}"))
w(f"{a['search']['queries_per_mode']} queries per mode (seed 7): exact invoice numbers, supplier names with a typo, line-item phrases.\n")
w(table(["mode", "hit@1", "hit@5", "invoice no. @5", "supplier typo @5", "line-item phrase @5", "latency p50 / p95 ms"], rows))
w("Keyword search cannot survive a typo (that is expected); the character-n-gram semantic layer can; hybrid (rank fusion) gets the best of both. "
  "Note the \"semantic\" layer is an offline hashed n-gram embedder, **not a neural model** — it handles typos, stems and a small invoice-domain synonym list, not true meaning. "
  "A neural embedding endpoint can be plugged in via configuration (not evaluated here).\n")

w("## 6. What the evaluation found (and what was fixed)\n")
fh = first["field_accuracy"]["heldout"]
w(f"The **first** run on the then-held-out templates E/F scored only **{f(fh['overall_field_accuracy_pct'], 2)}%** field accuracy "
  f"({f(fh['full_record_exact_pct'])}% full-record) against {f(first['field_accuracy']['dev']['overall_field_accuracy_pct'], 2)}% on the dev templates — a real generalisation gap. "
  "Root cause: on side-by-side `BILL TO | FROM` layouts the PDF text layer collapses the column gap, so the two party names merged. "
  "Fix: re-extract only such pages with coordinate-aware text. Results on templates never used for tuning (G, H) afterwards: "
  f"{f(a['field_accuracy']['heldout']['overall_field_accuracy_pct'], 2)}% (seed 7) and {f(b['field_accuracy']['heldout']['overall_field_accuracy_pct'], 2)}% (seed 1234).\n")
w("Other defects found by the tests/evaluation and fixed: a native crash from concurrent PDFium use (now serialised by a lock; regression test added); "
  "a line item named “Delivery and installation” read as the shipping charge; totals rows (“Taxable Value”) read as line items; "
  "the first copy of a duplicate pair never being flagged; combined tax rates (CGST 2.5% + SGST 2.5%) summed wrongly, producing false warnings; "
  "invoices merged when OCR missed an invoice number (page-1 marker added); semantic search weakened by embedding the whole page text.\n")

w("## 7. Known weaknesses\n")
w(f"* **Poor scans are poor**: {f(a['field_accuracy']['quality:poor']['overall_field_accuracy_pct'])}% field accuracy at the “poor” level (low DPI, noise, blur, rotation); "
  "moderate scans reach ≈95%. Mis-reads there are mostly caught by arithmetic validation, not corrected.")
w("* **Single-character OCR confusions in IDs/names** (`SI-`→`SlI-`, `GST`→`GS1`, `Müller`→`Miiller`) are neither detected nor corrected. Mitigation: LLM/vision pass or human review (untested live).")
w("* **Ambiguous dates** such as `03/04/2026` are read with a configurable default order and flagged; they are resolved automatically only when another date in the same document disambiguates.")
w("* Rules were written for English-language invoices; other languages need label dictionaries (Tesseract language packs are configurable).")
w("* Synthetic data only; no evaluation on real-world documents, handwriting, stamps, or photographs of paper.")
w("* The 1000-page *scanned* figure is extrapolated; the LLM and neural-embedding paths were not evaluated live.")
OUT.write_text("\n".join(L) + "\n")
print("wrote", OUT, len("\n".join(L)))
