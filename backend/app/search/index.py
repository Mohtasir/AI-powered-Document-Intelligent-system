"""Search index: SQLite FTS5 (BM25 keyword) + embedding chunks (cosine) fused with Reciprocal
Rank Fusion. For > ~1M chunks swap the vector part for pgvector/Qdrant (see docs)."""
from __future__ import annotations

import re
import threading

import numpy as np

from ..db import Database
from .embed import Embedder

MAX_BODY = 20000


def _fts_query(q: str, mode="and") -> str | None:
    toks = re.findall(r"[\w\-/.]+", q, flags=re.UNICODE)
    toks = [t.strip("-/.") for t in toks if t.strip("-/.")]
    if not toks:
        return None
    parts = [f'"{t.replace(chr(34), "")}"*' for t in toks[:12]]
    return (" AND " if mode == "and" else " OR ").join(parts)


class SearchIndex:
    def __init__(self, db: Database, embedder: Embedder):
        self.db, self.emb = db, embedder
        self._cache = None  # (version, ids, matrix, meta)
        self._lock = threading.Lock()

    # ---------------------------------------------------------------- write side
    def remove_document(self, document_id: int):
        self.db.x("DELETE FROM fts WHERE document_id=?", (document_id,))
        self.db.x("DELETE FROM chunks WHERE document_id=?", (document_id,))
        self.db.bump_search_version()

    def add(self, entity: str, entity_id: int, document_id: int, title: str, body: str, embed_text: str | None = None):
        body = body[:MAX_BODY]
        self.db.x("INSERT INTO fts(title, body, entity, entity_id, document_id) VALUES(?,?,?,?,?)",
                  (title, body, entity, entity_id, document_id))
        # the vector represents what the record IS (short, dense); the full text is covered by BM25
        vec = self.emb.embed([embed_text if embed_text is not None else f"{title}\n{body[:1500]}"])[0].astype(np.float32)
        self.db.x("INSERT INTO chunks(entity, entity_id, document_id, text, vec) VALUES(?,?,?,?,?)",
                  (entity, entity_id, document_id, (title + "\n" + body)[:500], vec.tobytes()))
        self.db.bump_search_version()

    def reindex_invoice(self, invoice_id: int):
        inv = self.db.one("SELECT * FROM invoices WHERE id=?", (invoice_id,))
        self.db.x("DELETE FROM fts WHERE entity='invoice' AND entity_id=?", (invoice_id,))
        self.db.x("DELETE FROM chunks WHERE entity='invoice' AND entity_id=?", (invoice_id,))
        items = self.db.q("SELECT description FROM line_items WHERE invoice_id=? ORDER BY position", (invoice_id,))
        pages = self.db.q("SELECT text FROM pages WHERE document_id=? AND page_no BETWEEN ? AND ? ORDER BY page_no",
                          (inv["document_id"], inv["page_start"] or 1, inv["page_end"] or 1))
        title = " ".join(x for x in [inv["invoice_number"], inv["supplier_name"], inv["customer_name"]] if x)
        body = " ".join(i["description"] or "" for i in items) + "\n" + "\n".join(p["text"] for p in pages)
        descs = " ; ".join(i["description"] for i in items if i["description"])[:1500]
        self.add("invoice", invoice_id, inv["document_id"], title or f"invoice {invoice_id}", body,
                 embed_text=f"{title} . {descs}")

    # ---------------------------------------------------------------- read side
    def keyword(self, q: str, limit=200) -> list[tuple[str, int, float, str]]:
        """-> [(entity, entity_id, score, snippet)] best first."""
        for mode in ("and", "or"):
            fq = _fts_query(q, mode)
            if not fq:
                return []
            rows = self.db.q(
                "SELECT entity, entity_id, bm25(fts, 5.0, 1.0) AS s, snippet(fts, 1, '[[', ']]', ' … ', 14) AS snip "
                "FROM fts WHERE fts MATCH ? ORDER BY s LIMIT ?", (fq, limit))
            if rows:
                return [(r["entity"], r["entity_id"], -r["s"], r["snip"]) for r in rows]
        return []

    def _matrix(self):
        v = self.db.search_version()
        with self._lock:
            if self._cache and self._cache[0] == v:
                return self._cache
            rows = self.db.q("SELECT entity, entity_id, vec FROM chunks")
            dim = self.emb.dim
            if rows:
                m = np.vstack([np.frombuffer(r["vec"], dtype=np.float32) for r in rows])
            else:
                m = np.zeros((0, dim), np.float32)
            self._cache = (v, [(r["entity"], r["entity_id"]) for r in rows], m)
            return self._cache

    def semantic(self, q: str, limit=200, min_score=0.08) -> list[tuple[str, int, float]]:
        _, ids, m = self._matrix()
        if not len(ids):
            return []
        qv = self.emb.embed([q])[0]
        if m.shape[1] != qv.shape[0]:
            return []
        sims = m @ qv
        order = np.argsort(-sims)[:limit]
        return [(ids[i][0], ids[i][1], float(sims[i])) for i in order if sims[i] >= min_score]

    def hybrid(self, q: str, limit=200, k=60):
        kw = self.keyword(q, limit)
        sm = self.semantic(q, limit)
        score: dict[tuple[str, int], float] = {}
        snip: dict[tuple[str, int], str] = {}
        for rank, (e, i, _, s) in enumerate(kw):
            score[(e, i)] = score.get((e, i), 0) + 1 / (k + rank + 1)
            snip[(e, i)] = s
        for rank, (e, i, _) in enumerate(sm):
            score[(e, i)] = score.get((e, i), 0) + 1 / (k + rank + 1)
        return sorted(((e, i, s, snip.get((e, i), "")) for (e, i), s in score.items()), key=lambda x: -x[2])
