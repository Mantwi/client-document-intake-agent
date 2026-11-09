"""Integration test over all eight real PDFs.

Replays the committed model responses in llm_cache/ (offline, deterministic, no API key needed).
Set INTAKE_LIVE=1 with OPENROUTER_API_KEY to exercise the live model instead.
"""
import os
from pathlib import Path

import pytest

from intake.config import Settings
from intake.pipeline import IngestPipeline
from intake.state import dump_state, load_state

ROOT = Path(__file__).resolve().parents[1]
CACHE = Path(os.environ.get("INTAKE_TEST_CACHE", ROOT / "llm_cache"))
pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def states(tmp_path_factory):
    live = os.environ.get("INTAKE_LIVE") == "1"
    if not live and not any(CACHE.glob("*.json")):
        pytest.skip("no cached model responses")
    tmp = tmp_path_factory.mktemp("run")
    s = Settings(state_path=tmp / "state.json", log_dir=tmp / "logs", cache_dir=CACHE if not live else tmp / "cache",
                 offline=not live)
    out = []
    for b in (1, 2, 3):
        results = IngestPipeline(s).ingest(ROOT / "documents" / f"batch_{b}")
        assert all(r.status == "ingested" for r in results), [(r.path, r.error) for r in results]
        out.append(load_state(s.state_path))
    again = IngestPipeline(s).ingest(ROOT / "documents")
    out.append((again, load_state(s.state_path)))
    return out


def by_name(state, kind, fragment):
    return [e for e in state.entities.values() if e.kind == kind and fragment.lower() in e.display_name.lower()]


def test_accumulates_across_batches_with_stable_ids(states):
    s1, s2, s3, _ = states
    assert (len(s1.documents), len(s2.documents), len(s3.documents)) == (2, 6, 8)
    assert set(s1.entities) <= set(s2.entities) <= set(s3.entities)
    assert set(s2.accounts) <= set(s3.accounts)


def test_reingesting_everything_changes_nothing(states):
    s3 = states[2]
    results, after = states[3]
    assert all(r.status == "skipped_duplicate" for r in results) and len(results) == 8
    assert after.model_dump() == s3.model_dump()


def test_people_not_duplicated(states):
    s3 = states[2]
    people = [e for e in s3.entities.values() if e.kind == "person"]
    keys = [e.display_name.lower().replace(".", "") for e in people]
    assert len(keys) == len(set(keys))
    assert len(by_name(s3, "person", "john d")) == 1
    john = by_name(s3, "person", "john d")[0]
    docs = {s.doc_id for s in john.sources} | {src.doc_id for r in s3.relationships.values()
                                               if john.id in (r.subject_id, r.object_id) for src in r.sources}
    assert len(docs) >= 5  # same person across trust, 1040, RJ, UBS, Computershare


def test_trust_roles_and_date_conflict(states):
    s3 = states[2]
    trust = next(e for e in s3.entities.values() if e.kind == "trust")
    rels = [r for r in s3.relationships.values() if r.object_id == trust.id]
    grantors = {s3.label(r.subject_id) for r in rels if r.predicate == "grantor_of"}
    trustees = {s3.label(r.subject_id) for r in rels if r.predicate == "trustee_of"}
    successors = [r for r in rels if r.predicate == "successor_trustee_of"]
    assert any("Jordan" in t for t in trustees) and not any("Jordan" in g for g in grantors)
    assert not (grantors & trustees)
    assert successors and all(r.standing == "contingent" for r in successors)
    assert len({c.normalized for c in trust.attributes["trust_date"]}) >= 2
    assert any(c.subject_id == trust.id and c.field == "trust_date" for c in s3.conflicts.values())
    for rows in s3.derived["authority_by_account"].values():
        for row in rows:
            assert row["institution_verified"] is False
            if row["capacity"] == "successor trustee":
                assert row["level"].startswith("none")


def test_roth_beneficiaries_are_not_owners(states):
    s3 = states[2]
    roth = next(a for a in s3.accounts.values() if a.account_type == "roth_ira")
    rels = [r for r in s3.relationships.values() if r.object_id == roth.id]
    owners = {r.subject_id for r in rels if r.predicate in ("owner_of", "joint_owner_of")}
    benes = {r.subject_id for r in rels if "beneficiary" in r.predicate}
    assert len(owners) == 1 and benes and not (owners & benes)
    primary = [r for r in rels if r.predicate == "primary_beneficiary_of"]
    contingent = [r for r in rels if r.predicate == "contingent_beneficiary_of"]
    assert primary and contingent
    assert abs(sum(r.share_percent or 0 for r in contingent) - 100) < 0.1


def test_company_ownership_not_inferred(states):
    s3 = states[2]
    company = by_name(s3, "company", "investment")[0]
    assert not [r for r in s3.relationships.values() if r.object_id == company.id]
    assert any(company.id in q.related_ids and q.status == "open" and q.kind == "missing_information"
               for q in s3.questions.values())


def test_custodians_and_identifiers_preserved(states):
    s3 = states[2]
    insts = {s3.entities[a.institution_id].display_name.split()[0].lower() for a in s3.accounts.values()}
    assert {"goldman", "raymond", "ubs", "computershare"} <= insts
    numbers = {a.account_number for a in s3.accounts.values()} | {n.value for a in s3.accounts.values() for n in a.number_aliases}
    for expected in ("000L0001", "12345678", "C0000333222", "1T 19511 39", "2T 00222 39"):
        assert expected in numbers


def test_ubs_consolidated_not_double_counted(states):
    s3 = states[2]
    ubs = [a for a in s3.accounts.values() if s3.entities[a.institution_id].display_name.upper().startswith("UBS")]
    parents = [a for a in ubs if any(c.parent_id == a.id for c in ubs)]
    assert len(parents) == 1
    children = [a for a in ubs if a.parent_id == parents[0].id]
    values = {a.account_number: [b.value for b in a.balances if b.kind == "statement_valuation"] for a in children}
    # every listed underlying account is a real record, including the zero-balance one
    assert values == {"1T 19511 39": [1298117.42], "2T 00222 39": [653290.72], "3T 19333 39": [0.0]}
    assert abs(sum(v[0] for v in values.values()) - parents[0].balances[0].value) < 0.01
    rows = {r["account_id"]: r for r in s3.derived["balances"]["accounts"]}
    assert rows[parents[0].id]["counted_in_total"] is False
    assert all(rows[c.id]["counted_in_total"] for c in children)
    leaf_total = sum(r["value"] or 0 for r in rows.values() if r["counted_in_total"])
    assert abs(leaf_total - s3.derived["balances"]["sum_of_leaf_accounts"]) < 0.01


def test_every_relationship_has_page_evidence(states):
    s3 = states[2]
    for r in s3.relationships.values():
        assert r.sources and all(src.doc_id in s3.documents for src in r.sources)
        assert any(src.page for src in r.sources)


def _ubs_doc(s):
    return next(d for d in s.documents.values() if "UBS" in d.file_name)


def test_ubs_statement_ids_are_not_accounts(states):
    s3 = states[2]
    doc = _ubs_doc(s3)
    port = next(a for a in s3.accounts.values() if a.is_aggregate and any(c.parent_id == a.id for c in s3.accounts.values())
                and s3.entities[a.institution_id].display_name.upper().startswith("UBS"))
    assert port.account_number is None and port.id.startswith("portfolio:")
    assert any(i.startswith("CNP") for i in doc.statement_identifiers)
    all_numbers = [n for a in s3.accounts.values() for n in [a.account_number or ""] + [x.value for x in a.number_aliases]]
    assert not any(n.startswith("CNP") for n in all_numbers)


def test_conflicting_ubs_number_is_unresolved_not_merged(states):
    s3 = states[2]
    one_t = next(a for a in s3.accounts.values() if a.account_number == "1T 19511 39")
    assert "4T 19521 39" not in [x.value for x in one_t.number_aliases]
    assert not any(a.account_number == "4T 19521 39" for a in s3.accounts.values())
    assert any(u["value"] == "4T 19521 39" for u in _ubs_doc(s3).unresolved_identifiers)
    assert any("4T 19521 39" in q.question and q.status == "open" for q in s3.questions.values())


def test_trust_initial_funding_is_not_a_balance(states):
    s3 = states[2]
    agreement = next(d.id for d in s3.documents.values() if d.document_type == "trust_agreement")
    from_agreement = [b for a in s3.accounts.values() for b in a.balances if b.source.doc_id == agreement]
    assert from_agreement and all(b.kind == "initial_funding" for b in from_agreement)
    rows = s3.derived["balances"]["accounts"]
    assert not any(r["value"] == b.value for r in rows for b in from_agreement)


def test_totals_separate_unresolved_entity_assets(states):
    s3 = states[2]
    bal = s3.derived["balances"]
    by = bal["by_attribution"]
    company = by_name(s3, "company", "investment")[0]
    company_accts = {r.object_id for r in s3.relationships.values() if r.subject_id == company.id and r.predicate == "owner_of"}
    assert company_accts and company_accts <= set(by["entity_owned_ownership_unresolved"]["accounts"])
    household = [b for k, b in by.items() if k.startswith("household_persons")]
    assert not any(company_accts & set(b["accounts"]) for b in household)
    assert abs(sum(b["total"] for b in by.values()) - bal["sum_of_leaf_accounts"]) < 0.01
    assert all(b["as_of_dates"] for b in by.values())


@pytest.fixture(scope="module")
def windows_like(tmp_path_factory, states):
    """Replay the committed cache with extraction inputs that differ the way they do on another OS: Tesseract
    output with CRLF line endings, trailing spaces and form feeds, and PNG renders with different bytes for the same
    pixels (as produced by other PyMuPDF/zlib builds)."""
    if os.environ.get("INTAKE_LIVE") == "1":
        pytest.skip("cache portability is an offline check")
    import io

    import pytesseract
    from PIL import Image

    from intake import pdf_extract

    real_render, real_ocr = pdf_extract._render_png, pytesseract.image_to_string

    def render(page, dpi):
        buf = io.BytesIO()
        Image.open(io.BytesIO(real_render(page, dpi))).save(buf, format="PNG", compress_level=1)
        return buf.getvalue()

    def ocr(img, *a, **k):
        return real_ocr(img, *a, **k).replace("\n", "  \r\n") + "\x0c"

    tmp = tmp_path_factory.mktemp("windows_like")
    s = Settings(state_path=tmp / "state.json", log_dir=tmp / "logs", cache_dir=CACHE, offline=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(pdf_extract, "_render_png", render)
        mp.setattr(pytesseract, "image_to_string", ocr)
        for b in (1, 2, 3):
            results = IngestPipeline(s).ingest(ROOT / "documents" / f"batch_{b}")
            assert all(r.status == "ingested" for r in results), [(r.path, r.error) for r in results]
    return tmp


def test_cache_replays_with_platform_dependent_extraction(states, windows_like):
    assert (windows_like / "state.json").read_text(encoding="utf-8") == dump_state(states[2])
    log = (windows_like / "logs" / "ingest_log.jsonl").read_text(encoding="utf-8")
    assert "generated from different extracted text/OCR/images" in log


def test_trustee_has_no_unsupported_effective_date(states):
    s3 = states[2]
    trustee = [r for r in s3.relationships.values() if r.predicate == "trustee_of" and "Jordan" in s3.label(r.subject_id)]
    assert len(trustee) == 1 and trustee[0].certainty == "confirmed"
    trust = s3.entities[trustee[0].object_id]
    trust_dates = {c.normalized for c in trust.attributes["trust_date"]}
    assert {"2019-04-12", "2014-12-19"} <= trust_dates
    assert trustee[0].effective_date not in trust_dates
    assert any(c.field == "trust_date" for c in s3.conflicts.values())
