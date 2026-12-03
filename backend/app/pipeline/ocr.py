"""Image pre-processing + Tesseract OCR with per-page quality estimation.

Pipeline per image:  EXIF-orient -> grayscale -> upscale to ~200+ DPI equivalent -> denoise
-> deskew -> adaptive threshold -> tesseract (psm 6, then a second psm 4 pass when the
first pass is weak) -> rebuild lines (keeping column gaps) -> mean word confidence."""
from __future__ import annotations

import os
import re
import statistics

import cv2
import numpy as np
import pytesseract
from PIL import Image, ImageOps

from ..config import Settings
from ..models import CorruptedFileError, TransientError

os.environ.setdefault("OMP_THREAD_LIMIT", "1")  # tesseract is run in parallel; avoid oversubscription


def _deskew(gray: np.ndarray) -> np.ndarray:
    inv = cv2.bitwise_not(gray)
    _, th = cv2.threshold(inv, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
    coords = cv2.findNonZero(th)
    if coords is None or len(coords) < 500:
        return gray
    # estimate with Hough on the text mask: robust against a few stray marks
    small = cv2.resize(th, None, fx=0.5, fy=0.5, interpolation=cv2.INTER_AREA) if th.shape[1] > 1600 else th
    lines = cv2.HoughLinesP(cv2.dilate(small, np.ones((1, 25), np.uint8)), 1, np.pi / 720, threshold=120,
                            minLineLength=small.shape[1] // 6, maxLineGap=10)
    angles = []
    if lines is not None:
        for x1, y1, x2, y2 in np.asarray(lines).reshape(-1, 4):
            a = np.degrees(np.arctan2(y2 - y1, x2 - x1))
            if abs(a) <= 12:
                angles.append(a)
    if len(angles) < 3:
        return gray
    angle = float(np.median(angles))
    if abs(angle) < 0.25:
        return gray
    h, w = gray.shape
    M = cv2.getRotationMatrix2D((w / 2, h / 2), angle, 1.0)
    return cv2.warpAffine(gray, M, (w, h), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)


def preprocess(img: Image.Image, variant: str = "adaptive") -> np.ndarray:
    img = ImageOps.exif_transpose(img).convert("L")
    gray = np.array(img)
    h, w = gray.shape
    longest = max(h, w)
    if longest < 2000:  # low-resolution capture: upscale
        f = min(2.5, 2200 / longest)
        gray = cv2.resize(gray, None, fx=f, fy=f, interpolation=cv2.INTER_CUBIC)
    gray = cv2.fastNlMeansDenoising(gray, None, h=12, templateWindowSize=5, searchWindowSize=15) \
        if variant == "adaptive" else cv2.medianBlur(gray, 3)
    gray = _deskew(gray)
    if variant == "adaptive":
        gray = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 41, 15)
    else:
        _, gray = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
    return gray


def _ocr_arr(arr: np.ndarray, lang: str, psm: int, timeout: int) -> tuple[str, float, int]:
    cfg = f"--oem 1 --psm {psm} -c preserve_interword_spaces=1"
    try:
        d = pytesseract.image_to_data(Image.fromarray(arr), lang=lang, config=cfg, timeout=timeout,
                                      output_type=pytesseract.Output.DICT)
    except RuntimeError as e:  # timeout
        raise TransientError(f"OCR timed out: {e}") from e
    except pytesseract.TesseractError as e:
        raise TransientError(f"Tesseract failed: {e}") from e
    lines: dict[tuple, list] = {}
    tops: dict[tuple, int] = {}
    confs = []
    for i, txt in enumerate(d["text"]):
        txt = (txt or "").strip()
        if not txt:
            continue
        if re.fullmatch(r"[.,:;'\u2019\u2018`|_/\\*~\"\u201c\u201d!?]+", txt):
            continue  # scanner speckle recognised as punctuation
        conf = float(d["conf"][i])
        if conf >= 0:
            confs.append(conf)
        key = (d["block_num"][i], d["par_num"][i], d["line_num"][i])
        lines.setdefault(key, []).append((d["left"][i], d["width"][i], d["height"][i], txt))
        tops[key] = min(tops.get(key, 10**9), d["top"][i])
    out_lines = []
    # merge tesseract "lines" that sit on the same visual row (different blocks = columns)
    rows: list[list] = []
    for key in sorted(lines, key=lambda k: tops[k]):
        words = lines[key]
        h = statistics.median(w[2] for w in words)
        if rows and abs(tops[key] - rows[-1][0]) <= h * 0.6:
            rows[-1][1].extend(words)
        else:
            rows.append([tops[key], list(words)])
    for _, words in rows:
        words.sort()
        unit = max(statistics.median(w[2] for w in words) * 0.9, 8)
        s = words[0][3]
        for prev, cur in zip(words, words[1:]):
            gap = cur[0] - (prev[0] + prev[1])
            s += ("   " if gap > unit * 2.2 else " ") + cur[3]
        out_lines.append(s)
    mean = sum(confs) / len(confs) if confs else 0.0
    return "\n".join(out_lines), mean, len(confs)


def ocr_image(img: Image.Image, cfg: Settings) -> tuple[str, float]:
    """OCR one PIL image. Returns (text, mean word confidence 0..100)."""
    if img.width * img.height > cfg.max_image_pixels:
        raise CorruptedFileError(f"Image too large: {img.width}x{img.height} px (limit {cfg.max_image_pixels} px)")
    best = ("", 0.0, 0)
    for variant, psm in (("adaptive", 6), ("otsu", 4)):
        arr = preprocess(img, variant)
        text, conf, n = _ocr_arr(arr, cfg.ocr_lang, psm, cfg.ocr_timeout_s)
        # prefer the pass with more recognised words weighted by confidence
        if n * conf > best[2] * best[1]:
            best = (text, conf, n)
        if conf >= 82 and n >= 15:
            break
    return best[0], best[1]


def open_image(path) -> list[Image.Image]:
    """All frames of an image file (multi-page TIFF supported)."""
    from ..models import CorruptedFileError
    try:
        Image.MAX_IMAGE_PIXELS = None  # we enforce our own limit below, before decoding pixel data
        im = Image.open(path)
        im.verify()  # cheap integrity check of headers/streams
        im = Image.open(path)
        frames = []
        n = getattr(im, "n_frames", 1)
        for i in range(n):
            im.seek(i)
            if im.width * im.height > 120_000_000:
                raise CorruptedFileError("Image dimensions exceed the safety limit")
            frames.append(im.copy())
        return frames
    except CorruptedFileError:
        raise
    except Exception as e:
        msg = re.sub(r"'[^']*'", "'<file>'", str(e))  # never leak server-side storage paths to API users
        raise CorruptedFileError(f"Cannot decode image: {msg}") from e
