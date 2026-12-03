"""Embedding backends.

``HashEmbedder`` (default) is fully offline: word + character-n-gram feature hashing with a
small invoice-domain synonym/stemming layer. It gives fuzzy, typo-tolerant, synonym-aware
*lexical-semantic* similarity. It is NOT a neural model - for true semantic recall set
DOCINTEL_EMBEDDING_BACKEND=http and point it at any OpenAI-compatible /embeddings endpoint
(same interface, no other code change)."""
from __future__ import annotations

import hashlib
import re
import unicodedata

import numpy as np

SYNONYMS = {
    "bill": "invoice", "billing": "invoice", "receipt": "invoice", "vendor": "supplier", "seller": "supplier",
    "provider": "supplier", "client": "customer", "buyer": "customer", "purchaser": "customer",
    "cost": "total", "amount": "total", "price": "total", "sum": "total", "vat": "tax", "gst": "tax",
    "levy": "tax", "payable": "total", "due": "total", "laptop": "computer", "notebook": "computer",
    "pc": "computer", "hosting": "cloud", "server": "cloud", "software": "license", "subscription": "license",
    "consulting": "consultancy", "consultant": "consultancy", "advisory": "consultancy",
    "transport": "delivery", "shipping": "delivery", "freight": "delivery", "courier": "delivery",
    "repair": "maintenance", "servicing": "maintenance", "training": "workshop", "course": "workshop",
    "stationery": "office", "paper": "office", "chair": "furniture", "desk": "furniture",
}


def _stem(w: str) -> str:
    for suf in ("ies", "ing", "ed", "es", "s"):
        if len(w) > 4 and w.endswith(suf):
            return w[: -len(suf)] + ("y" if suf == "ies" else "")
    return w


def tokenize(text: str) -> list[str]:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    toks = re.findall(r"[a-z0-9]+(?:[-/.][a-z0-9]+)*", text)
    out = []
    for t in toks:
        t = _stem(t)
        out.append(SYNONYMS.get(t, t))
    return out


class Embedder:
    dim: int

    def embed(self, texts: list[str]) -> np.ndarray:  # (n, dim) float32, L2-normalised
        raise NotImplementedError


class HashEmbedder(Embedder):
    def __init__(self, dim=1024):
        self.dim = dim

    def _h(self, s: str) -> int:
        return int.from_bytes(hashlib.blake2b(s.encode(), digest_size=8).digest(), "little")

    def embed_one(self, text: str) -> np.ndarray:
        v = np.zeros(self.dim, dtype=np.float32)
        toks = tokenize(text)
        counts: dict[str, int] = {}
        for t in toks:
            counts[t] = counts.get(t, 0) + 1
        for t, c in counts.items():
            w = 1.0 + np.log(c)
            h = self._h("w:" + t)
            v[h % self.dim] += w * (1 if (h >> 40) & 1 else -1) * 1.0
            if len(t) >= 4:  # char trigrams make it typo-tolerant ("consulting" ~ "consultng")
                p = f"^{t}$"
                for i in range(len(p) - 2):
                    g = self._h("c:" + p[i:i + 3])
                    v[g % self.dim] += 0.6 * w * (1 if (g >> 40) & 1 else -1)
        n = np.linalg.norm(v)
        return v / n if n else v

    def embed(self, texts):
        return np.vstack([self.embed_one(t) for t in texts]) if texts else np.zeros((0, self.dim), np.float32)


class HttpEmbedder(Embedder):
    """OpenAI-compatible embeddings endpoint (POST {url} {"model":..., "input":[...]})."""

    def __init__(self, url, model, api_key, dim):
        self.url, self.model, self.api_key, self.dim = url, model, api_key, dim

    def embed(self, texts):
        import requests
        r = requests.post(self.url, headers={"Authorization": f"Bearer {self.api_key}"},
                          json={"model": self.model, "input": texts}, timeout=60)
        r.raise_for_status()
        arr = np.array([d["embedding"] for d in r.json()["data"]], dtype=np.float32)
        self.dim = arr.shape[1]
        arr /= np.maximum(np.linalg.norm(arr, axis=1, keepdims=True), 1e-9)
        return arr


def make_embedder(cfg) -> Embedder:
    if cfg.embedding_backend == "http" and cfg.embedding_url:
        return HttpEmbedder(cfg.embedding_url, cfg.embedding_model, cfg.embedding_api_key, cfg.embedding_dim)
    return HashEmbedder(cfg.embedding_dim)
