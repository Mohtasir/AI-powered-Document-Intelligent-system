"""Central configuration. Everything is overridable through environment variables
(prefix ``DOCINTEL_``) so the same code runs in dev, tests and production."""
from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from decimal import Decimal
from pathlib import Path


def _env(name: str, default):
    raw = os.environ.get(f"DOCINTEL_{name}")
    if raw is None or raw == "":
        return default
    if isinstance(default, bool):
        return raw.strip().lower() in {"1", "true", "yes", "on"}
    if isinstance(default, int):
        return int(raw)
    if isinstance(default, float):
        return float(raw)
    return raw


@dataclass(frozen=True)
class Settings:
    data_dir: Path = Path("data")
    # --- limits / security -------------------------------------------------
    max_upload_mb: int = 100
    max_files_per_request: int = 50
    max_pdf_pages: int = 3000
    max_image_pixels: int = 60_000_000
    max_tiff_frames: int = 200
    max_sheet_rows: int = 200_000
    max_xlsx_uncompressed_mb: int = 500
    api_key: str | None = None
    rate_limit_per_min: int = 600
    cors_origins: str = ""  # comma separated; empty = same-origin only
    # --- processing ----------------------------------------------------------
    worker_threads: int = 2
    ocr_threads: int = 2
    ocr_dpi: int = 200
    ocr_lang: str = "eng"
    ocr_timeout_s: int = 90
    ocr_low_confidence: float = 60.0
    min_text_chars_per_page: int = 25
    job_max_attempts: int = 3
    job_backoff_base_s: float = 2.0
    job_stale_after_s: int = 900
    # --- extraction ----------------------------------------------------------
    extraction_mode: str = "hybrid"  # rules | hybrid | llm
    llm_api_key: str | None = None
    llm_base_url: str = "https://api.anthropic.com"
    llm_model: str = "claude-sonnet-5-5"
    llm_timeout_s: int = 60
    llm_max_chars: int = 24000
    review_conf_threshold: float = 0.75
    date_order: str = "DMY"  # how to read 03/04/2026 when it is ambiguous
    # --- validation -----------------------------------------------------------
    amount_tolerance: Decimal = Decimal("0.02")
    # --- search ---------------------------------------------------------------
    embedding_backend: str = "hash"  # hash | http
    embedding_url: str | None = None
    embedding_model: str | None = None
    embedding_api_key: str | None = None
    embedding_dim: int = 1024

    @property
    def db_path(self) -> Path:
        return self.data_dir / "docintel.sqlite3"

    @property
    def upload_dir(self) -> Path:
        return self.data_dir / "uploads"

    @classmethod
    def from_env(cls, **overrides) -> "Settings":
        base = cls()
        vals = {}
        for f in base.__dataclass_fields__.values():  # type: ignore[attr-defined]
            if f.name == "data_dir":
                vals[f.name] = Path(_env("DATA_DIR", str(base.data_dir)))
            elif f.name == "amount_tolerance":
                vals[f.name] = Decimal(str(_env("AMOUNT_TOLERANCE", str(base.amount_tolerance))))
            elif f.name == "llm_api_key":
                vals[f.name] = os.environ.get("ANTHROPIC_API_KEY") or _env("LLM_API_KEY", None)
            elif f.name in {"api_key", "embedding_url", "embedding_model", "embedding_api_key"}:
                vals[f.name] = _env(f.name.upper(), None)
            else:
                vals[f.name] = _env(f.name.upper(), getattr(base, f.name))
        vals.update(overrides)
        s = cls(**vals)
        return s

    def with_(self, **kw) -> "Settings":
        return replace(self, **kw)


REQUIRED_FIELDS = ("invoice_number", "invoice_date", "supplier_name", "total")
RECOMMENDED_FIELDS = ("customer_name", "currency", "subtotal")
CORE_FIELDS = ("invoice_number", "invoice_date", "supplier_name", "customer_name",
               "subtotal", "tax", "total", "currency")
EXTRA_FIELDS = ("discount", "shipping", "tax_rate")
AMOUNT_FIELDS = ("subtotal", "tax", "total", "discount", "shipping")
