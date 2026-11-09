"""Persistent, evidence-backed household state (stage 5 storage model)."""
from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

SCHEMA_VERSION = 1

EvidenceMethod = Literal["native_text", "ocr", "vision_only", "unverified", "derived"]
BalanceKind = Literal["statement_valuation", "initial_funding", "other_reported_value"]
QuestionKind = Literal["conflict", "identity", "missing_information", "validation", "ocr_verification",
                       "authority", "model_flagged"]
Certainty = Literal["confirmed", "corroborated", "ocr_dependent", "unverified", "inferred", "disputed"]


class SourceRef(BaseModel):
    doc_id: str
    page: int | None = None
    quote: str = ""
    method: EvidenceMethod = "unverified"

    def key(self) -> tuple:
        return (self.doc_id, self.page, self.quote)


class ValueClaim(BaseModel):
    value: str
    normalized: str
    sources: list[SourceRef] = Field(default_factory=list)


class EntityRecord(BaseModel):
    id: str
    kind: Literal["person", "trust", "company", "institution"]
    display_name: str
    names: list[ValueClaim] = Field(default_factory=list)
    identifiers: dict[str, list[ValueClaim]] = Field(default_factory=dict)
    attributes: dict[str, list[ValueClaim]] = Field(default_factory=dict)
    status: Literal["active", "provisional"] = "active"
    match_history: list[dict] = Field(default_factory=list)
    sources: list[SourceRef] = Field(default_factory=list)


class Balance(BaseModel):
    value: float
    as_of: str | None = None
    kind: BalanceKind = "statement_valuation"
    source: SourceRef


class AccountRecord(BaseModel):
    id: str
    kind: Literal["account", "portfolio"]
    institution_id: str
    account_number: str | None = None  # None: no number printed; the record id is internally generated
    number_aliases: list[ValueClaim] = Field(default_factory=list)
    account_type: str = "other"
    account_name: str | None = None
    registrations: list[ValueClaim] = Field(default_factory=list)
    is_aggregate: bool = False
    parent_id: str | None = None
    balances: list[Balance] = Field(default_factory=list)
    holdings_summary: str | None = None
    status: Literal["active", "provisional"] = "active"
    match_history: list[dict] = Field(default_factory=list)
    sources: list[SourceRef] = Field(default_factory=list)


class RelationshipRecord(BaseModel):
    id: str
    subject_id: str
    predicate: str
    object_id: str
    share_percent: float | None = None
    effective_date: str | None = None
    standing: str = "unknown"
    basis: Literal["explicit", "inferred"] = "explicit"
    certainty: Certainty = "unverified"
    sources: list[SourceRef] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class Question(BaseModel):
    id: str
    kind: Literal["conflict", "identity", "missing_information", "validation", "ocr_verification",
                  "authority", "model_flagged"]
    severity: Literal["high", "medium", "low"] = "medium"
    status: Literal["open", "resolved"] = "open"
    question: str
    details: str = ""
    related_ids: list[str] = Field(default_factory=list)
    sources: list[SourceRef] = Field(default_factory=list)
    raised_by_doc: str | None = None
    origin: Literal["document", "rule"] = "document"


class Conflict(BaseModel):
    id: str
    subject_id: str
    field: str
    values: list[ValueClaim]
    question_id: str


class DocumentRecord(BaseModel):
    id: str
    sha256: str
    file_name: str
    path: str
    document_type: str
    title: str
    issuer: str | None = None
    document_date: str | None = None
    period_end: str | None = None
    is_specimen_or_sample: bool = False
    summary: str = ""
    page_count: int
    ocr_pages: list[int] = Field(default_factory=list)
    vision_pages: list[int] = Field(default_factory=list)
    model: str = ""
    prompt_version: str = ""
    ingest_sequence: int = 0
    change_count: int = 0
    statement_identifiers: list[str] = Field(default_factory=list)
    unresolved_identifiers: list[dict] = Field(default_factory=list)


class HouseholdState(BaseModel):
    schema_version: int = SCHEMA_VERSION
    entities: dict[str, EntityRecord] = Field(default_factory=dict)
    accounts: dict[str, AccountRecord] = Field(default_factory=dict)
    relationships: dict[str, RelationshipRecord] = Field(default_factory=dict)
    conflicts: dict[str, Conflict] = Field(default_factory=dict)
    questions: dict[str, Question] = Field(default_factory=dict)
    documents: dict[str, DocumentRecord] = Field(default_factory=dict)
    derived: dict = Field(default_factory=dict)

    # ---- helpers -------------------------------------------------------
    def has_document(self, sha256: str) -> bool:
        return any(d.sha256 == sha256 for d in self.documents.values())

    def all_ids(self) -> set[str]:
        return set(self.entities) | set(self.accounts)

    def new_id(self, prefix: str, label: str) -> str:
        slug = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")[:60] or "unnamed"
        base = f"{prefix}:{slug}"
        existing = self.all_ids()
        candidate, n = base, 2
        while candidate in existing:
            candidate, n = f"{base}-{n}", n + 1
        return candidate

    def kind_of(self, rid: str) -> str | None:
        if rid in self.entities:
            return self.entities[rid].kind
        if rid in self.accounts:
            return "account"
        return None

    def label(self, rid: str) -> str:
        if rid in self.entities:
            return self.entities[rid].display_name
        if rid in self.accounts:
            a = self.accounts[rid]
            inst = self.entities.get(a.institution_id)
            num = f"#{a.account_number}" if a.account_number else "(no account number printed)"
            return f"{inst.display_name if inst else a.institution_id} {a.account_name or a.account_type} {num}"
        return rid


def load_state(path: Path) -> HouseholdState:
    path = Path(path)
    if not path.exists():
        return HouseholdState()
    return HouseholdState.model_validate_json(path.read_text(encoding="utf-8"))


def dump_state(state: HouseholdState) -> str:
    return json.dumps(state.model_dump(mode="json"), indent=2, sort_keys=False) + "\n"


def save_state(state: HouseholdState, path: Path) -> None:
    """Atomic write so a crash never leaves a half-written state file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".state-", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(dump_state(state))
    os.replace(tmp, path)
