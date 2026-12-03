"""Background-job reliability: retries, backoff, no retry for permanent errors, crash recovery."""
import time

import pytest

from app.models import TransientError
from conftest import Server


def test_transient_errors_are_retried_with_backoff_then_succeed(fresh_server, dataset, monkeypatch):
    s, (d, _) = fresh_server, dataset
    calls = {"n": 0}
    real = s.st.svc.process_document

    def flaky(doc_id):
        calls["n"] += 1
        if calls["n"] < 3:
            raise TransientError("temporary OCR engine hiccup")
        return real(doc_id)
    monkeypatch.setattr(s.st.svc, "process_document", flaky)
    [doc] = s.ingest([str(d / "digital_A_4.pdf")])
    assert doc["status"] == "completed" and calls["n"] == 3
    assert [e["level"] for e in doc["events"]].count("warn") == 2  # two "will retry" events


def test_retries_are_bounded_then_job_fails_permanently(fresh_server, dataset, monkeypatch):
    s, (d, _) = fresh_server, dataset

    def always(doc_id):
        raise TransientError("service down")
    monkeypatch.setattr(s.st.svc, "process_document", always)
    [doc] = s.ingest([str(d / "digital_A_5.pdf")])
    assert doc["status"] == "failed" and doc["job"]["attempts"] == 3 and "service down" in doc["error"]


def test_orphaned_running_jobs_are_recovered_on_startup(fresh_server, dataset):
    s, (d, _) = fresh_server, dataset
    r = s.upload([str(d / "digital_B_4.pdf")]).json()["results"][0]
    s.wait([r["document_id"]])
    # simulate a crash mid-processing: job stuck in 'running', document in 'processing'
    s.st.db.x("UPDATE jobs SET status='running', locked_at=? WHERE document_id=?", (time.time(), r["document_id"]))
    s.st.db.x("UPDATE documents SET status='processing' WHERE id=?", (r["document_id"],))
    assert s.st.queue.recover_on_startup() == 1
    again = s.wait([r["document_id"]])[0]
    assert again["status"] == "completed"


def test_stale_locks_are_released(fresh_server, dataset):
    s, (d, _) = fresh_server, dataset
    r = s.upload([str(d / "digital_C_4.pdf")]).json()["results"][0]
    s.wait([r["document_id"]])
    s.st.db.x("UPDATE jobs SET status='running', locked_at=? WHERE document_id=?", (time.time() - 99999, r["document_id"]))
    assert s.st.queue.recover_stale() == 1


def test_parallel_batch_all_complete_without_loss(fresh_server, dataset):
    s, (d, man) = fresh_server, dataset
    names = [m["file"] for m in man if m["category"] in ("digital_pdf", "xlsx", "csv")][:30]
    r = s.upload([str(d / n) for n in names]).json()
    ids = [x["document_id"] for x in r["results"]]
    docs = s.wait(ids, 240)
    assert len(set(ids)) == len(names) and all(x["status"] == "completed" for x in docs)
    assert s.st.db.one("SELECT COUNT(*) c FROM jobs WHERE status='done'")["c"] == len(names)
