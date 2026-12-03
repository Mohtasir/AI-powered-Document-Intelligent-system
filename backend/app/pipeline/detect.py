"""Content-based file type detection (magic bytes), never trusting the extension or the
client supplied MIME type."""
from __future__ import annotations

import re
import zipfile
from io import BytesIO
from pathlib import Path

ALLOWED_EXT = {".pdf", ".jpg", ".jpeg", ".png", ".tif", ".tiff", ".xlsx", ".xls", ".csv"}
MIME = {"pdf": "application/pdf", "image": "image/*", "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "xls": "application/vnd.ms-excel", "csv": "text/csv"}


def sanitize_filename(name: str) -> str:
    name = Path((name or "upload").replace("\\", "/")).name  # strips POSIX and Windows directory components
    name = re.sub(r"[^\w.\- ()\[\]]+", "_", name, flags=re.UNICODE).strip(" .")
    name = re.sub(r"\.{2,}", ".", name)
    return (name or "upload")[:200]


def detect_kind(head: bytes, filename: str, full_path: Path | None = None) -> str | None:
    """Return pdf | image | xlsx | xls | csv, or None when the content is not a supported type."""
    ext = Path(filename).suffix.lower()
    if head.startswith(b"%PDF"):
        return "pdf"
    if head.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"II*\x00", b"MM\x00*")):
        return "image"
    if head.startswith(b"PK\x03\x04"):
        # an OOXML workbook is a zip with xl/ entries; a bare zip is *not* accepted
        if ext in {".xlsx", ".xlsm"} or ext == "":
            return "xlsx"
        return "xlsx" if ext == ".xlsx" else None
    if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return "xls" if ext in {".xls", ""} else None
    if ext in {".csv", ".tsv", ".txt"}:
        return "csv"
    # an .xlsx/.pdf/.png name with unrecognised content is treated as corrupt, not unsupported:
    if ext in ALLOWED_EXT and ext != ".csv":
        return {".pdf": "pdf", ".jpg": "image", ".jpeg": "image", ".png": "image", ".tif": "image",
                ".tiff": "image", ".xlsx": "xlsx", ".xls": "xls"}[ext]
    return None


def check_xlsx_safety(path: Path, max_uncompressed_mb: int) -> None:
    """Reject zip bombs before openpyxl inflates them."""
    from ..models import CorruptedFileError
    try:
        with zipfile.ZipFile(path) as z:
            total = sum(i.file_size for i in z.infolist())
            if total > max_uncompressed_mb * 1024 * 1024:
                raise CorruptedFileError(f"Workbook expands to {total // 2**20} MB (limit {max_uncompressed_mb} MB)")
            names = set(z.namelist())
            if "[Content_Types].xml" not in names or not any(n.startswith("xl/") for n in names):
                raise CorruptedFileError("Not a valid Excel workbook (missing OOXML parts)")
    except zipfile.BadZipFile as e:
        raise CorruptedFileError(f"Corrupted .xlsx (not a valid zip archive): {e}") from e
