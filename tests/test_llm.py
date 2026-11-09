import json

import pytest

from intake.llm import ExtractionClient, ModelError

VALID = {"document": {"document_type": "other", "title": "x", "summary": "y"}}


def reply(content):
    return {"choices": [{"message": {"content": content}, "finish_reason": "stop"}], "usage": {"cost": 0.001}}


class Fake:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []

    def __call__(self, payload):
        self.calls.append(payload)
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


MSG = [{"role": "user", "content": "doc"}]


def test_valid_response_and_cache(tmp_path):
    fake = Fake(reply(json.dumps(VALID)))
    c = ExtractionClient("m", None, tmp_path, transport=fake)
    r = c.extract(MSG)
    assert r.extraction.document.title == "x" and not r.cached
    r2 = ExtractionClient("m", None, tmp_path, transport=Fake()).extract(MSG)
    assert r2.cached and r2.extraction == r.extraction


def test_malformed_then_valid_retries_with_feedback(tmp_path):
    fake = Fake(reply("{not json"), reply(json.dumps({"document": {"document_type": "bogus"}})),
                reply("```json\n" + json.dumps(VALID) + "\n```"))
    r = ExtractionClient("m", None, None, transport=fake, max_retries=2).extract(MSG)
    assert r.attempts == 3
    assert "did not validate" in fake.calls[1]["messages"][-1]["content"]


def test_persistent_failure_raises(tmp_path):
    fake = Fake(*[reply('{"parties": 5}')] * 3)
    with pytest.raises(ModelError):
        ExtractionClient("m", None, tmp_path, transport=fake, max_retries=2).extract(MSG)
    assert not list(tmp_path.iterdir())  # nothing cached


def test_fallback_model_used_after_primary_errors():
    fake = Fake(ModelError("HTTP 500"), ModelError("HTTP 500"), reply(json.dumps(VALID)))
    r = ExtractionClient("primary", None, None, transport=fake, max_retries=1, fallback_model="backup").extract(MSG)
    assert fake.calls[-1]["model"] == "backup" and r.extraction.document.title == "x"


def test_offline_without_cache_fails(tmp_path):
    with pytest.raises(ModelError):
        ExtractionClient("m", None, tmp_path, offline=True).extract(MSG)
