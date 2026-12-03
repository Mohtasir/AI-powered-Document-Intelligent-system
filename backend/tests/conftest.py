import json
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest
import requests
import uvicorn

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "eval"))

from app.api.app import create_app  # noqa: E402
from app.config import Settings  # noqa: E402


@pytest.fixture(scope="session")
def dataset(tmp_path_factory):
    import synth
    d = tmp_path_factory.mktemp("dataset")
    man = synth.build_dataset(d, seed=7)
    return d, man


def by_name(man, name):
    return next(m for m in man if m["file"] == name)


class Server:
    def __init__(self, **overrides):
        self.tmp = Path(tempfile.mkdtemp())
        base = dict(data_dir=self.tmp, extraction_mode="rules", worker_threads=2, rate_limit_per_min=0, job_backoff_base_s=0.05)
        base.update(overrides)
        self.cfg = Settings.from_env(**base)
        self.app = create_app(self.cfg)
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        self.server = uvicorn.Server(uvicorn.Config(self.app, host="127.0.0.1", port=self.port, log_level="error", lifespan="on"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        for _ in range(100):
            try:
                if requests.get(self.base + "/health", timeout=1).status_code == 200:
                    break
            except Exception:
                time.sleep(0.1)
        self.st = self.app.state.st
        self.headers = {}

    @property
    def base(self):
        return f"http://127.0.0.1:{self.port}/api"

    def _kw(self, kw):
        h = dict(self.headers)
        h.update(kw.pop("headers", {}) or {})
        return dict(kw, headers=h)

    def get(self, p, **kw):
        return requests.get(self.base + p, **self._kw(kw))

    def post(self, p, **kw):
        return requests.post(self.base + p, **self._kw(kw))

    def patch(self, p, **kw):
        return requests.patch(self.base + p, **self._kw(kw))

    def delete(self, p, **kw):
        return requests.delete(self.base + p, **self._kw(kw))

    def upload(self, paths, names=None):
        files = []
        for i, p in enumerate(paths):
            files.append(("files", ((names[i] if names else Path(p).name), open(p, "rb"))))
        try:
            r = self.post("/documents", files=files)
        finally:
            for _, (_, fh) in files:
                fh.close()
        return r

    def wait(self, ids, timeout=180):
        end = time.time() + timeout
        while time.time() < end:
            docs = [self.get(f"/documents/{i}").json() for i in ids]
            if all(d["status"] in ("completed", "failed") for d in docs):
                return docs
            time.sleep(0.2)
        raise TimeoutError(f"documents not finished: {ids}")

    def ingest(self, paths):
        r = self.upload(paths)
        ids = [x["document_id"] for x in r.json()["results"] if x.get("document_id")]
        return self.wait(ids)

    def close(self):
        self.server.should_exit = True
        self.thread.join(5)


@pytest.fixture(scope="module")
def server():
    s = Server()
    yield s
    s.close()


@pytest.fixture()
def fresh_server():
    s = Server()
    yield s
    s.close()
