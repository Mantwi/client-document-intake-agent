"""Stage 2 contract: the structured facts the model is allowed to propose.

The model never writes to state. Its output must validate against these
pydantic models; deterministic code then verifies evidence and reconciles.
"""
from __future__ import annotations

from collections.abc import Iterable
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

DocumentType = Literal[
    "trust_agreement", "tax_return", "account_statement", "consolidated_statement",
    "retirement_account_statement", "transfer_agent_statement", "entity_formation_document",
    "beneficiary_designation", "correspondence", "other",
]
PartyKind = Literal["person", "trust", "company", "institution"]
AccountType = Literal[
    "brokerage", "joint_brokerage", "roth_ira", "traditional_ira", "trust_account",
    "custodial", "transfer_agent_plan", "bank", "consolidated_portfolio", "other",
]
Predicate = Literal[
    "spouse_of", "parent_of", "dependent_of", "grantor_of", "trustee_of", "successor_trustee_of",
    "beneficiary_of", "primary_beneficiary_of", "contingent_beneficiary_of", "owner_of",
    "joint_owner_of", "custodian_of", "sub_custodian_of", "authorized_agent_of",
    "general_partner_of", "limited_partner_of", "manager_of", "member_of",
]
Standing = Literal["current", "contingent", "historical", "unknown"]
IdentifierType = Literal["ssn", "ein", "itin", "date_of_birth", "holder_account_number", "other"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Evidence(_Strict):
    page: int = Field(description="1-based page number in this document")
    quote: str = Field(description="Short verbatim excerpt from that page supporting the fact")


class Identifier(_Strict):
    type: IdentifierType
    value: str = Field(description="Exactly as printed (masked values stay masked)")
    evidence: list[Evidence] = Field(default_factory=list)


class Attribute(_Strict):
    name: str = Field(description="snake_case attribute name, e.g. trust_date, address, governing_law")
    value: str
    evidence: list[Evidence] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def _snake(cls, v: str) -> str:
        return v.strip().lower().replace(" ", "_").replace("-", "_")


class Party(_Strict):
    ref: str = Field(description="Local reference unique within this extraction, e.g. P1")
    kind: PartyKind
    name: str = Field(description="Name exactly as written in the document")
    name_variants: list[str] = Field(default_factory=list, description="Other spellings of this same party in this document")
    role_in_document: str = Field(default="", description="Short description, e.g. 'grantor', 'statement addressee'")
    identifiers: list[Identifier] = Field(default_factory=list)
    attributes: list[Attribute] = Field(default_factory=list)
    suggested_existing_id: str | None = Field(default=None, description="ID of an existing record this is believed to be, or null")
    suggestion_reason: str | None = None
    evidence: list[Evidence] = Field(default_factory=list)


class Account(_Strict):
    ref: str = Field(description="Local reference, e.g. A1")
    institution: str = Field(description="Firm holding the account, as printed")
    account_number: str | None = Field(default=None, description=(
        "Account/portfolio number exactly as printed, masks kept. null when the document prints no number for this "
        "account (common for consolidated summaries). Never use statement, report, page-control or document IDs."))
    other_numbers: list[str] = Field(default_factory=list, description="Other numbers printed for this SAME account")
    account_name: str | None = None
    account_type: AccountType
    registration: str | None = Field(default=None, description="Account title/registration exactly as printed")
    is_aggregate: bool = Field(default=False, description="True if this is a consolidated/summary view of other accounts")
    parent_ref: str | None = Field(default=None, description="ref of the consolidated portfolio containing this account")
    market_value: float | None = None
    value_basis: Literal["statement_valuation", "initial_funding", "other"] = Field(default="statement_valuation", description=(
        "statement_valuation = value of the account as of a statement date; initial_funding = property contributed "
        "or listed at creation (e.g. a trust schedule); other = any other figure"))
    value_as_of: str | None = Field(default=None, description="YYYY-MM-DD")
    holdings_summary: str | None = Field(default=None, description="Brief description of notable holdings")
    suggested_existing_id: str | None = None
    evidence: list[Evidence] = Field(default_factory=list)


class Relationship(_Strict):
    subject_ref: str
    predicate: Predicate
    object_ref: str
    share_percent: float | None = None
    effective_date: str | None = Field(default=None, description="YYYY-MM-DD when the relationship starts, if stated")
    standing: Standing = "unknown"
    basis: Literal["explicit", "inferred"] = Field(description="explicit = directly stated by the document")
    evidence: list[Evidence] = Field(default_factory=list)
    note: str | None = None


class Issue(_Strict):
    description: str
    refs: list[str] = Field(default_factory=list)
    evidence: list[Evidence] = Field(default_factory=list)


class DocumentInfo(_Strict):
    document_type: DocumentType
    title: str
    issuer: str | None = None
    document_date: str | None = Field(default=None, description="YYYY-MM-DD")
    period_start: str | None = None
    period_end: str | None = None
    is_specimen_or_sample: bool = False
    summary: str
    statement_identifiers: list[str] = Field(default_factory=list, description=(
        "Statement/report/page-control/document numbers printed on the document that are NOT account numbers"))


class Extraction(_Strict):
    document: DocumentInfo
    parties: list[Party] = Field(default_factory=list)
    accounts: list[Account] = Field(default_factory=list)
    relationships: list[Relationship] = Field(default_factory=list)
    issues: list[Issue] = Field(default_factory=list)


def extraction_json_schema() -> dict:
    return Extraction.model_json_schema()


def merge_extractions(first: Extraction, extra: Extraction, targets: Iterable[str] | None = None) -> Extraction:
    """Add items from a recovery pass. Existing refs keep the first pass's facts; relationships must reference
    known refs. With `targets`, only accounts whose number is one of the numbers asked about are accepted: a
    targeted pass must not introduce unrelated numbers (e.g. transfer counterparties or service-line numbers)."""
    out = first.model_copy(deep=True)
    refs = {p.ref for p in out.parties} | {a.ref for a in out.accounts}
    nums = {(a.account_number or "").replace(" ", "").upper() for a in out.accounts}
    wanted = {t.replace(" ", "").upper() for t in targets} if targets is not None else None
    for p in extra.parties:
        if p.ref not in refs:
            out.parties.append(p); refs.add(p.ref)
    for a in extra.accounts:
        n = (a.account_number or "").replace(" ", "").upper()
        if a.ref in refs or not n or n in nums:
            continue
        if wanted is not None and n not in wanted:
            out.issues.append(Issue(refs=[a.ref], description=(
                f"Recovery pass proposed account '{a.account_number}', which was not one of the numbers asked about; "
                "not added"), evidence=a.evidence[:1]))
            continue
        out.accounts.append(a); refs.add(a.ref); nums.add(n)
    seen = {(r.subject_ref, r.predicate, r.object_ref) for r in out.relationships}
    for r in extra.relationships:
        k = (r.subject_ref, r.predicate, r.object_ref)
        if k not in seen and r.subject_ref in refs and r.object_ref in refs:
            out.relationships.append(r); seen.add(k)
    out.document.statement_identifiers = sorted(set(out.document.statement_identifiers) | set(extra.document.statement_identifiers))
    out.issues += extra.issues
    return out
