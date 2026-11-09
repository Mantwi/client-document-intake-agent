from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_MODEL = "google/gemini-2.5-flash"
FALLBACK_MODEL = "openai/gpt-4.1-mini"
PROMPT_VERSION = "v1"


@dataclass
class Settings:
    state_path: Path = field(default_factory=lambda: Path(os.environ.get("INTAKE_STATE", "state.json")))
    log_dir: Path = field(default_factory=lambda: Path(os.environ.get("INTAKE_LOG_DIR", "logs")))
    cache_dir: Path = field(default_factory=lambda: Path(os.environ.get("INTAKE_LLM_CACHE", "llm_cache")))
    model: str = field(default_factory=lambda: os.environ.get("INTAKE_MODEL", DEFAULT_MODEL))
    fallback_model: str | None = field(default_factory=lambda: os.environ.get("INTAKE_FALLBACK_MODEL", FALLBACK_MODEL) or None)
    api_key: str | None = field(default_factory=lambda: os.environ.get("OPENROUTER_API_KEY"))
    offline: bool = field(default_factory=lambda: os.environ.get("INTAKE_OFFLINE", "") == "1")
    max_images_per_document: int = 8
    max_retries: int = 2
