from pathlib import Path

import pytest

from intake.pdf_extract import collect_pdfs, extract_document, triage_page

DOCS = Path(__file__).resolve().parents[1] / "documents"


def test_triage_rules():
    assert triage_page(4000, 0.0, 0.05, False) == (False, False, [])
    run, attach, _ = triage_page(60, 1.0, 0.1, False)
    assert run and attach  # sparse scan -> OCR + image
    run, attach, _ = triage_page(90, 0.0, 0.05, False)
    assert run and not attach  # vector-drawn text -> OCR
    run, attach, _ = triage_page(1500, 1.0, 0.1, False)
    assert not run and not attach  # scan with rich OCR layer is used as-is (flagged OCR-derived)


def test_collect_pdfs_finds_all_eight():
    assert len(collect_pdfs(DOCS)) == 8
    assert [p.parent.name for p in collect_pdfs(DOCS / "batch_1")] == ["batch_1", "batch_1"]
    with pytest.raises(FileNotFoundError):
        collect_pdfs(DOCS / "missing.pdf")


def test_scanned_page_gets_ocr_and_image():
    doc = extract_document(DOCS / "batch_3" / "ComputerShare - Exxon.pdf")
    p1 = doc.page(1)
    assert p1.is_scanned and p1.image_png_b64
    assert len(p1.text_layer.strip()) < 100
    assert "1,501" in p1.ocr_text or "1501" in p1.ocr_text  # share balance only exists in the image


def test_text_pdf_needs_no_ocr():
    doc = extract_document(DOCS / "batch_1" / "Smith_Children_Irrevocable_Trust_Agreement.pdf")
    assert doc.page_count == 12
    assert all(p.method in ("text", "blank") for p in doc.pages)
    assert "Jordan A. Smith" in doc.page(1).text_layer
