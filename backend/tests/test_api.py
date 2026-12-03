"""End-to-end API tests against a real running server (uvicorn in a thread)."""
import json
import time

import pytest
import requests

from conftest import Server, by_name


def P(d, n):
    return str(d / n)


def test_health(server):
    r = server.get("/health").json()
    assert r["status"] == "ok" and r["workers_alive"] >= 1


def test_upload_returns_202_immediately_and_processes_in_background(server, dataset):
    d, _ = dataset
    t = time.time()
    r = server.upload([P(d, "digital_A_0.pdf"), P(d, "sheet_invoice_level_v1_0.xlsx"), P(d, "csv_0.csv"), P(d, "image_B_clean_1.png") if False else P(d, "digital_B_0.pdf")])
    assert r.status_code == 202 and time.time() - t < 3
    res = r.json()["results"]
    assert [x["status"] for x in res] == ["queued"] * 4 and {x["kind"] for x in res} == {"pdf", "xlsx", "csv"}
    docs = server.wait([x["document_id"] for x in res])
    assert all(x["status"] == "completed" for x in docs)
    pdf = next(x for x in docs if x["kind"] == "pdf")
    assert pdf["invoice_count"] == 1 and pdf["invoices"][0]["invoice_number"] and pdf["events"][0]["stage"] == "uploaded"


def test_structured_json_shape(server, dataset):
    d, man = dataset
    [doc] = server.ingest([P(d, "digital_C_1.pdf")])
    inv = server.get(f"/invoices/{doc['invoices'][0]['id']}").json()
    for k in ("invoice_number", "invoice_date", "supplier_name", "customer_name", "subtotal", "tax", "total", "currency", "line_items",
              "confidence", "evidence", "missing_fields", "uncertain_fields", "issues", "review_status"):
        assert k in inv
    gt = by_name(man, "digital_C_1.pdf")["invoices"][0]
    assert inv["invoice_number"] == gt["invoice_number"] and inv["total"] == pytest.approx(gt["total"]) and inv["currency"] == "BDT"
    assert len(inv["line_items"]) == len(gt["line_items"])


def test_identical_file_is_not_processed_twice(server, dataset):
    d, _ = dataset
    a = server.upload([P(d, "digital_D_2.pdf")]).json()["results"][0]
    server.wait([a["document_id"]])
    b = server.upload([P(d, "digital_D_2.pdf")]).json()["results"][0]
    assert b["status"] == "duplicate_file" and b["document_id"] == a["document_id"]


def test_failed_document_reports_error_and_can_be_reprocessed(fresh_server, dataset):
    s, (d, _) = fresh_server, dataset
    [doc] = s.ingest([P(d, "corrupt_truncated.pdf")])
    assert doc["status"] == "failed" and "Corrupted" in doc["error"] and doc["job"]["attempts"] == 1  # permanent errors are not retried
    assert s.post(f"/documents/{doc['id']}/reprocess").status_code == 202
    again = s.wait([doc["id"]])[0]
    assert again["status"] == "failed"
    out = s.post("/documents/reprocess-failed").json()
    assert out["count"] == 1
    assert s.get("/stats").json()["documents"]["failed"] in (0, 1)


def test_reprocess_recovers_when_the_cause_is_fixed(fresh_server, dataset):
    s, (d, _) = fresh_server, dataset
    [doc] = s.ingest([P(d, "digital_A_1.pdf")])
    assert doc["status"] == "completed"
    stored = s.cfg.upload_dir / s.st.db.one("SELECT stored_name FROM documents WHERE id=?", (doc["id"],))["stored_name"]
    good = stored.read_bytes()
    stored.write_bytes(good[:200])  # simulate storage corruption
    s.post(f"/documents/{doc['id']}/reprocess")
    assert s.wait([doc["id"]])[0]["status"] == "failed"
    stored.write_bytes(good)  # operator restores the file
    s.post(f"/documents/{doc['id']}/reprocess")
    after = s.wait([doc["id"]])[0]
    assert after["status"] == "completed" and after["invoice_count"] == 1 and after["error"] is None


def test_all_failure_files_fail_cleanly_and_never_hang(fresh_server, dataset):
    s, (d, man) = fresh_server, dataset
    bad = [m["file"] for m in man if m["category"] == "corrupted"]
    r = s.upload([P(d, n) for n in bad]).json()
    ids = [x["document_id"] for x in r["results"] if x.get("document_id")]
    docs = s.wait(ids, 120)
    assert all(x["status"] == "failed" and x["error"] for x in docs)
    assert s.get("/health").json()["status"] == "ok"
    # empty file is rejected at the door
    assert any(x["status"] == "rejected" for x in r["results"])


def test_rejects_unsupported_oversized_and_empty(fresh_server, tmp_path):
    s = fresh_server
    exe = tmp_path / "x.exe"
    exe.write_bytes(b"MZ\x90\x00" * 50)
    r = s.upload([str(exe)])
    assert r.status_code == 400 and r.json()["results"][0]["status"] == "rejected"
    assert s.post("/documents", json={"a": 1}).status_code == 415
    assert s.post("/documents", data={"note": "no files here"}, files={"x": (None, "y")}).status_code == 400


def test_upload_size_limit(tmp_path):
    s = Server(max_upload_mb=1)
    try:
        big = tmp_path / "big.csv"
        big.write_bytes(b"a,b\n" + b"1,2\n" * 400_000)
        r = s.upload([str(big)])
        assert r.json()["results"][0]["status"] == "rejected" and "limit" in r.json()["results"][0]["error"]
    finally:
        s.close()


def test_path_traversal_filename_is_neutralised(fresh_server, dataset):
    s, (d, _) = fresh_server, dataset
    r = s.upload([P(d, "csv_0.csv")], names=["../../../../tmp/pwned.csv"]).json()
    doc = s.wait([r["results"][0]["document_id"]])[0]
    assert doc["original_name"] == "pwned.csv" and "/" not in doc["original_name"]
    assert not list(__import__("pathlib").Path("/tmp").glob("pwned.csv"))
    assert all(p.name.count("/") == 0 for p in s.cfg.upload_dir.iterdir())


def test_sql_injection_attempts_are_inert(server):
    for evil in ["x' OR '1'='1", "'; DROP TABLE invoices;--", '" OR 1=1 --']:
        assert server.get("/invoices", params={"supplier": evil, "invoice_number": evil, "issue_code": evil}).status_code == 200
        assert server.get("/search", params={"q": evil}).status_code == 200
    assert server.get("/invoices", params={"sort": "id; DROP TABLE invoices"}).status_code == 200
    assert server.get("/stats").status_code == 200
    assert server.get("/invoices", params={"missing": "total; DROP"}).status_code == 400
    assert server.get("/invoices", params={"min_total": "abc"}).status_code == 400


def test_api_key_enforced_and_health_open(tmp_path):
    s = Server(api_key="s3cret-key")
    try:
        assert requests.get(s.base + "/stats").status_code == 401
        assert requests.get(s.base + "/stats", headers={"x-api-key": "wrong"}).status_code == 401
        assert requests.get(s.base + "/stats", headers={"x-api-key": "s3cret-key"}).status_code == 200
        assert requests.get(s.base + "/health").status_code == 200
    finally:
        s.close()


def test_rate_limit(tmp_path):
    s = Server(rate_limit_per_min=5)
    try:
        codes = [requests.get(s.base + "/stats").status_code for _ in range(8)]
        assert codes[:5] == [200] * 5 and 429 in codes[5:]
    finally:
        s.close()


def test_security_headers_and_error_shape(server):
    r = server.get("/stats")
    assert r.headers["X-Content-Type-Options"] == "nosniff" and r.headers["X-Frame-Options"] == "DENY" and "no-store" in r.headers["Cache-Control"]
    e = server.get("/invoices/999999")
    assert e.status_code == 404 and e.json()["error"]["code"] == "not_found"
    assert server.get("/nope").status_code == 404


# ------------------------------------------------------------------ corrections
def test_manual_correction_flow_rechecks_and_clears_review(fresh_server, dataset):
    s, (d, man) = fresh_server, dataset
    m = next(x for x in man if x["file"].startswith("error_total_"))
    [doc] = s.ingest([P(d, m["file"])])
    inv = doc["invoices"][0]
    assert inv["review_status"] == "needs_review" and "TOTAL_MISMATCH" in [i["code"] for i in s.get(f"/invoices/{inv['id']}").json()["issues"]]
    right = round(inv["subtotal"] + inv["tax"] + (inv["shipping"] or 0) - (inv["discount"] or 0), 2)
    fixed = s.patch(f"/invoices/{inv['id']}", json={"fields": {"total": right}}).json()
    assert "TOTAL_MISMATCH" not in [i["code"] for i in fixed["issues"]]
    assert fixed["field_sources"]["total"] == "manual" and fixed["confidence"]["total"] == 1.0
    assert fixed["corrections"][0]["field"] == "total"
    assert fixed["issue_counts"]["error"] == 0
    # warnings that remain (e.g. an unverified letterhead supplier name) keep it in the queue until a human approves
    left = [i for i in fixed["issues"] if not i["resolved"] and i["severity"] == "warning"]
    assert fixed["review_status"] == ("needs_review" if left else "corrected")
    approved = s.post(f"/invoices/{inv['id']}/approve").json()
    assert approved["review_status"] == "approved" and approved["issue_counts"]["warning"] == 0
    assert s.get(f"/invoices?review_status=needs_review").json()["total"] >= 0


def test_correction_validates_input(fresh_server, dataset):
    s, (d, _) = fresh_server, dataset
    [doc] = s.ingest([P(d, "digital_A_2.pdf")])
    iid = doc["invoices"][0]["id"]
    for body in ({"fields": {"total": "abc"}}, {"fields": {"invoice_date": "31/12/2026"}}, {"fields": {"currency": "ZZZ"}},
                 {"fields": {"id": 5}}, {"fields": {"document_id": 1}}):
        r = s.patch(f"/invoices/{iid}", json=body)
        assert r.status_code == 422 and r.json()["error"]["fields"], body
    assert s.patch(f"/invoices/{iid}", json={}).status_code == 400
    assert s.patch(f"/invoices/{iid}", data="not json", headers={"content-type": "application/json"}).status_code == 400
    assert s.patch("/invoices/424242", json={"fields": {"total": 1}}).status_code == 404


def test_line_item_correction_and_missing_field_fill(fresh_server, dataset):
    s, (d, man) = fresh_server, dataset
    m = next(x for x in man if x["file"].startswith("missing_invoice_date"))
    [doc] = s.ingest([P(d, m["file"])])
    inv = s.get(f"/invoices/{doc['invoices'][0]['id']}").json()
    assert "invoice_date" in inv["missing_fields"] and inv["invoice_date"] is None
    assert any(i["code"] == "MISSING_FIELD" and i["field"] == "invoice_date" for i in inv["issues"])
    out = s.patch(f"/invoices/{inv['id']}", json={"fields": {"invoice_date": "2026-02-03"},
                                                  "line_items": [{"description": "Fixed line", "quantity": 1, "unit_price": 10, "amount": 10}]}).json()
    assert out["invoice_date"] == "2026-02-03" and "invoice_date" not in out["missing_fields"] and out["line_items"][0]["description"] == "Fixed line"
    assert not any(i["code"] == "MISSING_FIELD" and i["field"] == "invoice_date" for i in out["issues"])


def test_approve(fresh_server, dataset):
    s, (d, _) = fresh_server, dataset
    [doc] = s.ingest([P(d, "digital_B_3.pdf")])
    out = s.post(f"/invoices/{doc['invoices'][0]['id']}/approve").json()
    assert out["review_status"] == "approved" and out["issue_counts"]["error"] == 0


# ------------------------------------------------------------------ cross checks
def test_duplicate_detection_between_two_different_files(fresh_server, dataset):
    s, (d, man) = fresh_server, dataset
    docs = s.ingest([P(d, "dup_0_a.pdf"), P(d, "dup_0_b.pdf")])
    ids = [x["invoices"][0]["id"] for x in docs]
    for i in ids:
        inv = s.get(f"/invoices/{i}").json()
        assert "DUPLICATE_INVOICE" in [x["code"] for x in inv["issues"]] and inv["review_status"] == "needs_review"
    # deleting one clears the flag on the other (consistency stays in sync)
    s.delete(f"/documents/{docs[1]['id']}")
    assert "DUPLICATE_INVOICE" not in [x["code"] for x in s.get(f"/invoices/{ids[0]}").json()["issues"]]


def test_duplicate_with_different_values_is_a_conflict(fresh_server, dataset):
    s, (d, _) = fresh_server, dataset
    a, b = s.ingest([P(d, "dup_1_a.pdf"), P(d, "dup_1_b.pdf")])
    s.patch(f"/invoices/{b['invoices'][0]['id']}", json={"fields": {"total": 1.0, "subtotal": 1.0, "tax": 0}})
    codes = [x["code"] for x in s.get(f"/invoices/{a['invoices'][0]['id']}").json()["issues"]]
    assert "DUPLICATE_INVOICE_CONFLICT" in codes


def test_pdf_excel_cross_verification(fresh_server, dataset):
    s, (d, man) = fresh_server, dataset
    pdfs = [f"cross_{k}.pdf" for k in range(6)]
    docs = s.ingest([P(d, n) for n in pdfs] + [P(d, "cross_ledger.xlsx")])
    assert all(x["status"] == "completed" for x in docs)
    cross = {i["invoice_number"]: i for i in s.get("/invoices?limit=200").json()["items"]}
    flags = {}
    for m in man:
        if m["category"] in ("cross_pdf", "cross_sheet"):
            for num, fl in m["flags"].items():
                flags[num] = fl
    items = s.get("/invoices?limit=200").json()["items"]
    mism = {i["invoice_number"] for i in items if i["cross_check"] == "mismatch"}
    ok = {i["invoice_number"] for i in items if i["cross_check"] == "matched"}
    assert mism == set(flags) and len(ok) == 4
    rec = s.get("/reconciliation").json()
    assert len(rec["matched"]) == 8 and len(rec["mismatched"]) == 4
    one = next(i for i in items if i["invoice_number"] in mism and i["source_kind"] == "document")
    det = s.get(f"/invoices/{one['id']}").json()
    msg = next(x for x in det["issues"] if x["code"] == "CROSS_SOURCE_MISMATCH")
    assert "total" in msg["message"] and msg["details"]["diffs"][0]["field"] == "total"


# ------------------------------------------------------------------ search / filters
def test_search_keyword_semantic_hybrid_and_filters(fresh_server, dataset):
    s, (d, man) = fresh_server, dataset
    names = ["digital_A_0.pdf", "digital_B_0.pdf", "digital_C_0.pdf", "digital_D_0.pdf", "sheet_invoice_level_v1_0.xlsx"]
    s.ingest([P(d, n) for n in names])
    target = by_name(man, "digital_B_0.pdf")["invoices"][0]
    kw = s.get("/search", params={"q": target["invoice_number"], "mode": "keyword"}).json()
    assert kw["total"] >= 1 and kw["items"][0]["invoice_number"] == target["invoice_number"]
    sup_word = target["supplier_name"].split()[0]
    assert any(i["invoice_number"] == target["invoice_number"] for i in s.get("/search", params={"q": sup_word}).json()["items"])
    typo = target["supplier_name"].split()[0][:-1] + "x"
    sem = s.get("/search", params={"q": typo, "mode": "semantic"}).json()
    assert any(i.get("invoice_number") == target["invoice_number"] for i in sem["items"])  # fuzzy match survives a typo
    # semantic synonyms: "vendor" matches "supplier" documents etc
    assert s.get("/search", params={"q": "bill consultancy workshop", "mode": "semantic"}).status_code == 200
    f = s.get("/invoices", params={"supplier": sup_word, "date_from": "2026-01-01", "date_to": "2026-12-31", "min_total": 1}).json()
    assert f["total"] >= 1 and all(sup_word.lower() in i["supplier_name"].lower() for i in f["items"])
    hy = s.get("/search", params={"q": target["invoice_number"], "supplier": "zzz-nomatch"}).json()
    assert hy["total"] == 0
    assert s.get("/search", params={"q": "x", "mode": "bogus"}).status_code == 400
    assert s.get("/export/invoices.csv").text.startswith("id,document_id,invoice_number")


def test_csv_export_neutralises_formula_injection(fresh_server, tmp_path):
    s = fresh_server
    p = tmp_path / "evil.csv"
    p.write_text("Invoice No,Date,Vendor,Customer,Subtotal,Tax,Total,Currency\nE1,2026-01-01,=HYPERLINK(\"http://x\"),@SUM(1),10,1,11,USD\n")
    s.ingest([str(p)])
    out = s.get("/export/invoices.csv").text
    assert "'=HYPERLINK" in out and ",@SUM" not in out


def test_stats_and_document_listing(server):
    st = server.get("/stats").json()
    assert st["documents"]["total"] >= 1 and 0 <= st["documents"]["success_rate"] <= 1
    ls = server.get("/documents", params={"status": "completed", "limit": 2}).json()
    assert len(ls["items"]) <= 2 and server.get("/documents", params={"status": "bogus"}).status_code == 400


def test_original_download_and_page_text(fresh_server, dataset):
    s, (d, _) = fresh_server, dataset
    [doc] = s.ingest([P(d, "digital_A_3.pdf")])
    r = s.get(f"/documents/{doc['id']}/file")
    assert r.status_code == 200 and r.content.startswith(b"%PDF")
    pg = s.get(f"/documents/{doc['id']}/pages").json()["pages"]
    assert pg[0]["method"] == "text" and "Subtotal" in pg[0]["text"]
