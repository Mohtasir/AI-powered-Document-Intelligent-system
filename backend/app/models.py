"""Plain data containers shared by the pipeline stages."""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any


class DocIntelError(Exception):
    """Base class. ``retryable`` tells the job queue whether another attempt can help."""
    retryable = False


class CorruptedFileError(DocIntelError):
    retryable = False


class UnsupportedFileError(DocIntelError):
    retryable = False


class TransientError(DocIntelError):
    retryable = True


@dataclass
class PageText:
    page_no: int
    text: str
    method: str  # text | ocr | sheet | failed
    ocr_confidence: float | None = None
    error: str | None = None


@dataclass
class FieldValue:
    value: Any = None
    confidence: float = 0.0
    evidence: str | None = None  # the source snippet the value was read from
    source: str = "rules"  # rules | llm | sheet | manual

    def to_json(self):
        v = self.value
        if isinstance(v, Decimal):
            v = float(v)
        return {"value": v, "confidence": round(self.confidence, 3),
                "evidence": self.evidence, "source": self.source}


@dataclass
class LineItem:
    description: str | None = None
    quantity: Decimal | None = None
    unit_price: Decimal | None = None
    amount: Decimal | None = None
    confidence: float = 0.8


@dataclass
class ExtractedInvoice:
    fields: dict[str, FieldValue] = field(default_factory=dict)
    line_items: list[LineItem] = field(default_factory=list)
    page_start: int | None = None
    page_end: int | None = None
    source_ref: str | None = None  # e.g. "Sheet1!rows 2-9"
    method: str = "rules"
    notes: list[str] = field(default_factory=list)
    text: str = ""  # source text for search / evidence
    ocr_confidence: float | None = None

    def value(self, name):
        fv = self.fields.get(name)
        return fv.value if fv else None

    def conf(self, name):
        fv = self.fields.get(name)
        return fv.confidence if fv and fv.value is not None else 0.0


@dataclass
class ProcessedDocument:
    kind: str
    pages: list[PageText] = field(default_factory=list)
    invoices: list[ExtractedInvoice] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
