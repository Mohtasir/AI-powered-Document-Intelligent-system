# Recorded walkthrough
`walkthrough.mp4` (74 s, 1360×860) is a real recording of the running app (Playwright driving Chromium against the live backend, rules+OCR mode).
Flow: upload 14 mixed files (PDF, scan, image, XLSX/XLS/CSV, duplicate pair, PDF+ledger, corrupt file) -> live progress -> Documents list + detail ->
Invoices filtered by TOTAL_MISMATCH -> open invoice, correct the total, save (validation re-runs, status "corrected") -> approve -> Search ("consulting", hybrid) -> Dashboard (issues, PDF<->Excel reconciliation).
`record_walkthrough.js` reproduces it (start the server on :8765 first; dataset from `python backend/eval/synth.py`). Screenshots are numbered in order.
