"""Cross-platform behaviour of the model-response cache."""
import json
import os

import pytest

from intake import pdf_extract
from intake.llm import CacheContext, ExtractionClient, ModelError, digest
from intake.pdf_extract import collect_pdfs, normalize_ocr_text
from intake.state import HouseholdState, load_state, save_state

VALID = {"document": {"document_type": "other", "title": "x", "summary": "y"}}


def reply(content):
    return {"choices": [{"message": {"content": content}, "finish_reason": "stop"}], "usage": {"cost": 0.001}}


class Fake:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []

    def __call__(self, payload):
        self.calls.append(payload)
        return self.responses.pop(0)


def msgs(text="page text", ocr="ocr text\n", png="iVBORw0KGgoAAA"):
    """A request as built for one document; text/OCR/image vary across platforms and library versions."""
    return [{"role": "system", "content": "sys"},
            {"role": "user", "content": [{"type": "text", "text": f"--- Page 1 ---\n{text}\nOCR:\n{ocr}"},
                                         {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{png}"}}]}]


def ctx(doc="a" * 64, **kw):
    return CacheContext(doc_sha256=doc, pass_name=kw.pop("pass_name", "extract"), prompt_digest=kw.pop("prompt", "p1"), **kw)


def offline(tmp_path, model="m"):
    return ExtractionClient(model, None, tmp_path, offline=True)


@pytest.fixture
def cached(tmp_path):
    fake = Fake(reply(json.dumps(VALID)))
    r = ExtractionClient("m", None, tmp_path, transport=fake).extract(msgs(), ctx(environment={"platform": "linux"}))
    assert not r.cached and len(fake.calls) == 1
    return r


def test_live_response_is_stored_with_identity_and_input_digest(tmp_path, cached):
    entry = json.loads((tmp_path / f"{cached.cache_key}.json").read_text(encoding="utf-8"))
    ident = entry["identity"]
    assert ident["doc_sha256"] == "a" * 64 and ident["pass"] == "extract" and ident["model"] == "m"
    assert ident["prompt"] == "p1" and ident["schema"] and ident["input_digest"]
    assert ident["environment"] == {"platform": "linux"}
    assert entry["model"] == "m"


def test_platform_dependent_inputs_reuse_cache(tmp_path, cached):
    # Different PNG bytes (PyMuPDF version), CRLF/form-feed OCR (Windows Tesseract) and an OCR misread.
    r = offline(tmp_path).extract(msgs(ocr="ocr  texl\r\n\x0c", png="iVBORw0KGgoBBB"), ctx())
    assert r.cached and r.cache_key == cached.cache_key
    assert r.inputs_match_cache is False
    assert r.extraction.document.title == "x"


def test_identical_inputs_report_exact_match(tmp_path, cached):
    r = offline(tmp_path).extract(msgs(), ctx())
    assert r.cached and r.inputs_match_cache


@pytest.mark.parametrize("change", [
    {"doc": "b" * 64},                     # a different document
    {"prompt": "p2"},                       # prompt version changed
    {"pass_name": "recovery"},              # a different extraction pass
    {"lineage": ["c" * 64]},                # different previously ingested documents (state context)
    {"parent_key": "x"},
])
def test_incompatible_context_misses(tmp_path, cached, change):
    with pytest.raises(ModelError, match="No cached response"):
        offline(tmp_path).extract(msgs(), ctx(**change))


def test_different_model_misses(tmp_path, cached):
    with pytest.raises(ModelError):
        offline(tmp_path, model="other").extract(msgs(), ctx())


def test_entry_with_mismatched_recorded_identity_is_rejected(tmp_path, cached):
    """A response renamed/copied under another document's key must not replay."""
    other = ctx(doc="b" * 64)
    key = digest(ExtractionClient("m", None, tmp_path)._identity(other))[:32]
    (tmp_path / f"{key}.json").write_bytes((tmp_path / f"{cached.cache_key}.json").read_bytes())
    with pytest.raises(ModelError):
        offline(tmp_path).extract(msgs(), other)


def test_schema_change_invalidates_entry(tmp_path, cached, monkeypatch):
    monkeypatch.setattr("intake.llm.schema_digest", lambda: "different-schema")
    with pytest.raises(ModelError):
        offline(tmp_path).extract(msgs(), ctx())


def test_entry_failing_current_schema_is_rejected(tmp_path, cached):
    path = tmp_path / f"{cached.cache_key}.json"
    entry = json.loads(path.read_text(encoding="utf-8"))
    entry["extraction"] = {"document": {"document_type": "not-a-type"}}
    path.write_text(json.dumps(entry), encoding="utf-8")
    with pytest.raises(ModelError):
        offline(tmp_path).extract(msgs(), ctx())


def test_malformed_entry_is_ignored_and_replaced_live(tmp_path, cached):
    (tmp_path / f"{cached.cache_key}.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(ModelError):
        offline(tmp_path).extract(msgs(), ctx())
    fake = Fake(reply(json.dumps(VALID)))
    r = ExtractionClient("m", None, tmp_path, transport=fake).extract(msgs(), ctx())
    assert not r.cached and len(fake.calls) == 1
    assert offline(tmp_path).extract(msgs(), ctx()).cached


def test_legacy_exact_input_entry_is_upgraded(tmp_path):
    fake = Fake(reply(json.dumps(VALID)))
    legacy = ExtractionClient("m", None, tmp_path, transport=fake).extract(msgs())  # format-1: keyed on the request
    r = offline(tmp_path).extract(msgs(), ctx())
    assert r.cached and r.inputs_match_cache and r.cache_key != legacy.cache_key
    upgraded = json.loads((tmp_path / f"{r.cache_key}.json").read_text(encoding="utf-8"))
    assert upgraded["identity"]["doc_sha256"] == "a" * 64
    # A legacy entry is only usable for the exact same request.
    with pytest.raises(ModelError):
        offline(tmp_path).extract(msgs(text="other"), ctx(doc="b" * 64))


def test_cache_files_are_utf8_with_lf(tmp_path):
    data = dict(VALID, document=dict(VALID["document"], title="Zoë – €"))
    r = ExtractionClient("m", None, tmp_path, transport=Fake(reply(json.dumps(data)))).extract(msgs(), ctx())
    raw = (tmp_path / f"{r.cache_key}.json").read_bytes()
    assert b"\r\n" not in raw
    assert json.loads(raw.decode("utf-8"))["extraction"]["document"]["title"] == "Zoë – €"


def test_state_file_is_utf8_with_lf(tmp_path):
    s = HouseholdState()
    s.derived = {"note": "Zoë Smith – Household"}
    save_state(s, tmp_path / "state.json")
    raw = (tmp_path / "state.json").read_bytes()
    assert b"\r\n" not in raw
    assert load_state(tmp_path / "state.json").derived == s.derived


def test_normalize_ocr_text_removes_platform_artifacts():
    assert normalize_ocr_text("A  \r\nB\rC \x0c") == normalize_ocr_text("A\nB\nC\n") == "A\nB\nC"


def test_collect_pdfs_order_is_platform_independent(tmp_path):
    for rel in ["b/x.pdf", "a/Z.PDF", "a/y.pdf", "B/w.pdf"]:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_bytes(b"%PDF")
    got = [p.relative_to(tmp_path).as_posix() for p in collect_pdfs(tmp_path)]
    assert got == sorted(got)
    assert got[:2] == ["B/w.pdf", "a/Z.PDF"] or os.path.normcase("B") == "b"


def test_engine_info_is_recorded_not_keyed():
    info = pdf_extract.engine_info()
    assert {"platform", "pymupdf", "tesseract"} <= info.keys()
