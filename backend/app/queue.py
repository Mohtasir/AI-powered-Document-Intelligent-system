"""Durable job queue in the database + in-process worker threads.

Properties: survives restarts (jobs are rows), at-least-once with idempotent processing,
atomic claiming (no two workers take the same job), exponential backoff for *retryable*
errors only (corrupt files fail fast), stale-lock recovery for crashed workers."""
from __future__ import annotations

import logging
import threading
import time

from .config import Settings
from .db import Database, now
from .models import DocIntelError
from .services import Services

log = logging.getLogger("docintel.queue")


class JobQueue:
    def __init__(self, cfg: Settings, db: Database, svc: Services):
        self.cfg, self.db, self.svc = cfg, db, svc
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._threads: list[threading.Thread] = []

    # ---- producer ------------------------------------------------------------------
    def enqueue(self, doc_id: int, max_attempts: int | None = None) -> int:
        t = now()
        cur = self.db.x("INSERT INTO jobs(document_id,type,status,max_attempts,run_after,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                        (doc_id, "process", "pending", max_attempts or self.cfg.job_max_attempts, 0, t, t))
        self._wake.set()
        return cur.lastrowid

    # ---- consumer --------------------------------------------------------------------
    def claim(self):
        with self.db.tx():
            row = self.db.one("SELECT * FROM jobs WHERE status='pending' AND run_after<=? ORDER BY id LIMIT 1", (time.time(),))
            if not row:
                return None
            self.db.x("UPDATE jobs SET status='running', locked_at=?, attempts=attempts+1, updated_at=? WHERE id=?",
                      (time.time(), now(), row["id"]))
            return self.db.one("SELECT * FROM jobs WHERE id=?", (row["id"],))

    def run_one(self) -> bool:
        job = self.claim()
        if not job:
            return False
        t0 = time.time()
        try:
            self.svc.process_document(job["document_id"])
            self.db.x("UPDATE jobs SET status='done', updated_at=?, last_error=NULL WHERE id=?", (now(), job["id"]))
        except Exception as e:  # noqa: BLE001 - every failure must be recorded
            ms = int((time.time() - t0) * 1000)
            retryable = isinstance(e, DocIntelError) and e.retryable or not isinstance(e, DocIntelError) and _is_infra(e)
            final = (not retryable) or job["attempts"] >= job["max_attempts"]
            log.warning("job %s doc %s failed (%s) final=%s: %s", job["id"], job["document_id"], type(e).__name__, final, e)
            self.svc.mark_failed(job["document_id"], e, final, ms)
            if final:
                self.db.x("UPDATE jobs SET status='failed', last_error=?, updated_at=? WHERE id=?", (str(e)[:500], now(), job["id"]))
            else:
                delay = self.cfg.job_backoff_base_s * (2 ** (job["attempts"] - 1))
                self.db.x("UPDATE jobs SET status='pending', run_after=?, last_error=?, locked_at=NULL, updated_at=? WHERE id=?",
                          (time.time() + delay, str(e)[:500], now(), job["id"]))
                threading.Timer(delay + 0.05, self._wake.set).start()
        return True

    def recover_stale(self) -> int:
        """Jobs whose worker died (container restart / OOM) are re-queued."""
        cutoff = time.time() - self.cfg.job_stale_after_s
        rows = self.db.q("SELECT id, document_id FROM jobs WHERE status='running' AND locked_at<?", (cutoff,))
        for r in rows:
            self.db.x("UPDATE jobs SET status='pending', locked_at=NULL, updated_at=? WHERE id=?", (now(), r["id"]))
            self.db.x("UPDATE documents SET status='queued', stage='recovered', updated_at=? WHERE id=? AND status='processing'",
                      (now(), r["document_id"]))
        return len(rows)

    def recover_on_startup(self) -> int:
        """At startup no worker of *this* process exists, so every 'running' job is orphaned."""
        rows = self.db.q("SELECT id, document_id FROM jobs WHERE status='running'")
        for r in rows:
            self.db.x("UPDATE jobs SET status='pending', locked_at=NULL, updated_at=? WHERE id=?", (now(), r["id"]))
            self.db.x("UPDATE documents SET status='queued', stage='recovered', updated_at=? WHERE id=? AND status='processing'",
                      (now(), r["document_id"]))
        return len(rows)

    def _loop(self):
        last_sweep = 0.0
        while not self._stop.is_set():
            try:
                if time.time() - last_sweep > 60:
                    self.recover_stale()
                    last_sweep = time.time()
                if not self.run_one():
                    self._wake.wait(timeout=1.0)
                    self._wake.clear()
            except Exception:  # keep the worker alive no matter what
                log.exception("worker loop error")
                time.sleep(1)

    def start(self):
        n = self.recover_on_startup()
        if n:
            log.info("recovered %d orphaned job(s)", n)
        for i in range(self.cfg.worker_threads):
            t = threading.Thread(target=self._loop, name=f"worker-{i}", daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self, timeout=5):
        self._stop.set()
        self._wake.set()
        for t in self._threads:
            t.join(timeout)

    def drain(self, timeout=300):
        """Block until no pending/running jobs remain (tests, CLI)."""
        end = time.time() + timeout
        while time.time() < end:
            r = self.db.one("SELECT COUNT(*) c FROM jobs WHERE status IN ('pending','running')")
            if r["c"] == 0:
                return True
            time.sleep(0.1)
        return False


def _is_infra(e: Exception) -> bool:
    import sqlite3
    return isinstance(e, (sqlite3.OperationalError, MemoryError, TimeoutError, ConnectionError, OSError)) and not isinstance(e, FileNotFoundError)
