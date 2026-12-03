# Evaluation report

All numbers below were **measured** by `backend/eval/evaluate.py` against the real system (HTTP API + background workers) and rendered into this file by `backend/eval/make_report.py`. Raw results: `backend/eval/results/*.json`. Reproduce with `make eval` (≈1 min per run) and `make stress`.

## 1. How the evaluation was done — and its limits

* **Dataset.** Real invoices contain third-party personal/financial data and cannot be committed to a repository, so the labeled dataset is **synthetic** (`backend/eval/synth.py`): every file is rendered from a known ground-truth record, so every expected value is exact. Generated: digital PDFs, multi-page PDFs, 20-invoice bundle PDFs, scanned PDFs, JPG/PNG/TIFF (incl. multi-page TIFF) at three quality levels (clean / moderate / poor: rotation, blur, noise, JPEG artefacts, low DPI), XLSX (title rows, multiple sheets, line-level layout, text dates), legacy XLS, CSV (`,` `;` tab; UTF-8, UTF-8-BOM, Latin-1; decimal comma), injected arithmetic errors, missing fields, duplicates, PDF↔Excel pairs, and corrupted/encrypted/blank files.
* **Synthetic ≠ real.** Real-world accuracy will be lower on layouts, fonts, languages and scan conditions the generator does not produce. Treat these numbers as a regression baseline and an upper-bound-ish indicator, not a production guarantee.
* **Dev vs. held-out templates.** Eight invoice layouts (A–H). The rules were developed against A–D. E and F were used as the first held-out set; the first run on them exposed real bugs (§6), which were then fixed, so E/F are *no longer* held out. **G and H were written after those fixes and were never used for tuning** — they are the genuine held-out set (`heldout` row).
* **Extraction mode measured: rules only.** The optional LLM path is implemented and unit-tested with a mocked model, but it was **not** run against a live LLM API in this evaluation (no API key / network in the build environment), so no LLM accuracy is claimed.
* Two independent random datasets were evaluated (seed 7 and seed 1234; different invoice content, same generator).

## 2. Document-level results

| dataset | files | valid files | success rate | failure rate | success with ≥1 invoice | corrupted/invalid files | invalid correctly rejected |
| --- | --- | --- | --- | --- | --- | --- | --- |
| seed 7 | 140 | 130 | 100.0% | 0.0% | 100.0% | 10 | 100.0% |
| seed 1234 | 140 | 130 | 100.0% | 0.0% | 100.0% | 10 | 100.0% |

Failure messages produced for the invalid files (all clean, typed, user-readable; none crashed a worker):

* `Cannot decode image: Truncated File Read`
* `Cannot decode image: cannot identify image file '/tmp/docintel-eval-u58bn5t3/uploads/b5478`
* `Corrupted .xlsx (not a valid zip archive): File is not a zip file`
* `Corrupted or unreadable PDF: Failed to load document (PDFium: Data format error).`
* `File contains binary data and is not a text CSV`
* `File is empty`
* `No text could be extracted from this image`
* `PDF is password-protected; remove the password and re-upload`

## 3. Extraction accuracy

Field accuracy = exact match against ground truth (amounts ±0.005, dates exact, text compared case/punctuation-insensitively). A missing value counts as wrong when the document contained it; a value emitted where the truth is empty also counts as wrong.

| group | field acc. (s7) | full-record exact (s7) | invoices (s7) | field acc. (s1234) | full-record exact (s1234) | invoices (s1234) |
| --- | --- | --- | --- | --- | --- | --- |
| all documents | 98.90% | 95.3% | 317 | 98.89% | 94.8% | 327 |
| dev templates (A–F) | 98.96% | 95.3% | 301 | 99.04% | 95.2% | 311 |
| **held-out templates (G, H)** | 97.66% | 93.8% | 16 | 96.09% | 87.5% | 16 |
| digital PDF | 100.00% | 100.0% | 44 | 100.00% | 100.0% | 44 |
| multi-page digital PDF | 98.44% | 87.5% | 8 | 100.00% | 100.0% | 8 |
| bundle PDFs (20 invoices each) | 98.96% | 91.7% | 60 | 98.54% | 88.3% | 60 |
| scanned PDF (OCR) | 79.17% | 33.3% | 6 | 85.42% | 50.0% | 6 |
| images JPG/PNG/TIFF (OCR) | 90.62% | 68.8% | 16 | 88.28% | 56.2% | 16 |
| XLSX | 100.00% | 100.0% | 88 | 100.00% | 100.0% | 92 |
| XLS | 100.00% | 100.0% | 18 | 100.00% | 100.0% | 18 |
| CSV | 100.00% | 100.0% | 39 | 100.00% | 100.0% | 45 |

*Full-record exact* = all 8 core fields of an invoice correct at once (a much stricter measure). **Sample-size caveat:** the genuinely held-out set (G, H) is only 16 invoices per dataset, so its figures carry wide uncertainty (one wrong field moves it by ~0.8 points).

### Per-field accuracy (seed 7)

| group | invoice_number | invoice_date | supplier_name | customer_name | subtotal | tax | total | currency |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| all | 98.7 | 97.8 | 98.4 | 98.7 | 98.7 | 99.7 | 99.0 | 100.0 |
| digital PDF | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 |
| scan/image: clean | 90.0 | 100.0 | 100.0 | 100.0 | 90.0 | 100.0 | 100.0 | 100.0 |
| scan/image: moderate | 71.4 | 100.0 | 85.7 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 |
| scan/image: poor | 80.0 | 80.0 | 20.0 | 20.0 | 40.0 | 80.0 | 40.0 | 100.0 |

### Line items

| group | line items matched (description + amount, in order) |
| --- | --- |
| all sources (s7) | 96.9% of 846 |
| digital PDF (s7) | 100.0% of 177 |
| poor scans (s7) | 5.3% of 19 |
| all sources (s1234) | 97.4% of 921 |
| digital PDF (s1234) | 100.0% of 188 |
| poor scans (s1234) | 5.0% of 20 |

Line items are scored only for sources that actually carry them (PDF/images and line-level spreadsheets).

* Invoice **detection recall**: 100.0% (seed 7) / 100.0% (seed 1234); spurious extra invoices predicted: 0 / 0.
* **Invented values** (a value emitted where the document has none): 0 of 8 missing-field cases (seed 7), 0 of 8 (seed 1234).

## 4. Validation and review routing

Injected problems that the system had to flag (detected / injected):

| problem | seed 7 | seed 1234 |
| --- | --- | --- |
| CROSS_SOURCE_MISMATCH | 4/4 | 4/4 |
| DUPLICATE_INVOICE | 8/8 | 8/8 |
| LINE_ITEM_MISMATCH | 3/3 | 3/3 |
| SUBTOTAL_MISMATCH | 3/3 | 3/3 |
| TOTAL_MISMATCH | 4/4 | 4/4 |
| MISSING_FIELD raised for a really-missing field | 8/8 | 8/8 |

* **False alarms** (seed 7): 1 of 280 correctly-extracted invoices got an arithmetic/duplicate flag. A further 2 flags fired on records whose values were mis-read by OCR — those are correct detections.
* **False alarms** (seed 1234): 1 of 288 correctly-extracted invoices got an arithmetic/duplicate flag. A further 2 flags fired on records whose values were mis-read by OCR — those are correct detections.
* **Safety net** (seed 7): of 15 records with ≥1 wrong core field, **86.7%** were routed to manual review. Wrong-but-unflagged field values: 2 of 20 wrong values.
* **Safety net** (seed 1234): of 17 records with ≥1 wrong core field, **88.2%** were routed to manual review. Wrong-but-unflagged field values: 2 of 17 wrong values.

Unflagged wrong values (the honest failure mode — single-character OCR confusions inside identifiers/names, which no arithmetic rule can see):

* `scan_pdf_C_moderate_2.pdf` supplier_name: expected `Müller & Söhne GmbH`, got `Miiller & Séhne GmbH`
* `image_D_moderate_10.jpg` invoice_number: expected `SI-002490`, got `SlI-002490`
* `image_E_moderate_3.jpg` invoice_number: expected `GST/02398`, got `GS1/02398`
* `image_H_clean_6.tiff` invoice_number: expected `H0002462`, got `HO002462`

### Review-queue load on correctly-formed inputs (seed 7)

| source | records sent to review | records |
| --- | --- | --- |
| digital_pdf | 4.55% | 44 |
| digital_multipage | 12.5% | 8 |
| bundle_pdf | 16.67% | 60 |
| scanned_pdf | 50.0% | 6 |
| image | 31.25% | 16 |
| xlsx | 3.41% | 88 |
| xls | 0.0% | 18 |
| csv | 0.0% | 39 |

Reasons on clean digital inputs: digital_pdf: LOW_CONFIDENCE×1, AMBIGUOUS_DATE×1; digital_multipage: AMBIGUOUS_DATE×1, LOW_CONFIDENCE×1; bundle_pdf: AMBIGUOUS_DATE×8, LOW_CONFIDENCE×7; xlsx: AMBIGUOUS_DATE×3, LOW_CONFIDENCE×3. These are genuine uncertainties (a `03/04/2026` date that can be read two ways; a supplier taken from a letterhead without a company suffix), not bugs.

## 5. Speed, throughput and robustness

| type | files | completed | mean ms | p50 ms | p95 ms | max ms |
| --- | --- | --- | --- | --- | --- | --- |
| pdf | 93 | 93 | 197 | 15 | 2130 | 3435 |
| image | 14 | 14 | 3235 | 3276 | 4384 | 4507 |
| xlsx | 14 | 14 | 184 | 156 | 320 | 347 |
| xls | 3 | 3 | 220 | 145 | 375 | 375 |
| csv | 6 | 6 | 116 | 117 | 135 | 135 |

Whole dataset (seed 7): 207 pages in 34.2 s wall-clock (4.09 files/s) on 2 CPU cores; mean 520 ms and p95 3797 ms per document.

### Large-PDF benchmark (task states PDFs of ≈1000 pages)

| test | result |
| --- | --- |
| Digital PDF | **1000 pages**, 810 invoices, 1.43 MB → completed in **44.35 s** (22.5 pages/s) |
|   accuracy | 810 invoices detected, 810 totals exactly correct (100.0%) |
|   memory | peak resident memory 221 MB (pages are streamed, not held) |
| Scanned PDF (OCR) | 40 pages → 54.3 s (1.36 s/page) on 2 cores |
|   accuracy | 35/35 invoices detected, 71.43% totals correct (moderate-quality scans) |
|   1000 scanned pages | ≈ **22.6 min** — *extrapolated* from the 40-page run, not measured in full |

OCR is the bottleneck (CPU-bound Tesseract). It scales roughly linearly with cores / worker processes; see `docs/DESIGN_DECISIONS.md` for the scale-out path.

### Search

240 queries per mode (seed 7): exact invoice numbers, supplier names with a typo, line-item phrases.

| mode | hit@1 | hit@5 | invoice no. @5 | supplier typo @5 | line-item phrase @5 | latency p50 / p95 ms |
| --- | --- | --- | --- | --- | --- | --- |
| keyword | 69.58% | 69.58% | 100.0% | 8.75% | 100.0% | 3.9 / 4.4 |
| semantic | 92.08% | 95.83% | 87.5% | 100.0% | 100.0% | 8.2 / 12.0 |
| hybrid | 99.58% | 100.0% | 100.0% | 100.0% | 100.0% | 9.6 / 11.3 |

Keyword search cannot survive a typo (that is expected); the character-n-gram semantic layer can; hybrid (rank fusion) gets the best of both. Note the "semantic" layer is an offline hashed n-gram embedder, **not a neural model** — it handles typos, stems and a small invoice-domain synonym list, not true meaning. A neural embedding endpoint can be plugged in via configuration (not evaluated here).

## 6. What the evaluation found (and what was fixed)

The **first** run on the then-held-out templates E/F scored only **86.25%** field accuracy (50.0% full-record) against 98.44% on the dev templates — a real generalisation gap. Root cause: on side-by-side `BILL TO | FROM` layouts the PDF text layer collapses the column gap, so the two party names merged. Fix: re-extract only such pages with coordinate-aware text. Results on templates never used for tuning (G, H) afterwards: 97.66% (seed 7) and 96.09% (seed 1234).

Other defects found by the tests/evaluation and fixed: a native crash from concurrent PDFium use (now serialised by a lock; regression test added); a line item named “Delivery and installation” read as the shipping charge; totals rows (“Taxable Value”) read as line items; the first copy of a duplicate pair never being flagged; combined tax rates (CGST 2.5% + SGST 2.5%) summed wrongly, producing false warnings; invoices merged when OCR missed an invoice number (page-1 marker added); semantic search weakened by embedding the whole page text.

## 7. Known weaknesses

* **Poor scans are poor**: 57.5% field accuracy at the “poor” level (low DPI, noise, blur, rotation); moderate scans reach ≈95%. Mis-reads there are mostly caught by arithmetic validation, not corrected.
* **Single-character OCR confusions in IDs/names** (`SI-`→`SlI-`, `GST`→`GS1`, `Müller`→`Miiller`) are neither detected nor corrected. Mitigation: LLM/vision pass or human review (untested live).
* **Ambiguous dates** such as `03/04/2026` are read with a configurable default order and flagged; they are resolved automatically only when another date in the same document disambiguates.
* Rules were written for English-language invoices; other languages need label dictionaries (Tesseract language packs are configurable).
* Synthetic data only; no evaluation on real-world documents, handwriting, stamps, or photographs of paper.
* The 1000-page *scanned* figure is extrapolated; the LLM and neural-embedding paths were not evaluated live.
