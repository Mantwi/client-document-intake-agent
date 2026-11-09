"""Stage 1: document extraction and preprocessing.

Each page is triaged by comparing its embedded text layer against how much
visible "ink" the page carries. Pages whose content is not represented in the
text layer (scans, vector-drawn text, garbled form layouts) are OCR'd with
Tesseract and, where useful, rendered to an image for the vision model.
"""
from __future__ import annotations

import base64
import hashlib
import logging
import re
import sys
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import pymupdf as fitz

log = logging.getLogger(__name__)

OCR_DPI = 200
VISION_DPI = 110


@dataclass
class PageContent:
    number: int  # 1-based
    text_layer: str
    ocr_text: str = ""
    image_coverage: float = 0.0
    ink_ratio: float = 0.0
    method: str = "text"  # text | scan_text_layer | ocr | blank
    reasons: list[str] = field(default_factory=list)
    image_png_b64: str | None = None

    @property
    def is_scanned(self) -> bool:
        """Text on scanned pages (embedded OCR layer or our OCR) is OCR-derived and fallible."""
        return self.image_coverage >= 0.5

    @property
    def combined_text(self) -> str:
        parts = []
        if self.text_layer.strip():
            parts.append(self.text_layer.strip())
        if self.ocr_text.strip():
            parts.append("[OCR]\n" + self.ocr_text.strip())
        return "\n".join(parts)


@dataclass
class DocumentContent:
    path: Path
    sha256: str
    page_count: int
    pages: list[PageContent]

    def page(self, number: int) -> PageContent | None:
        if 1 <= number <= len(self.pages):
            return self.pages[number - 1]
        return None


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _image_coverage(page: fitz.Page) -> float:
    area = page.rect.width * page.rect.height or 1.0
    covered = 0.0
    for info in page.get_image_info():
        r = fitz.Rect(info["bbox"]) & page.rect
        if not r.is_empty:
            covered += r.width * r.height
    return min(1.0, covered / area)


def _ink_ratio(page: fitz.Page) -> float:
    pix = page.get_pixmap(dpi=36, colorspace=fitz.csGRAY)
    samples = pix.samples
    if not samples:
        return 0.0
    dark = sum(1 for b in samples if b < 160)
    return dark / len(samples)


def _garbled(text: str) -> bool:
    """Form layouts often extract as long run-together tokens."""
    tokens = re.findall(r"\S+", text)
    if len(tokens) < 20:
        return False
    long_tokens = sum(1 for t in tokens if len(t) >= 18)
    return long_tokens / len(tokens) > 0.12


def _render_png(page: fitz.Page, dpi: int) -> bytes:
    return page.get_pixmap(dpi=dpi).tobytes("png")


def normalize_ocr_text(text: str) -> str:
    """Remove platform-dependent artifacts from Tesseract output: CRLF/CR line endings, form feeds, trailing spaces."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x0c", "\n").split("\n")
    return "\n".join(line.rstrip() for line in lines).strip()


@lru_cache(maxsize=1)
def engine_info() -> dict:
    """Versions that affect extracted text and images; recorded with cached model responses for diagnostics."""
    info = {"platform": sys.platform, "pymupdf": str(getattr(fitz, "VersionBind", "unknown")), "tesseract": "unavailable"}
    try:
        import pytesseract  # type: ignore[import-untyped]

        info["tesseract"] = str(pytesseract.get_tesseract_version())
    except Exception as exc:  # pragma: no cover - optional dependency
        log.debug("tesseract version unavailable: %s", exc)
    return info


def ocr_png(png: bytes) -> str:
    try:
        import io

        import pytesseract  # type: ignore[import-untyped]
        from PIL import Image
    except ImportError:  # pragma: no cover - optional dependency
        log.warning("pytesseract/Pillow not installed; OCR skipped")
        return ""
    try:
        return normalize_ocr_text(pytesseract.image_to_string(Image.open(io.BytesIO(png))))
    except Exception as exc:  # tesseract binary missing or failed
        log.warning("OCR failed: %s", exc)
        return ""


def triage_page(text_chars: int, image_coverage: float, ink_ratio: float, garbled: bool) -> tuple[bool, bool, list[str]]:
    """Return (run_ocr, attach_image, reasons). Pure function for testability."""
    reasons: list[str] = []
    run_ocr = attach = False
    scanned = image_coverage >= 0.5
    if scanned:
        reasons.append(f"scanned page (images cover {image_coverage:.0%}); text is OCR-derived")
        if text_chars < 500:
            run_ocr = True
            attach = True
            reasons.append(f"sparse text layer ({text_chars} chars) on scan")
    if not scanned and ink_ratio > 0.01 and text_chars < 300:
        reasons.append(f"visible content (ink {ink_ratio:.1%}) not in text layer ({text_chars} chars)")
        run_ocr = True
    if garbled:
        reasons.append("text layer is run-together form text")
        run_ocr = True
        attach = True
    return run_ocr, attach, reasons


def extract_document(path: Path, max_images: int = 8) -> DocumentContent:
    path = Path(path)
    doc = fitz.open(path)
    if doc.needs_pass:
        raise ValueError(f"{path} is encrypted")
    pages: list[PageContent] = []
    images_used = 0
    for i in range(doc.page_count):
        page = doc.load_page(i)
        text = page.get_text("text") or ""
        stripped = re.sub(r"\s+", " ", text).strip()
        pc = PageContent(number=i + 1, text_layer=text, image_coverage=_image_coverage(page), ink_ratio=_ink_ratio(page))
        if len(stripped) < 20 and pc.ink_ratio < 0.002:
            pc.method = "blank"
            pages.append(pc)
            continue
        run_ocr, attach, reasons = triage_page(len(stripped), pc.image_coverage, pc.ink_ratio, _garbled(text))
        pc.reasons = reasons
        if run_ocr:
            pc.ocr_text = ocr_png(_render_png(page, OCR_DPI))
            pc.method = "ocr"
        elif pc.is_scanned:
            pc.method = "scan_text_layer"
            if len(pc.ocr_text.strip()) < 100 and pc.ink_ratio > 0.02:
                attach = True
                pc.reasons.append("OCR produced little text")
        if attach and images_used < max_images:
            pc.image_png_b64 = base64.b64encode(_render_png(page, VISION_DPI)).decode()
            images_used += 1
        pages.append(pc)
    content = DocumentContent(path=path, sha256=sha256_file(path), page_count=len(pages), pages=pages)
    doc.close()
    return content


def collect_pdfs(target: Path) -> list[Path]:
    target = Path(target)
    if target.is_dir():
        # Order by the case-sensitive POSIX relative path so every OS ingests a folder in the same order.
        return sorted((p for p in target.rglob("*") if p.is_file() and p.suffix.lower() == ".pdf"),
                      key=lambda p: p.relative_to(target).as_posix())
    if target.is_file() and target.suffix.lower() == ".pdf":
        return [target]
    raise FileNotFoundError(f"No PDF found at {target}")
