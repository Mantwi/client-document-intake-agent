from __future__ import annotations

import hashlib
from pathlib import Path

from intake.pdf_extract import DocumentContent, PageContent
from intake.schemas import Extraction


def make_doc(name: str, pages: list[str], scanned: set[int] = frozenset()) -> DocumentContent:
    pcs = []
    for i, text in enumerate(pages, start=1):
        pcs.append(PageContent(number=i, text_layer=text, image_coverage=1.0 if i in scanned else 0.0,
                               method="scan_text_layer" if i in scanned else "text"))
    sha = hashlib.sha256((name + "".join(pages)).encode()).hexdigest()
    return DocumentContent(path=Path(name), sha256=sha, page_count=len(pcs), pages=pcs)


def ev(page: int, quote: str) -> list[dict]:
    return [{"page": page, "quote": quote}]


def extraction(doc_type="account_statement", parties=(), accounts=(), relationships=(), issues=()) -> Extraction:
    return Extraction.model_validate({
        "document": {"document_type": doc_type, "title": "t", "summary": "s"},
        "parties": list(parties), "accounts": list(accounts), "relationships": list(relationships), "issues": list(issues),
    })


def person(ref, name, quote, page=1, **kw):
    return {"ref": ref, "kind": "person", "name": name, "evidence": ev(page, quote), **kw}


def rel(s, p, o, quote, page=1, **kw):
    return {"subject_ref": s, "predicate": p, "object_ref": o, "basis": kw.pop("basis", "explicit"),
            "evidence": ev(page, quote), **kw}
