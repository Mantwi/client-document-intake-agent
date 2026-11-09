"""End-to-end CLI behaviour with a stubbed model (no network)."""
import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from intake import pipeline
from intake.cli import cli
from intake.llm import LLMResult, ModelError
from intake.schemas import Extraction

DOC = Path(__file__).resolve().parents[1] / "documents" / "batch_2" / "RJ John Smith Roth x0832.pdf"


class StubClient:
    calls = 0
    fail = False

    def __init__(self, *a, **k):
        pass

    def extract(self, messages, context=None):
        StubClient.calls += 1
        if StubClient.fail:
            raise ModelError("simulated outage")
        x = Extraction.model_validate({
            "document": {"document_type": "retirement_account_statement", "title": "Roth", "summary": "s"},
            "parties": [{"ref": "P1", "kind": "person", "name": "JOHN D SMITH III",
                         "evidence": [{"page": 1, "quote": "JOHN D SMITH III"}]}],
            "accounts": [{"ref": "A1", "institution": "Raymond James", "account_number": "000L0001", "account_type": "roth_ira",
                          "evidence": [{"page": 1, "quote": "000L0001"}]}],
            "relationships": [{"subject_ref": "P1", "predicate": "owner_of", "object_ref": "A1", "basis": "explicit",
                               "evidence": [{"page": 1, "quote": "JOHN D SMITH III"}]}],
        })
        return LLMResult(x, "stub", False, 1, 0.0, "k")


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline, "ExtractionClient", StubClient)
    StubClient.calls, StubClient.fail = 0, False
    monkeypatch.chdir(tmp_path)
    return tmp_path


def run(*args):
    return CliRunner().invoke(cli, ["--state", "state.json", "--log-dir", "logs", *args])


def test_ingest_persists_and_reingest_is_noop(env):
    r = run("ingest", str(DOC), "--snapshot", "snap.json")
    assert r.exit_code == 0, r.output
    first = (env / "state.json").read_bytes()
    assert (env / "snap.json").read_bytes() == first
    state = json.loads(first)
    ids = set(state["entities"]) | set(state["accounts"])
    assert "person:john-d-smith-iii" in ids
    r2 = run("ingest", str(DOC))
    assert r2.exit_code == 0 and "skipped" in r2.output
    assert (env / "state.json").read_bytes() == first  # byte-identical: idempotent
    assert StubClient.calls == 1  # duplicate detected before any model call
    log_lines = (env / "logs" / "ingest_log.jsonl").read_text().splitlines()
    assert [json.loads(line)["status"] for line in log_lines] == ["ingested", "skipped_duplicate"]


def test_entities_command_prints_records_across_runs(env):
    run("ingest", str(DOC))
    out = run("entities").output
    assert "John D. Smith III" in out and "000L0001" in out and "OPEN QUESTIONS" in out
    js = json.loads(run("entities", "--json").output)
    assert js["documents"]


def test_model_failure_leaves_state_untouched(env):
    StubClient.fail = True
    r = run("ingest", str(DOC))
    assert r.exit_code == 1
    assert not (env / "state.json").exists()
    entry = json.loads((env / "logs" / "ingest_log.jsonl").read_text().splitlines()[-1])
    assert entry["status"] == "failed" and "simulated outage" in entry["error"]
