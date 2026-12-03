"""Evaluation harness: runs the labeled dataset through the *real* system (HTTP API + background
workers) and reports measured metrics. Nothing here is hard-coded: every number in
docs/EVALUATION.md is produced by this script.

usage:  python eval/evaluate.py --seed 7 --out eval/results/run_seed7.json
        python eval/evaluate.py --stress 1000 --out eval/results/stress.json
"""
from __future__ import annotations

import argparse
import json
import os
import re
import socket
import statistics
import sys
import tempfile
import threading
import time
from collections import defaultdict
from pathlib import Path

import requests
import uvicorn

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
import synth  # noqa: E402
from app.api.app import create_app  # noqa: E402
from app.config import Settings  # noqa: E402
from app.extraction.parsing import normalize_key  # noqa: E402

FIELDS = ["invoice_number", "invoice_date", "supplier_name", "customer_name", "subtotal", "tax", "total", "currency"]
AMOUNTS = {"subtotal", "tax", "total"}
CONF_THRESHOLD = 0.75


class Live:
    def __init__(self, **kw):
        self.tmp = Path(tempfile.mkdtemp(prefix="docintel-eval-"))
        base = dict(data_dir=self.tmp, extraction_mode="rules", rate_limit_per_min=0, worker_threads=2, ocr_threads=2)
        base.update(kw)
        self.cfg = Settings.from_env(**base)
        self.app = create_app(self.cfg)
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        self.srv = uvicorn.Server(uvicorn.Config(self.app, host="127.0.0.1", port=self.port, log_level="error"))
        threading.Thread(target=self.srv.run, daemon=True).start()
        for _ in range(100):
            try:
                requests.get(self.base + "/health", timeout=1)
                break
            except Exception:
                time.sleep(0.1)

    @property
    def base(self):
        return f"http://127.0.0.1:{self.port}/api"

    def upload(self, paths):
        out = []
        for i in range(0, len(paths), 40):
            files = [("files", (p.name, open(p, "rb"))) for p in paths[i:i + 40]]
            r = requests.post(self.base + "/documents", files=files)
            for _, (_, fh) in files:
                fh.close()
            out += r.json()["results"]
        return out

    def wait_all(self, timeout=3600):
        t0 = time.time()
        while time.time() - t0 < timeout:
            st = requests.get(self.base + "/stats").json()["documents"]
            if st["queued"] == 0 and st["processing"] == 0:
                return time.time() - t0
            time.sleep(0.5)
        raise TimeoutError

    def close(self):
        self.srv.should_exit = True


# ----------------------------------------------------------------------------- scoring
def norm_val(f, v):
    if v is None:
        return None
    if f in AMOUNTS:
        return round(float(v), 2)
    if f == "invoice_number":
        return normalize_key(str(v))
    if f in ("supplier_name", "customer_name"):
        return re.sub(r"[^a-z0-9]", "", str(v).lower())
    return str(v).strip().lower()


def same(f, a, b):
    if a is None or b is None:
        return a is None and b is None
    if f in AMOUNTS:
        return abs(float(a) - float(b)) <= 0.005
    return norm_val(f, a) == norm_val(f, b)


def pct(n, d):
    return round(100.0 * n / d, 2) if d else None


def quant(xs, q):
    if not xs:
        return None
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(q * (len(xs) - 1))))]


def match_invoices(gt_list, pred_list):
    """Match by normalised invoice number; a single unmatched GT/pred pair in a file is paired
    (covers records whose *number* is the field under test, e.g. the missing-number set)."""
    pred_by_key = defaultdict(list)
    for p in pred_list:
        pred_by_key[normalize_key(p.get("invoice_number"))].append(p)
    used, pairs = set(), []
    for g in gt_list:
        k = normalize_key(g.get("invoice_number"))
        cand = [p for p in pred_by_key.get(k, []) if id(p) not in used] if k else []
        if cand:
            used.add(id(cand[0]))
            pairs.append((g, cand[0]))
        else:
            pairs.append((g, None))
    rest = [p for p in pred_list if id(p) not in used]
    un = [i for i, (g, p) in enumerate(pairs) if p is None]
    if len(un) == 1 and len(rest) == 1:
        pairs[un[0]] = (pairs[un[0]][0], rest[0])
        used.add(id(rest[0]))
    extra = [p for p in pred_list if id(p) not in used]
    return pairs, extra


def issue_codes(inv):
    return {i["code"] for i in inv.get("issues", []) if not i["resolved"]}


def evaluate(seed: int, out: Path, include_xls=True):
    ds = Path(tempfile.mkdtemp(prefix="docintel-ds-"))
    t_gen = time.time()
    man = synth.build_dataset(ds, seed=seed, include_xls=include_xls)
    gen_s = time.time() - t_gen
    live = Live()
    try:
        files = [ds / m["file"] for m in man]
        t0 = time.time()
        up = live.upload(files)
        wall = live.wait_all()
        name2id = {u["filename"]: u.get("document_id") for u in up}
        docs = {}
        for m in man:
            did = name2id.get(m["file"])
            docs[m["file"]] = requests.get(f"{live.base}/documents/{did}").json() if did else {"status": "rejected", "invoices": [], "error": up[[u["filename"] for u in up].index(m["file"])].get("error")}
        invs_full = {}
        for d in docs.values():
            for i in d.get("invoices", []):
                invs_full[i["id"]] = requests.get(f"{live.base}/invoices/{i['id']}").json()

        # ---------------- document level
        exp_ok = [m for m in man if m["expect_status"] == "completed"]
        exp_fail = [m for m in man if m["expect_status"] == "failed"]
        ok_done = [m for m in exp_ok if docs[m["file"]]["status"] == "completed"]
        fail_correct = [m for m in exp_fail if docs[m["file"]]["status"] in ("failed", "rejected")]
        # a "completed" doc with zero invoices on a valid file counts as failed extraction
        ok_with_invoices = [m for m in ok_done if docs[m["file"]]["invoice_count"] >= 1]
        by_kind = defaultdict(lambda: {"n": 0, "completed": 0, "ms": []})
        for m in exp_ok:
            d = docs[m["file"]]
            k = d.get("kind") or m["category"]
            by_kind[k]["n"] += 1
            by_kind[k]["completed"] += d["status"] == "completed"
            if d.get("processing_ms") is not None:
                by_kind[k]["ms"].append(d["processing_ms"])
        doc_metrics = {
            "files_total": len(man), "valid_files": len(exp_ok), "invalid_files": len(exp_fail),
            "success_rate_valid_files_pct": pct(len(ok_done), len(exp_ok)),
            "success_with_invoice_extracted_pct": pct(len(ok_with_invoices), len(exp_ok)),
            "failure_rate_valid_files_pct": pct(len(exp_ok) - len(ok_done), len(exp_ok)),
            "corrupted_files_correctly_failed_pct": pct(len(fail_correct), len(exp_fail)),
            "unexpected_failures": [m["file"] for m in exp_ok if docs[m["file"]]["status"] != "completed"],
            "corrupted_files_wrongly_accepted": [m["file"] for m in exp_fail if m not in fail_correct],
            "failed_error_messages": sorted({(docs[m["file"]].get("error") or "")[:90] for m in exp_fail}),
        }
        timing = {}
        for k, v in by_kind.items():
            ms = v["ms"]
            timing[k] = {"files": v["n"], "completed": v["completed"], "mean_ms": round(statistics.mean(ms)) if ms else None,
                         "p50_ms": quant(ms, .5), "p95_ms": quant(ms, .95), "max_ms": max(ms) if ms else None}
        all_ms = [d["processing_ms"] for d in docs.values() if d.get("processing_ms") is not None and d["status"] == "completed"]
        pages_total = sum(d.get("page_count", 0) for d in docs.values())
        timing_overall = {"wall_clock_s_for_all_files": round(wall, 1), "files_per_s": round(len(man) / wall, 2), "pages_total": pages_total,
                          "mean_ms_per_doc": round(statistics.mean(all_ms)), "p50_ms": quant(all_ms, .5), "p95_ms": quant(all_ms, .95),
                          "dataset_generation_s": round(gen_s, 1)}

        # ---------------- field accuracy
        buckets = defaultdict(lambda: defaultdict(lambda: [0, 0]))  # bucket -> field -> [correct,total]
        rec = defaultdict(lambda: [0, 0])  # full-record exact match
        inv_found = defaultdict(lambda: [0, 0])
        extra_inv = 0
        invented = {"total_null_gt_fields": 0, "predicted_nonnull": 0, "cases": []}
        wrong_conf = {"wrong": 0, "wrong_flagged": 0, "wrong_unflagged_high_conf": 0}
        line_stats = defaultdict(lambda: [0, 0])
        review_rows = defaultdict(lambda: [0, 0])  # category -> [needs_review, total]
        errors_sample = []
        for m in exp_ok:
            d = docs[m["file"]]
            preds = [invs_full[i["id"]] for i in d.get("invoices", [])]
            pairs, extra = match_invoices(m["invoices"], preds)
            extra_inv += len(extra)
            style = m["tags"].get("style", "")
            heldout = bool(m["tags"].get("heldout"))
            cat = m["category"]
            groups = [f"cat:{cat}", "ALL", "heldout" if heldout else "dev"]
            q = m["tags"].get("quality")
            if q:
                groups.append(f"quality:{q}")
            for g, p in pairs:
                for b in groups:
                    inv_found[b][1] += 1
                    inv_found[b][0] += p is not None
                allok = True
                for f in FIELDS:
                    gv = g.get(f)
                    pv = p.get(f) if p else None
                    ok = same(f, gv, pv)
                    for b in groups:
                        buckets[b][f][1] += 1
                        buckets[b][f][0] += ok
                    if not ok:
                        allok = False
                        if len(errors_sample) < 60:
                            errors_sample.append({"file": m["file"], "field": f, "expected": gv, "got": pv})
                    if gv is None:
                        invented["total_null_gt_fields"] += 1
                        if pv is not None:
                            invented["predicted_nonnull"] += 1
                            invented["cases"].append({"file": m["file"], "field": f, "got": pv})
                    if p and pv is not None and not ok:
                        conf = (p.get("confidence") or {}).get(f, 1.0)
                        wrong_conf["wrong"] += 1
                        flagged = p["review_status"] in ("needs_review",)
                        wrong_conf["wrong_flagged"] += flagged
                        if not flagged and conf >= CONF_THRESHOLD:
                            wrong_conf["wrong_unflagged_high_conf"] += 1
                            wrong_conf.setdefault("unflagged_cases", []).append({"file": m["file"], "field": f, "expected": gv, "got": pv, "confidence": round(conf, 2)})
                for b in groups:
                    rec[b][1] += 1
                    rec[b][0] += allok
                # line items
                carries_lines = d.get("kind") in ("pdf", "image") or m["tags"].get("layout") == "line-level"
                gi, pi = (g.get("line_items", []) if carries_lines else []), (p.get("line_items", []) if p else [])
                for b in groups:
                    line_stats[b][1] += len(gi)
                for n, git in enumerate(gi):
                    hit = n < len(pi) and pi[n]["amount"] is not None and git.get("amount") is not None and abs(pi[n]["amount"] - git["amount"]) <= 0.005 \
                        and (git.get("description") or "").strip().lower() == (pi[n]["description"] or "").strip().lower()
                    for b in groups:
                        line_stats[b][0] += bool(hit)
                if p:
                    review_rows[cat][1] += 1
                    review_rows[cat][0] += p["review_status"] == "needs_review"
        field_acc = {}
        for b, fs in buckets.items():
            c = sum(v[0] for v in fs.values())
            t = sum(v[1] for v in fs.values())
            field_acc[b] = {"overall_field_accuracy_pct": pct(c, t), "fields_scored": t, "per_field_pct": {f: pct(*fs[f]) for f in FIELDS},
                            "full_record_exact_pct": pct(*rec[b]), "records": rec[b][1],
                            "invoice_detection_recall_pct": pct(*inv_found[b]), "line_item_accuracy_pct": pct(*line_stats[b]), "line_items": line_stats[b][1]}
        # ---------------- validation / error detection
        det = defaultdict(lambda: [0, 0])
        det_fp = {"clean_invoices": 0, "false_arithmetic_or_dup_flags": 0, "examples": []}
        arithmetic_codes = {"TOTAL_MISMATCH", "SUBTOTAL_MISMATCH", "LINE_ITEM_MISMATCH", "DUPLICATE_INVOICE", "DUPLICATE_INVOICE_CONFLICT", "CROSS_SOURCE_MISMATCH"}
        for m in exp_ok:
            d = docs[m["file"]]
            preds = [invs_full[i["id"]] for i in d.get("invoices", [])]
            for g in m["invoices"]:
                exp_flags = set(m["flags"].get(g["invoice_number"], []) or [])
                p = next((x for x in preds if normalize_key(x["invoice_number"]) == normalize_key(g["invoice_number"])), None)
                codes = issue_codes(p) if p else set()
                if exp_flags:
                    for c in exp_flags:
                        det[c][1] += 1
                        det[c][0] += c in codes
                else:
                    if m["category"] in ("digital_pdf", "digital_multipage", "bundle_pdf", "xlsx", "xls", "csv", "scanned_pdf", "image", "missing_field", "cross_pdf", "cross_sheet"):
                        bad = codes & arithmetic_codes
                        all_correct = p is not None and all(same(f, g.get(f), p.get(f)) for f in FIELDS)
                        if all_correct:
                            det_fp["clean_invoices"] += 1
                            if bad:  # values are right yet an arithmetic/duplicate alarm fired = real false alarm
                                det_fp["false_arithmetic_or_dup_flags"] += 1
                                if len(det_fp["examples"]) < 10:
                                    det_fp["examples"].append({"file": m["file"], "codes": sorted(bad)})
                        elif bad:
                            det_fp.setdefault("alarms_on_misread_records_(true_detections)", 0)
                            det_fp["alarms_on_misread_records_(true_detections)"] += 1
        # missing-field detection: required field missing -> MISSING_FIELD raised?
        miss = [0, 0]
        for m in man:
            if m["category"] != "missing_field":
                continue
            d = docs[m["file"]]
            preds = [invs_full[i["id"]] for i in d.get("invoices", [])]
            if not preds:
                continue
            f = m["tags"]["missing"]
            miss[1] += 1
            hit = any(i["code"] == "MISSING_FIELD" and i.get("field") == f for p in preds for i in p["issues"])
            miss[0] += hit
        # review routing: of all invoices with >=1 wrong core field, how many are in the review queue?
        route = [0, 0]
        for m in exp_ok:
            d = docs[m["file"]]
            preds = [invs_full[i["id"]] for i in d.get("invoices", [])]
            pairs, _ = match_invoices(m["invoices"], preds)
            for g, p in pairs:
                if p is None:
                    continue
                wrong = any(not same(f, g.get(f), p.get(f)) for f in FIELDS)
                injected = bool(m["flags"].get(g["invoice_number"]))
                if wrong:
                    route[1] += 1
                    route[0] += p["review_status"] == "needs_review"
        reasons = defaultdict(lambda: defaultdict(int))
        for m in exp_ok:
            if m["category"] not in ("digital_pdf", "digital_multipage", "bundle_pdf", "xlsx", "csv", "xls"):
                continue
            for i in docs[m["file"]].get("invoices", []):
                full = invs_full[i["id"]]
                if full["review_status"] == "needs_review":
                    for c in {x["code"] for x in full["issues"] if not x["resolved"] and x["severity"] != "info"}:
                        reasons[m["category"]][c] += 1
        # review load on clean inputs
        load = {k: {"needs_review_pct": pct(*v), "records": v[1]} for k, v in review_rows.items()}
        # ---------------- search
        sq = {"keyword": [0, 0, 0], "semantic": [0, 0, 0], "hybrid": [0, 0, 0]}
        qkinds = defaultdict(lambda: {m_: [0, 0] for m_ in ("keyword", "semantic", "hybrid")})
        cases = []
        seen = set()
        for m in exp_ok:
            if m["category"] not in ("digital_pdf", "xlsx", "csv", "digital_multipage"):
                continue
            for g in m["invoices"][:2]:
                if g["invoice_number"] in seen or not g.get("supplier_name"):
                    continue
                seen.add(g["invoice_number"])
                w = g["supplier_name"].split()[0]
                item = g["line_items"][0]["description"] if g.get("line_items") else None
                cases.append(("invoice_number", g["invoice_number"], g["invoice_number"]))
                cases.append(("supplier_typo", w[:-1] + "x" if len(w) > 4 else w, g["invoice_number"]))
                if item:
                    cases.append(("line_item_phrase", item, g["invoice_number"]))
            if len(cases) >= 240:
                break
        for kind, query, target in cases:
            for mode in sq:
                r = requests.get(f"{live.base}/search", params={"q": query, "mode": mode, "limit": 20}).json()
                nums = [normalize_key(i.get("invoice_number")) for i in r.get("items", []) if i.get("result_type") == "invoice"]
                # for non-unique queries (supplier / item) any invoice sharing the target's supplier counts
                tgt = normalize_key(target)
                items = [it for it in r.get("items", []) if it.get("result_type") == "invoice"]
                if kind == "invoice_number":
                    rank = next((n for n, it in enumerate(items) if normalize_key(it["invoice_number"]) == tgt), None)
                elif kind == "supplier_typo":
                    sup = next((g["supplier_name"] for m in man for g in m["invoices"] if g["invoice_number"] == target), None)
                    rank = next((n for n, it in enumerate(items) if it.get("supplier_name") == sup), None)
                else:  # any invoice that really contains that line item is a relevant answer
                    q_l = query.lower()
                    rank = next((n for n, it in enumerate(items) if any((li["description"] or "").lower() == q_l for li in it.get("line_items", []))), None)
                qkinds[kind][mode][1] += 1
                qkinds[kind][mode][0] += rank is not None and rank < 5
                sq[mode][1] += 1
                sq[mode][0] += rank == 0
                sq[mode][2] += rank is not None and rank < 5
        search = {"queries_per_mode": sq["keyword"][1],
                  "by_query_type_hit_at_5_pct": {k: {m_: pct(*v) for m_, v in d.items()} for k, d in qkinds.items()},
                  "overall": {m_: {"hit_at_1_pct": pct(v[0], v[1]), "hit_at_5_pct": pct(v[2], v[1])} for m_, v in sq.items()}}
        search["latency_ms"] = {}
        for mode in ("keyword", "semantic", "hybrid"):
            ts = []
            for _ in range(30):
                t = time.time()
                requests.get(f"{live.base}/search", params={"q": "consulting services", "mode": mode})
                ts.append((time.time() - t) * 1000)
            search["latency_ms"][mode] = {"p50": round(quant(ts, .5), 1), "p95": round(quant(ts, .95), 1)}
        result = {
            "seed": seed, "documents": doc_metrics, "timing_by_kind": timing, "timing_overall": timing_overall,
            "field_accuracy": field_acc, "extra_invoices_predicted": extra_inv,
            "invented_values": {"gt_null_fields": invented["total_null_gt_fields"], "predicted_nonnull_where_gt_null": invented["predicted_nonnull"],
                                "cases": invented["cases"][:10]},
            "confidence_calibration": wrong_conf,
            "validation": {"detection_recall_pct": {c: pct(*v) for c, v in det.items()}, "detection_counts": {c: v for c, v in det.items()},
                           "missing_field_flag_recall_pct": pct(*miss), "missing_field_cases": miss[1],
                           "false_alarms_on_clean_invoices": det_fp,
                           "wrong_records_routed_to_review_pct": pct(*route), "wrong_records": route[1]},
            "review_queue_load_by_category": load, "review_reasons_clean_inputs": {k: dict(v) for k, v in reasons.items()}, "search": search, "error_sample": errors_sample,
        }
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, indent=1, default=str))
        return result
    finally:
        live.close()


def stress(pages: int, scanned_pages: int, out: Path):
    tmp = Path(tempfile.mkdtemp(prefix="docintel-stress-"))
    big = tmp / "stress_digital.pdf"
    t = time.time()
    invs = synth.build_stress_pdf(big, pages=pages)
    gen_s = time.time() - t
    import pypdfium2 as pdfium
    n_pages = len(pdfium.PdfDocument(str(big)))
    live = Live()
    res = {"digital": {"pages": n_pages, "invoices_in_file": len(invs), "file_mb": round(big.stat().st_size / 1e6, 2), "generation_s": round(gen_s, 1)}}
    try:
        t0 = time.time()
        up = live.upload([big])
        did = up[0]["document_id"]
        peak = 0
        while True:
            d = requests.get(f"{live.base}/documents/{did}").json()
            peak = max(peak, _rss_mb())
            if d["status"] in ("completed", "failed"):
                break
            time.sleep(0.25)
        el = time.time() - t0
        got = {normalize_key(i["invoice_number"]): i for i in d["invoices"]}
        correct = sum(1 for g in invs if normalize_key(g["invoice_number"]) in got and abs((got[normalize_key(g["invoice_number"])]["total"] or -1) - float(g["total"])) < 0.01)
        res["digital"].update(status=d["status"], elapsed_s=round(el, 2), pages_per_s=round(n_pages / el, 1), processing_ms=d["processing_ms"],
                              invoices_detected=d["invoice_count"], totals_exactly_correct=correct, totals_correct_pct=pct(correct, len(invs)),
                              peak_rss_mb=round(peak))
        # scanned PDF (OCR) - smaller sample, extrapolate
        sm = tmp / "stress_scan.pdf"
        small = synth.build_stress_pdf(tmp / "s_src.pdf", pages=scanned_pages, seed=5)
        imgs = [synth.degrade(im, "moderate", __import__("random").Random(1)) for im in synth.pdf_to_images(tmp / "s_src.pdf", 150)]
        imgs[0].save(sm, "PDF", resolution=150, save_all=True, append_images=imgs[1:])
        t0 = time.time()
        up = live.upload([sm])
        did = up[0]["document_id"]
        while True:
            d = requests.get(f"{live.base}/documents/{did}").json()
            if d["status"] in ("completed", "failed"):
                break
            time.sleep(0.5)
        el = time.time() - t0
        got = {normalize_key(i["invoice_number"]): i for i in d["invoices"]}
        correct = sum(1 for g in small if normalize_key(g["invoice_number"]) in got and abs((got[normalize_key(g["invoice_number"])]["total"] or -1) - float(g["total"])) < 0.01)
        res["scanned_ocr"] = {"pages": len(imgs), "status": d["status"], "elapsed_s": round(el, 1), "s_per_page": round(el / len(imgs), 2),
                              "extrapolated_minutes_for_1000_pages": round(el / len(imgs) * 1000 / 60, 1), "invoices_in_file": len(small),
                              "invoices_detected": d["invoice_count"], "totals_correct_pct": pct(correct, len(small)), "cpu_cores": os.cpu_count()}
    finally:
        live.close()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(res, indent=1))
    return res


def _rss_mb():
    try:
        for ln in open("/proc/self/status"):
            if ln.startswith("VmRSS"):
                return int(ln.split()[1]) / 1024
    except Exception:
        return 0
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--out", default=str(HERE / "results" / "run.json"))
    ap.add_argument("--stress", type=int, default=0)
    ap.add_argument("--scan-pages", type=int, default=40)
    a = ap.parse_args()
    r = stress(a.stress, a.scan_pages, Path(a.out)) if a.stress else evaluate(a.seed, Path(a.out))
    print(json.dumps(r, indent=1, default=str)[:6000])
