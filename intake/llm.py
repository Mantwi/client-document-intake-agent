"""OpenRouter client with schema-validated structured output, retries and a response cache."""
from __future__ import annotations

import hashlib
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import requests
from pydantic import ValidationError

from .schemas import Extraction, extraction_json_schema

log = logging.getLogger(__name__)

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"


class ModelError(RuntimeError):
    """The model could not produce a valid extraction."""


@dataclass
class LLMResult:
    extraction: Extraction
    model: str
    cached: bool
    attempts: int
    cost_usd: float
    cache_key: str
    inputs_match_cache: bool = True  # False: replayed a response generated from different extracted text/OCR/images


CACHE_FORMAT = 2


def digest(obj: object) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def schema_digest() -> str:
    return digest(extraction_json_schema())[:16]


@dataclass
class CacheContext:
    """What a cached response is keyed on: the source document's bytes, the prompt/schema versions, the model, the
    extraction pass and the documents ingested before it. Deliberately NOT the extracted page text, OCR output or
    rendered images: those depend on the platform, Tesseract and PyMuPDF versions, so keying on them makes a cache
    unusable on another machine. Evidence is always re-validated against this machine's extraction."""
    doc_sha256: str
    pass_name: str  # "extract" | "recovery"
    prompt_digest: str
    lineage: list[str] = field(default_factory=list)  # sha256 of previously ingested documents, in order
    parent_key: str | None = None  # recovery pass: key of the first-pass response it continues
    environment: dict = field(default_factory=dict)  # recorded for diagnostics only, not part of the key


Transport = Callable[[dict], dict]


def _http_transport(api_key: str, timeout: int = 180) -> Transport:
    def send(payload: dict) -> dict:
        resp = requests.post(
            OPENROUTER_URL,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json",
                     "X-Title": "ledgerline-intake"},
            json=payload,
            timeout=timeout,
        )
        if resp.status_code >= 400:
            raise ModelError(f"OpenRouter HTTP {resp.status_code}: {resp.text[:300]}")
        return resp.json()

    return send


def _strip_fences(text: str) -> str:
    t = text.strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[1] if "\n" in t else t
        if t.rstrip().endswith("```"):
            t = t.rstrip()[:-3]
    return t.strip()


class ExtractionClient:
    def __init__(self, model: str, api_key: str | None, cache_dir: Path | None, max_retries: int = 2,
                 transport: Transport | None = None, offline: bool = False, fallback_model: str | None = None):
        self.model = model
        self.fallback_model = fallback_model if fallback_model != model else None
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.max_retries = max_retries
        self.offline = offline
        if transport is not None:
            self._send: Transport | None = transport
        elif api_key:
            self._send = _http_transport(api_key)
        else:
            self._send = None

    def _cache_path(self, key: str) -> Path | None:
        return self.cache_dir / f"{key}.json" if self.cache_dir else None

    def _payload(self, model: str, messages: list[dict]) -> dict:
        return {
            "model": model,
            "temperature": 0,
            "messages": messages,
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "document_extraction", "strict": False, "schema": extraction_json_schema()},
            },
            "usage": {"include": True},
        }

    def _identity(self, ctx: CacheContext) -> dict:
        return {"format": CACHE_FORMAT, "model": self.model, "schema": schema_digest(), "prompt": ctx.prompt_digest,
                "doc_sha256": ctx.doc_sha256, "pass": ctx.pass_name, "lineage": ctx.lineage, "parent_key": ctx.parent_key}

    def _load(self, cpath: Path | None, expected: dict | None) -> dict | None:
        """Return a cache entry only if it is compatible: its recorded identity (document, schema, prompt, model,
        pass, lineage) must equal the expected one and its extraction must validate against the current schema."""
        if not cpath or not cpath.exists():
            return None
        try:
            data = json.loads(cpath.read_text(encoding="utf-8"))
            Extraction.model_validate(data["extraction"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            log.warning("ignoring unreadable or schema-incompatible cache entry %s: %s", cpath.name, str(exc)[:200])
            return None
        if expected is not None and {k: data.get("identity", {}).get(k) for k in expected} != expected:
            log.warning("ignoring cache entry %s: recorded document/schema/prompt/model does not match", cpath.name)
            return None
        return data

    def _store(self, cpath: Path, data: dict) -> None:
        cpath.parent.mkdir(parents=True, exist_ok=True)
        with open(cpath, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(data, indent=1, sort_keys=True) + "\n")

    def extract(self, messages: list[dict], context: CacheContext | None = None) -> LLMResult:
        input_digest = digest(self._payload(self.model, messages))
        identity = self._identity(context) if context else None
        key = digest(identity)[:32] if identity else input_digest[:32]
        cpath = self._cache_path(key)
        data = self._load(cpath, identity)
        if data is None and identity is not None and self.cache_dir:
            # Format-1 entries were keyed on the exact request, so a hit is an exact input match; upgrade it.
            legacy = self._load(self._cache_path(input_digest[:32]), None)
            if legacy is not None and "identity" not in legacy and cpath:
                data = {"identity": {**identity, "input_digest": input_digest, "environment": context.environment if context else {}},
                        "model": legacy["model"], "extraction": legacy["extraction"]}
                try:
                    self._store(cpath, data)
                except OSError as exc:
                    log.warning("could not upgrade legacy cache entry: %s", exc)
        if data is not None:
            same = data.get("identity", {}).get("input_digest", input_digest) == input_digest
            if not same:
                log.info("cache %s: replaying a response generated from different extracted text/OCR/images; "
                         "evidence is re-validated against this machine's extraction", key)
            return LLMResult(Extraction.model_validate(data["extraction"]), data["model"], True, 0, 0.0, key, same)
        if self.offline or self._send is None:
            raise ModelError("No cached response and no OpenRouter API key / offline mode enabled")
        errors, cost, attempts = [], 0.0, 0
        for model in [self.model] + ([self.fallback_model] if self.fallback_model else []):
            try:
                extraction, used, n, c = self._extract_with(model, messages)
            except ModelError as exc:
                errors.append(f"{model}: {exc}")
                log.warning("model %s failed: %s", model, str(exc)[:200])
                continue
            attempts += n
            cost += c
            if cpath:
                entry: dict = {"model": used, "extraction": extraction.model_dump()}
                if identity is not None:
                    entry["identity"] = {**identity, "input_digest": input_digest,
                                         "environment": context.environment if context else {}}
                self._store(cpath, entry)
            return LLMResult(extraction, used, False, attempts, cost, key)
        raise ModelError(" | ".join(errors))

    def _extract_with(self, model: str, messages: list[dict]) -> tuple[Extraction, str, int, float]:
        payload = self._payload(model, messages)
        convo = list(messages)
        cost = 0.0
        last_err = ""
        send = self._send
        if send is None:
            raise ModelError("no transport configured")
        for attempt in range(1, self.max_retries + 2):
            try:
                resp = send({**payload, "messages": convo})
            except (requests.RequestException, ModelError) as exc:
                last_err = str(exc)
                log.warning("model call failed (attempt %d): %s", attempt, last_err)
                time.sleep(min(2 ** attempt, 10))
                continue
            usage = resp.get("usage") or {}
            cost += float(usage.get("cost") or 0.0)
            bad = ""
            try:
                choice = resp["choices"][0]
                content = choice["message"]["content"]
                if isinstance(content, list):
                    content = "".join(c.get("text", "") for c in content if isinstance(c, dict))
                bad = content or ""
                finish = choice.get("native_finish_reason") or choice.get("finish_reason")
                data = json.loads(_strip_fences(bad))
                extraction = Extraction.model_validate(data)
            except (KeyError, IndexError, TypeError, json.JSONDecodeError, ValidationError) as exc:
                last_err = f"{type(exc).__name__}: {str(exc)[:800]}"
                try:
                    last_err += f" (finish_reason={finish})"
                except NameError:
                    pass
                log.warning("invalid model output (attempt %d): %s", attempt, last_err[:200])
                convo = list(messages) + [
                    {"role": "assistant", "content": str(bad)[:20000]},
                    {"role": "user", "content": "Your previous reply did not validate against the required JSON schema:\n"
                     f"{last_err}\nReturn ONLY corrected JSON matching the schema."},
                ]
                continue
            return extraction, resp.get("model", model), attempt, cost
        raise ModelError(f"no valid extraction after {self.max_retries + 1} attempts: {last_err}")
