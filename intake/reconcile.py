"""Stages 3-4: entity resolution, relationship reconciliation and deterministic state updates.

The model's extraction is treated as a set of *proposals*. This module:
  * verifies each piece of evidence against the page text (native text vs OCR vs unverifiable),
  * resolves mentions to existing records using multiple deterministic signals,
  * enforces relationship type constraints,
  * appends claims without overwriting; contradictory single-valued facts become conflicts + questions.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import cast

from .names import (
    account_numbers_compatible,
    compare_person,
    digits,
    institutions_equivalent,
    is_masked,
    normalize_account_number,
    normalize_date,
    normalize_institution,
    normalize_org,
    normalize_value,
    parse_person,
)
from .pdf_extract import DocumentContent
from .schemas import Account, Evidence, Extraction, Party, Relationship
from .state import (
    AccountRecord,
    Balance,
    BalanceKind,
    Certainty,
    Conflict,
    EntityRecord,
    EvidenceMethod,
    HouseholdState,
    Question,
    QuestionKind,
    RelationshipRecord,
    SourceRef,
    ValueClaim,
)

MATCH_THRESHOLD = 3.0
NEAR_MISS = 2.0

ORG_KINDS = {"trust", "company"}
PARTY_KINDS = {"person", "trust", "company", "institution"}
P, T, C, I, A = "person", "trust", "company", "institution", "account"
DEPOSIT_RE = re.compile(r"bank deposit|deposit program|sweep|\bFDIC\b|deposits? (?:held )?(?:at|with)", re.IGNORECASE)
CUSTODY_RE = re.compile(r"custod|carried by|carrying (?:firm|broker)|clearing (?:firm|broker)|clears through", re.IGNORECASE)
PREDICATE_TYPES: dict[str, tuple[set, set]] = {
    "spouse_of": ({P}, {P}),
    "parent_of": ({P}, {P}),
    "dependent_of": ({P}, {P}),
    "grantor_of": ({P, C}, {T}),
    "trustee_of": ({P, C, I}, {T}),
    "successor_trustee_of": ({P, C, I}, {T}),
    "beneficiary_of": ({P, T, C}, {T, A}),
    "primary_beneficiary_of": ({P, T, C}, {A, T}),
    "contingent_beneficiary_of": ({P, T, C}, {A, T}),
    "owner_of": ({P, T, C}, {A, C}),
    "joint_owner_of": ({P, T, C}, {A}),
    "custodian_of": ({I}, {A}),
    "sub_custodian_of": ({I}, {A}),
    "authorized_agent_of": ({P, C, I}, {A, C, T}),
    "general_partner_of": ({P, T, C}, {C}),
    "limited_partner_of": ({P, T, C}, {C}),
    "manager_of": ({P, C}, {C}),
    "member_of": ({P, T, C}, {C}),
}
SYMMETRIC = {"spouse_of"}
FORCED_CONTINGENT = {"successor_trustee_of", "contingent_beneficiary_of"}
OWNERSHIP_PREDICATES = {"owner_of", "joint_owner_of"}
CONTROL_PREDICATES = {"owner_of", "general_partner_of", "limited_partner_of", "manager_of", "member_of", "authorized_agent_of"}
SENSITIVE_PREDICATES = {"owner_of", "joint_owner_of", "trustee_of", "successor_trustee_of", "grantor_of",
                        "authorized_agent_of", "general_partner_of", "manager_of"}
SINGLE_VALUED_ATTRS = {"trust_date", "governing_law", "formation_state", "entity_type", "trust_type", "tax_status"}
GENERIC_ACCOUNT_TYPES = {"brokerage", "joint_brokerage", "trust_account", "custodial", "consolidated_portfolio", "other"}
DATED_RE = re.compile(r"\b(?:D[TI1]D|O[TI1]O|DATED|U/?A)\.?\s*(\d{1,2}/\d{1,2}/\d{2,4})", re.IGNORECASE)
DATE_IN_TEXT_RE = re.compile(r"\b(\d{1,2}/\d{1,2}/\d{2,4}|\d{4}-\d{2}-\d{2}|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
                             r"[a-z]*\.?\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4})", re.IGNORECASE)
# A date right after one of these markers dates the governing instrument ("TRUST DTD 12/19/2014", "u/a/d April 12, 2019").
INSTRUMENT_DATE_PREFIX_RE = re.compile(r"(?:\bD[TI1]D|\bO[TI1]O|\bDATED(?:\s+AS\s+OF)?|\bU/?A/?D|\bU/T/A|\bUAD|\bU/A)\.?,?\s*$",
                                       re.IGNORECASE)
ROLE_START_RE = re.compile(r"\b(?:appoint|effective|became|become|began|begin|commenc|accept|succeed|assum|since)", re.IGNORECASE)
ENTITY_DATE_ATTRS = ("trust_date", "formation_date", "date_of_formation", "date_of_birth", "date_of_death")


def _h(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:10]


def _ntext(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", (s or "").lower())).strip()


@dataclass
class Changes:
    items: list[dict] = field(default_factory=list)

    def add(self, action: str, target: str, detail: str, **extra) -> None:
        self.items.append({"action": action, "target": target, "detail": detail, **extra})


# --------------------------------------------------------------------------- evidence
class EvidenceVerifier:
    def __init__(self, doc: DocumentContent, doc_id: str):
        self.doc, self.doc_id = doc, doc_id
        self._native, self._ocr, self._tok_native, self._tok_ocr = {}, {}, {}, {}
        for p in doc.pages:
            native = "" if p.is_scanned else _ntext(p.text_layer)
            ocr = _ntext((p.text_layer if p.is_scanned else "") + " " + p.ocr_text)
            self._native[p.number], self._ocr[p.number] = native, ocr
            self._tok_native[p.number], self._tok_ocr[p.number] = set(native.split()), set(ocr.split())

    def _match(self, q: str, page: int) -> str | None:
        if not q:
            return None
        if q in self._native.get(page, ""):
            return "native_text"
        if q in self._ocr.get(page, ""):
            return "ocr"
        toks = q.split()
        if len(toks) >= 3:
            for method, table in (("native_text", self._tok_native), ("ocr", self._tok_ocr)):
                pool = table.get(page, set())
                if pool and sum(t in pool for t in toks) / len(toks) >= 0.85:
                    return method
        return None

    def verify(self, ev: Evidence) -> SourceRef:
        q = _ntext(ev.quote)
        quote = ev.quote.strip()[:300]
        m = self._match(q, ev.page)
        if m:
            return SourceRef(doc_id=self.doc_id, page=ev.page, quote=quote, method=cast(EvidenceMethod, m))
        for p in self.doc.pages:  # model cited wrong page
            m = self._match(q, p.number)
            if m:
                return SourceRef(doc_id=self.doc_id, page=p.number, quote=quote, method=cast(EvidenceMethod, m))
        page = self.doc.page(ev.page)
        if page is not None and page.image_png_b64:
            return SourceRef(doc_id=self.doc_id, page=ev.page, quote=quote, method="vision_only")
        return SourceRef(doc_id=self.doc_id, page=ev.page if page else None, quote=quote, method="unverified")

    def verify_all(self, evs: list[Evidence]) -> list[SourceRef]:
        out, seen = [], set()
        for ev in evs:
            s = self.verify(ev)
            if s.key() not in seen:
                seen.add(s.key())
                out.append(s)
        return out


def _add_sources(target: list[SourceRef], new: list[SourceRef]) -> int:
    keys = {s.key() for s in target}
    n = 0
    for s in new:
        if s.key() not in keys:
            target.append(s)
            keys.add(s.key())
            n += 1
    return n


def _best_method(sources: list[SourceRef]) -> str:
    order = ["native_text", "ocr", "vision_only", "unverified"]
    methods = {s.method for s in sources}
    for m in order:
        if m in methods:
            return m
    return "unverified"


# --------------------------------------------------------------------------- reconciler
STATEMENT_DOC_TYPES = {"account_statement", "consolidated_statement", "retirement_account_statement",
                       "transfer_agent_statement"}


class Reconciler:
    def __init__(self, state: HouseholdState, doc: DocumentContent, extraction: Extraction, doc_id: str):
        self.state, self.doc, self.x, self.doc_id = state, doc, extraction, doc_id
        self.v = EvidenceVerifier(doc, doc_id)
        self.changes = Changes()
        self.statement_identifiers: list[str] = []
        self.parties = {p.ref: p for p in extraction.parties}
        self.accounts = {a.ref: a for a in extraction.accounts}
        self.map: dict[str, str] = {}
        self.inst_map: dict[str, str] = {}  # institution name -> id
        self.doc_adj: dict[str, set[str]] = {}
        for r in extraction.relationships:
            self.doc_adj.setdefault(r.subject_ref, set()).add(r.object_ref)
            self.doc_adj.setdefault(r.object_ref, set()).add(r.subject_ref)
        for a in extraction.accounts:
            if a.parent_ref:
                self.doc_adj.setdefault(a.ref, set()).add(a.parent_ref)
                self.doc_adj.setdefault(a.parent_ref, set()).add(a.ref)

    # ---------------- questions / conflicts
    def question(self, key: str, kind: str, text: str, details: str = "", related=(), sources=(), severity="medium") -> str:
        qid = f"q-{_h(key)}"
        q = self.state.questions.get(qid)
        if q is None:
            self.state.questions[qid] = Question(id=qid, kind=cast(QuestionKind, kind), severity=severity, question=text, details=details,
                                                 related_ids=sorted(set(related)), sources=list(sources),
                                                 raised_by_doc=self.doc_id)
            self.changes.add("question_raised", qid, text, kind=kind)
        else:
            if _add_sources(q.sources, list(sources)):
                q.details = details or q.details
                self.changes.add("question_updated", qid, "added evidence")
        return qid

    def _claim(self, store: dict[str, list[ValueClaim]], field_name: str, value: str, normalized: str,
               sources: list[SourceRef], subject_id: str, single_valued: bool, label: str) -> None:
        claims = store.setdefault(field_name, [])
        for c in claims:
            if c.normalized == normalized:
                if _add_sources(c.sources, sources):
                    self.changes.add("evidence_added", subject_id, f"{field_name}={value} corroborated")
                return
        claims.append(ValueClaim(value=value, normalized=normalized, sources=list(sources)))
        self.changes.add("fact_added", subject_id, f"{field_name}={value}")
        if single_valued and len({c.normalized for c in claims}) > 1:
            self.conflict(subject_id, field_name, claims, label)

    def conflict(self, subject_id: str, field_name: str, claims: list[ValueClaim], label: str) -> None:
        cid = f"conflict:{subject_id}:{field_name}"
        values = "; ".join(f"'{c.value}'" + (f" [read as {c.normalized}]" if c.normalized.upper() != c.value.upper() else "")
                           + f" ({', '.join(sorted({self._src_label(s) for s in c.sources}))})" for c in claims)
        qid = self.question(f"conflict|{subject_id}|{field_name}", "conflict",
                            f"Conflicting {field_name.replace('_', ' ')} for {label}: {values}. Which is correct?",
                            "Both values are preserved; neither has been accepted as authoritative.",
                            related=[subject_id], sources=[s for c in claims for s in c.sources], severity="high")
        self.state.conflicts[cid] = Conflict(id=cid, subject_id=subject_id, field=field_name,
                                             values=[c.model_copy(deep=True) for c in claims], question_id=qid)
        self.changes.add("conflict_recorded", cid, values)

    def _src_label(self, s: SourceRef) -> str:
        d = self.state.documents.get(s.doc_id)
        name = d.file_name if d else (self.doc.path.name if s.doc_id == self.doc_id else s.doc_id)
        return f"{name} p.{s.page}" if s.page else name

    # ---------------- institutions
    def institution_id(self, name: str, sources: list[SourceRef]) -> str:
        key = normalize_institution(name)
        iid: str | None
        if key in self.inst_map:
            iid = self.inst_map[key]
        else:
            iid = next((e.id for e in self.state.entities.values() if e.kind == I
                        and any(institutions_equivalent(normalize_institution(n.value), key) for n in e.names)), None)
            if iid is None:
                iid = self.state.new_id("institution", name)
                self.state.entities[iid] = EntityRecord(id=iid, kind="institution", display_name=name)
                self.changes.add("entity_created", iid, f"institution '{name}'")
            self.inst_map[key] = iid
        assert iid is not None
        e = self.state.entities[iid]
        self._claim({"name": e.names}, "name", name, normalize_institution(name), sources, iid, False, name)
        _add_sources(e.sources, sources)
        return iid

    # ---------------- mention features
    def _party_names(self, p: Party) -> list[str]:
        return [p.name] + [n for n in p.name_variants if n.strip()]

    def _ssn_last4(self, p: Party) -> set[str]:
        out = set()
        for i in p.identifiers:
            if i.type in ("ssn", "itin"):
                d = digits(i.value)
                if len(d) >= 4:
                    out.add(d[-4:])
        return out

    def _dobs(self, p: Party) -> set[str]:
        vals = [i.value for i in p.identifiers if i.type == "date_of_birth"]
        vals += [a.value for a in p.attributes if a.name in ("date_of_birth", "dob", "birth_date")]
        return {d for d in (normalize_date(v) for v in vals) if d}

    def _ein(self, p: Party) -> set[str]:
        return {digits(i.value) for i in p.identifiers if i.type == "ein" and len(digits(i.value)) == 9}

    def _addresses(self, p: Party) -> set[str]:
        return {normalize_value("address", a.value) for a in p.attributes if "address" in a.name}

    def _state_neighbors(self, eid: str, hops: int = 2) -> set[str]:
        adj: dict[str, set[str]] = {}
        for r in self.state.relationships.values():
            if self.state.kind_of(r.subject_id) == I or self.state.kind_of(r.object_id) == I:
                continue
            adj.setdefault(r.subject_id, set()).add(r.object_id)
            adj.setdefault(r.object_id, set()).add(r.subject_id)
        for a in self.state.accounts.values():
            if a.parent_id:
                adj.setdefault(a.id, set()).add(a.parent_id)
                adj.setdefault(a.parent_id, set()).add(a.id)
        seen, frontier = {eid}, {eid}
        for _ in range(hops):
            frontier = {n for f in frontier for n in adj.get(f, set())} - seen
            seen |= frontier
        return seen - {eid}

    def _doc_neighbors(self, ref: str, resolved: dict[str, str], hops: int = 2) -> set[str]:
        seen, frontier = {ref}, {ref}
        for _ in range(hops):
            frontier = {n for f in frontier for n in self.doc_adj.get(f, set())} - seen
            seen |= frontier
        return {resolved[r] for r in seen - {ref} if r in resolved}

    def _doc_owners(self, aref: str) -> set[str]:
        return {r.subject_ref for r in self.x.relationships
                if r.object_ref == aref and r.predicate in OWNERSHIP_PREDICATES}

    # ---------------- scoring
    def score_person(self, p: Party, e: EntityRecord, resolved: dict[str, str]) -> tuple[float, list[str], str | None]:
        reasons: list[str] = []
        best, notes = "incompatible", []
        for mn in self._party_names(p):
            for en in e.names:
                verdict, n = compare_person(parse_person(mn), parse_person(en.value))
                if verdict == "exact" or (verdict == "compatible" and best == "incompatible"):
                    best, notes = verdict, n
                if best == "exact":
                    break
        if best == "incompatible":
            return 0, [], "name incompatible"
        score = 2.0 if best == "exact" else 1.0
        reasons.append("exact name match" if best == "exact" else f"compatible name ({'; '.join(notes)})")
        m_ssn = self._ssn_last4(p)
        e_ssn = {c.normalized for c in e.identifiers.get("ssn_last4", [])}
        if m_ssn and e_ssn:
            if m_ssn & e_ssn:
                score += 2; reasons.append("SSN last-4 match")
            else:
                return 0, [], "SSN last-4 differs"
        m_dob, e_dob = self._dobs(p), {c.normalized for c in e.identifiers.get("date_of_birth", [])}
        if m_dob and e_dob:
            if m_dob & e_dob:
                score += 2; reasons.append("date of birth match")
            else:
                return 0, [], "date of birth differs"
        if self._addresses(p) & {c.normalized for c in e.attributes.get("address", [])}:
            score += 1; reasons.append("address match")
        ctx = self._doc_neighbors(p.ref, resolved) & self._state_neighbors(e.id)
        if ctx:
            score += 1; reasons.append(f"shared related records ({', '.join(sorted(ctx)[:3])})")
        if p.suggested_existing_id == e.id:
            score += 0.5; reasons.append("model suggested this match")
        return score, reasons, None

    def score_org(self, p: Party, e: EntityRecord, resolved: dict[str, str]) -> tuple[float, list[str], str | None]:
        if e.kind != p.kind:
            return 0, [], "kind differs"
        reasons: list[str] = []
        m_core = {normalize_org(n) for n in self._party_names(p)}
        e_core = {normalize_org(n.value) for n in e.names}
        exact = any(mc[0] == ec[0] for mc in m_core for ec in e_core)
        if not exact:
            return 0, [], "name differs"
        if any(mc[1] and ec[1] and mc[1] != ec[1] for mc in m_core for ec in e_core if mc[0] == ec[0]):
            return 0, [], "legal form differs"
        score = 2.0
        reasons.append("normalized name match")
        m_ein, e_ein = self._ein(p), {c.normalized for c in e.identifiers.get("ein", [])}
        if m_ein and e_ein:
            if m_ein & e_ein:
                score += 3; reasons.append("EIN match")
            else:
                return 0, [], "EIN differs"
        if self._addresses(p) & {c.normalized for c in e.attributes.get("address", [])}:
            score += 1; reasons.append("address match")
        ctx = self._doc_neighbors(p.ref, resolved) & self._state_neighbors(e.id)
        if ctx:
            score += 1; reasons.append(f"shared related records ({', '.join(sorted(ctx)[:3])})")
        if p.suggested_existing_id == e.id:
            score += 0.5; reasons.append("model suggested this match")
        return score, reasons, None

    def score_account(self, a: Account, rec: AccountRecord, resolved: dict[str, str]) -> tuple[float, list[str], str | None]:
        inst = self.institution_id(a.institution, [])
        if rec.institution_id != inst:
            return 0, [], "institution differs"
        m_nums = [n for n in [a.account_number] + a.other_numbers if n]
        r_nums = [n for n in [rec.account_number] + [x.value for x in rec.number_aliases] if n]
        if not m_nums:
            return self._score_unnumbered_portfolio(a, rec)
        num_score, reasons = 0.0, []
        for mn in m_nums:
            for rn in r_nums:
                na, nb = normalize_account_number(mn), normalize_account_number(rn)
                if na and na == nb and not is_masked(mn):
                    num_score = max(num_score, 3.0); why = f"account number {mn} matches"
                elif na and na == nb:
                    num_score = max(num_score, 2.0); why = f"identical masked number {mn} (masked numbers alone are insufficient)"
                elif account_numbers_compatible(mn, rn):
                    num_score = max(num_score, 1.5); why = f"masked number {mn} compatible with {rn}"
                else:
                    continue
                if why not in reasons:
                    reasons.append(why)
        if num_score == 0:
            return 0, [], "no compatible account number"
        reasons = [r for r in reasons if r][:2]
        score = num_score
        mt, rt = a.account_type, rec.account_type
        if mt == rt and mt != "other":
            score += 0.5; reasons.append("same account type")
        elif mt not in GENERIC_ACCOUNT_TYPES or rt not in GENERIC_ACCOUNT_TYPES:
            if mt != rt:
                score -= 2; reasons.append(f"account type differs ({mt} vs {rt})")
        owners = {resolved[o] for o in self._doc_owners(a.ref) if o in resolved}
        rec_owners = {r.subject_id for r in self.state.relationships.values()
                      if r.object_id == rec.id and r.predicate in OWNERSHIP_PREDICATES}
        if owners & rec_owners:
            score += 1; reasons.append("same owner of record")
        if a.registration and any(normalize_value("registration", a.registration) == c.normalized for c in rec.registrations):
            score += 1; reasons.append("same registration title")
        if a.suggested_existing_id == rec.id:
            score += 0.5; reasons.append("model suggested this match")
        return score, reasons, None

    def _score_unnumbered_portfolio(self, a: Account, rec: AccountRecord) -> tuple[float, list[str], str | None]:
        """A consolidated view with no printed number matches an existing one only via the same underlying accounts."""
        if not (a.is_aggregate and rec.is_aggregate):
            return 0, [], "no account number to compare"
        doc_children = [n for c in self.x.accounts if c.parent_ref == a.ref
                        for n in [c.account_number] + c.other_numbers if n and not is_masked(n)]
        rec_children = [n for c in self.state.accounts.values() if c.parent_id == rec.id
                        for n in [c.account_number] + [x.value for x in c.number_aliases] if n]
        shared = sorted({d for d in doc_children for r in rec_children
                         if normalize_account_number(d) == normalize_account_number(r)})
        if not shared:
            return 0, [], "no shared underlying accounts"
        return 3.5, [f"same underlying accounts ({', '.join(shared)})"], None

    def classify_identifiers(self) -> None:
        """Numbers the model gave for consolidated views must be printed as account numbers; otherwise they are
        statement/report identifiers (e.g. page-control numbers) and must not become financial accounts."""
        for a in self.x.accounts:  # "C0123" listed as a statement id while the account is "0123": same printed number
            core = normalize_account_number(a.account_number or "")
            for sid in list(self.x.document.statement_identifiers):
                k = normalize_account_number(sid)
                if a.is_aggregate or not core or is_masked(a.account_number or "") or k == core:
                    continue
                if k.endswith(core) and k[:-len(core)].isalpha():
                    self.changes.add("identifier_corrected", a.ref, f"'{sid}' (listed as a statement identifier) is "
                                     f"'{a.account_number}' with its printed prefix; used as the account number")
                    a.other_numbers = [o for o in a.other_numbers if normalize_account_number(o) != core]
                    a.account_number = sid.strip()
        own = {normalize_account_number(n) for a in self.x.accounts if not a.is_aggregate
               for n in [a.account_number] + a.other_numbers if n}
        kept = [s for s in self.x.document.statement_identifiers if normalize_account_number(s) not in own]
        if len(kept) != len(self.x.document.statement_identifiers):
            self.changes.add("identifier_reclassified", self.doc_id, "number(s) listed as statement identifiers are also "
                             "extracted as an account's own number; kept as account numbers")
            self.x.document.statement_identifiers = kept
        self._drop_duplicate_valuations()
        stmt_ids = {normalize_account_number(s) for s in self.x.document.statement_identifiers}
        completed: set[str] = set()
        for a in self.x.accounts:
            if a.account_number and not is_masked(a.account_number):
                printed = self._printed_form(a.account_number)
                if printed and printed != a.account_number:
                    self.changes.add("identifier_corrected", a.ref, f"model gave '{a.account_number}' but the page prints "
                                     f"'{printed}'; using the printed form")
                    a.other_numbers.append(a.account_number)
                    a.account_number = printed
            if a.account_number:
                full, masked_forms = self._mask_variants(a.account_number)
                if full:
                    self.changes.add("identifier_completed", a.ref, f"'{a.account_number}' is a masked form of "
                                     f"'{full}', printed in the same document; using the full number, masked form kept "
                                     "as an alias")
                    if self._printed_as_account_number(a.account_number):
                        completed.add(normalize_account_number(full))
                    a.other_numbers.append(a.account_number)
                    a.account_number = full
                known = {normalize_account_number(o) for o in a.other_numbers}
                a.other_numbers += [m for m in masked_forms if normalize_account_number(m) not in known]
            n = a.account_number
            if not n:
                continue
            if normalize_account_number(n) in completed:
                continue  # full form of a number the document labels as an account/portfolio number
            if a.is_aggregate and (normalize_account_number(n) in stmt_ids
                                   or (not is_masked(n) and not self._printed_as_account_number(n))):
                self.statement_identifiers.append(n)
                a.other_numbers = [o for o in a.other_numbers if normalize_account_number(o) != normalize_account_number(n)]
                a.account_number = a.other_numbers.pop(0) if a.other_numbers else None
                self.changes.add("identifier_reclassified", a.ref,
                                 f"'{n}' is not printed with an account-number label; recorded as a statement identifier, "
                                 "not as an account number")
        self._reclassify_holdings()
        for s in self.x.document.statement_identifiers:
            if s not in self.statement_identifiers and normalize_account_number(s) not in completed:
                self.statement_identifiers.append(s)

    def _drop_duplicate_valuations(self) -> None:
        """Two numbers carrying the same name, value and date in one document may be one account printed two ways.
        Never count both and never merge them: keep the first, leave the other unresolved for the completeness check.
        Consolidated views are excluded: they legitimately repeat the values of their underlying accounts."""
        seen: dict[tuple, Account] = {}
        drop = set()
        for a in self.x.accounts:
            if not a.market_value or not a.account_number or a.is_aggregate:
                continue
            k = (normalize_institution(a.institution), round(a.market_value, 2),
                 a.value_as_of or self.x.document.period_end or self.x.document.document_date)
            first = seen.get(k)
            if first is None:
                seen[k] = a
            elif not account_numbers_compatible(first.account_number or "", a.account_number):
                keep_new = bool(a.parent_ref) and not first.parent_ref
                loser, winner = (first, a) if keep_new else (a, first)
                drop.add(loser.ref)
                seen[k] = winner
                self.changes.add("duplicate_valuation_withheld", loser.ref,
                                 f"'{loser.account_number}' has the same institution, value ({a.market_value:,.2f}) and date as "
                                 f"'{winner.account_number}'; not created as a separate account to avoid double counting "
                                 "and not merged; left as an unresolved identifier for review")
        if drop:
            self.x.accounts = [a for a in self.x.accounts if a.ref not in drop]
            self.x.relationships = [r for r in self.x.relationships if r.subject_ref not in drop and r.object_ref not in drop]
            self.accounts = {k: v for k, v in self.accounts.items() if k not in drop}

    def _reclassify_holdings(self) -> None:
        """An underlying 'account' is accepted only if its number is printed as an account number or follows the
        numbering format of its parent/siblings; an unnumbered view nested under an account is a holding."""
        def fmt(n: str | None) -> str:
            return re.sub(r"[A-Z]", "A", re.sub(r"[0-9X*]", "d", (n or "").upper().replace(" ", "")))
        by_ref = {a.ref: a for a in self.x.accounts}
        drop = set()
        for a in self.x.accounts:
            parent = by_ref.get(a.parent_ref or "")
            if not parent:
                continue
            fam = {fmt(n) for c in self.x.accounts if c.ref != a.ref and (c.ref == parent.ref or c.parent_ref == parent.ref)
                   for n in [c.account_number] + c.other_numbers if n}
            nums = [n for n in [a.account_number] + a.other_numbers if n]
            if nums and (any(fmt(n) in fam for n in nums) or any(self._printed_as_account_number(n) for n in nums)):
                continue
            drop.add(a.ref)
            desc = f"{a.account_name or a.holdings_summary or 'position'}" + (f" ({nums[0]})" if nums else "") + \
                (f": {a.market_value:,.2f}" if a.market_value is not None else "")
            parent.holdings_summary = "; ".join(x for x in [parent.holdings_summary, desc] if x)
            self.changes.add("reclassified_as_holding", a.ref,
                             f"'{desc}' is listed inside {parent.account_number or parent.ref} without its own account "
                             "number format or label; recorded as a holding of that account, not as an account")
        if drop:
            self.x.accounts = [a for a in self.x.accounts if a.ref not in drop]
            self.x.relationships = [r for r in self.x.relationships if r.subject_ref not in drop and r.object_ref not in drop]
            self.accounts = {k: v for k, v in self.accounts.items() if k not in drop}

    def _printed_form(self, number: str) -> str | None:
        """If a number is printed only as part of a longer token (e.g. a dropped letter prefix), return that token.
        The PDF text layer outranks our OCR: OCR that drops a prefix the text layer prints does not count."""
        core = r"\s?".join(re.escape(c) for c in re.sub(r"\s+", "", number))
        exact, longer = re.compile(rf"(?<![A-Z0-9]){core}(?![A-Z0-9])", re.IGNORECASE), re.compile(rf"[A-Z0-9]*{core}[A-Z0-9]*", re.IGNORECASE)
        for texts in ([p.text_layer or "" for p in self.doc.pages], [p.ocr_text or "" for p in self.doc.pages]):
            if any(exact.search(t) for t in texts):
                return None
            tokens = {m.group(0) for t in texts for m in longer.finditer(t)}
            if tokens:
                return tokens.pop() if len(tokens) == 1 else None
        return None

    def _mask_variants(self, number: str) -> tuple[str | None, list[str]]:
        """Masked and full forms of the same number printed in this document's text layer (e.g. 'XXX-XX000-3' in a
        header and '111-00000-3' in a summary). Returns (the unique full form for a masked number, masked forms of a
        full number). Only same-document, unambiguous text-layer matches count; OCR text is never used."""
        chars = normalize_account_number(number)
        if len(chars) < 4:
            return None, []
        sep = r"[\s.\-]?"
        masked = is_masked(number)
        if masked:
            pat = sep.join("[0-9A-Z]" if c == "X" else re.escape(c) for c in chars)
        else:
            pat = sep.join(f"[{re.escape(c)}Xx*]" for c in chars)
        rx = re.compile(rf"(?<![A-Za-z0-9]){pat}(?![A-Za-z0-9])")
        found = {m.group(0).strip(): normalize_account_number(m.group(0))
                 for p in self.doc.pages for m in rx.finditer(p.text_layer or "")}
        if masked:
            full = {k: v for k, v in found.items() if not is_masked(k)}
            return (next(iter(full)) if len(set(full.values())) == 1 else None), []
        return None, sorted({k for k in found if is_masked(k)})

    def _printed_as_account_number(self, number: str) -> bool:
        pat = r"\s*".join(re.escape(c) for c in re.sub(r"\s+", "", number))
        label = re.compile(r"(account|acct|portfolio|a/c)\s*(number|no\.?|#)?\s*[:#]?\s*$", re.IGNORECASE)
        for page in self.doc.pages:
            text = re.sub(r"\s+", " ", (page.text_layer or "") + " " + (page.ocr_text or ""))
            for m in re.finditer(pat, text, re.IGNORECASE):
                if label.search(text[max(0, m.start() - 40):m.start()]):
                    return True
        return False

    def _candidates(self, ref: str, resolved: dict[str, str]):
        out = []
        if ref in self.accounts:
            a = self.accounts[ref]
            for rec in self.state.accounts.values():
                s, why, hard = self.score_account(a, rec, resolved)
                if not hard:
                    out.append((s, why, rec.id))
        else:
            p = self.parties[ref]
            for e in self.state.entities.values():
                if p.kind == P and e.kind == P:
                    s, why, hard = self.score_person(p, e, resolved)
                elif p.kind in ORG_KINDS and e.kind == p.kind:
                    s, why, hard = self.score_org(p, e, resolved)
                else:
                    continue
                if not hard:
                    out.append((s, why, e.id))
        return sorted(out, key=lambda t: (-t[0], t[2]))

    # ---------------- resolution
    def resolve(self) -> None:
        referenced = {r.subject_ref for r in self.x.relationships} | {r.object_ref for r in self.x.relationships}
        acct_insts = {normalize_institution(a.institution) for a in self.x.accounts}
        for p in self.parties.values():
            if p.kind == I:
                if p.ref in referenced or normalize_institution(p.name) in acct_insts:
                    self.map[p.ref] = self.institution_id(p.name, self.v.verify_all(p.evidence))
                else:
                    self.changes.add("ignored", p.ref, f"institution '{p.name}' has no account or relationship in this document")
        pending = [r for r in list(self.parties) + list(self.accounts)
                   if r not in self.map and (r in self.accounts or self.parties[r].kind != I)]
        roleless = {r for r in pending if r in self.parties and r not in referenced}
        for _ in range(6):
            tentative = dict(self.map)
            for ref in pending:
                if ref in self.map:
                    continue
                cands = self._candidates(ref, self.map)
                strong = [c for c in cands if c[0] >= NEAR_MISS]
                if len(strong) == 1:
                    tentative[ref] = strong[0][2]
            changed = False
            for ref in pending:
                if ref in self.map:
                    continue
                cands = self._candidates(ref, tentative)
                above = [c for c in cands if c[0] >= MATCH_THRESHOLD]
                if len(above) == 1 or (len(above) > 1 and above[0][0] - above[1][0] >= 2):
                    self._bind(ref, above[0])
                    changed = True
            if not changed:
                break
        for ref in pending:
            if ref in self.map:
                continue
            cands = self._candidates(ref, self.map)
            above = [c for c in cands if c[0] >= MATCH_THRESHOLD]
            if len(above) == 1:
                self._bind(ref, above[0])
                continue
            if ref in roleless:
                self.changes.add("ignored", ref, f"'{self._label_of_ref(ref)}' has no ownership, authority, beneficiary "
                                 "or family relationship in this document and matches no existing record")
                continue
            if ref in self.accounts:
                floor = 1.5
            elif self.parties[ref].kind == P:
                floor = 1.0  # any name-compatible person is a possible match worth asking about
            else:
                floor = NEAR_MISS
            near = [c for c in cands if c[0] >= floor]
            self._create(ref, near)

    def _label_of_ref(self, ref: str) -> str:
        if ref in self.parties:
            return self.parties[ref].name
        a = self.accounts[ref]
        return f"{a.institution} account {a.account_number}" if a.account_number else \
            f"{a.institution} {a.account_name or a.account_type} (no account number printed)"

    def _bind(self, ref: str, cand: tuple) -> None:
        score, why, rid = cand
        self.map[ref] = rid
        rec = self.state.entities.get(rid) or self.state.accounts.get(rid)
        assert rec is not None
        rec.match_history.append({"doc_id": self.doc_id, "mention": self._label_of_ref(ref), "score": score, "reasons": why})
        self.changes.add("matched_existing", rid, f"'{self._label_of_ref(ref)}' matched (score {score}): {'; '.join(why)}")

    def _create(self, ref: str, near: list) -> None:
        label = self._label_of_ref(ref)
        if ref in self.accounts:
            a = self.accounts[ref]
            inst = self.institution_id(a.institution, self.v.verify_all(a.evidence))
            if a.account_number:
                rid = self.state.new_id("account", f"{normalize_institution(a.institution)} {normalize_account_number(a.account_number)}")
            else:  # internally generated id: the document prints no number for this view
                rid = self.state.new_id("portfolio", f"{normalize_institution(a.institution)} consolidated")
            self.state.accounts[rid] = AccountRecord(
                id=rid, kind="portfolio" if a.is_aggregate else "account", institution_id=inst,
                account_number=a.account_number.strip() if a.account_number else None, account_type=a.account_type, account_name=a.account_name,
                is_aggregate=a.is_aggregate, status="provisional" if near else "active")
        else:
            p = self.parties[ref]
            if p.kind == P:
                pn = parse_person(p.name)
                display = " ".join(x.title() if len(x) > 1 else x + "." for x in [pn.first, pn.middle, pn.last] if x)
                display = (display + (" " + pn.suffix if pn.suffix else "")).strip() or p.name
            else:
                display = p.name.strip()
            rid = self.state.new_id(p.kind, display)
            self.state.entities[rid] = EntityRecord(id=rid, kind=p.kind, display_name=display,
                                                    status="provisional" if near else "active")
        self.map[ref] = rid
        self.changes.add("entity_created", rid, f"'{label}'" + (" (provisional: possible match exists)" if near else ""))
        if near:
            cands = ", ".join(f"{self.state.label(c[2])} [{c[2]}] (score {c[0]}: {'; '.join(c[1])})" for c in near)
            self.question(f"identity|{rid}", "identity",
                          f"Is '{label}' (new record {rid}) the same as an existing record? Candidates: {cands}",
                          "Kept as a separate provisional record because the evidence was insufficient to merge "
                          "safely. Merge only after confirming with an identifier or the client.",
                          related=[rid] + [c[2] for c in near], severity="high")

    # ---------------- apply facts
    def apply_party(self, p: Party) -> None:
        rid = self.map[p.ref]
        e = self.state.entities[rid]
        srcs = self.v.verify_all(p.evidence)
        _add_sources(e.sources, srcs)
        names_store = {"names": e.names}
        for n in self._party_names(p):
            norm = parse_person(n).key if e.kind == P else " ".join(normalize_org(n)).strip()
            if e.kind == I:
                norm = normalize_institution(n)
            self._claim(names_store, "names", n.strip(), norm, srcs, rid, False, e.display_name)
        for ident in p.identifiers:
            isrc = self.v.verify_all(ident.evidence) or srcs
            self._apply_identifier(e, ident.type, ident.value, isrc)
        for attr in p.attributes:
            asrc = self.v.verify_all(attr.evidence) or srcs
            if attr.name in ("date_of_birth", "dob", "birth_date"):
                self._apply_identifier(e, "date_of_birth", attr.value, asrc)
                continue
            if attr.name in ("ssn", "ein"):
                self._apply_identifier(e, attr.name, attr.value, asrc)
                continue
            norm = normalize_value(attr.name, attr.value)
            self._claim(e.attributes, attr.name, attr.value.strip(), norm, asrc, rid,
                        attr.name in SINGLE_VALUED_ATTRS or attr.name.endswith("_date"), e.display_name)

    def _apply_identifier(self, e: EntityRecord, itype: str, value: str, srcs: list[SourceRef]) -> None:
        d = digits(value)
        if itype in ("ssn", "itin"):
            masked = bool(re.search(r"[X*•]", value, re.IGNORECASE))
            width = len(re.findall(r"[0-9X*•]", value, re.IGNORECASE))
            if len(d) >= 4 and (width == 9 or (masked and width <= 4) or (not masked and len(d) == 9)):
                self._claim(e.identifiers, "ssn_last4", f"***-**-{d[-4:]}", d[-4:], srcs, e.id, True, e.display_name)
            else:
                self._claim(e.identifiers, "ssn_malformed", f"{width} digits ending {d[-4:]}", d[-4:], srcs, e.id, False, e.display_name)
                self.question(f"malformed-ssn|{e.id}|{d[-4:]}", "validation",
                              f"The SSN printed for {e.display_name} has {width} digits (ending {d[-4:]}); a valid SSN has 9. "
                              "Please provide the correct number.", related=[e.id], sources=srcs, severity="medium")
        elif itype == "ein":
            if len(d) == 9:
                self._claim(e.identifiers, "ein", f"{d[:2]}-{d[2:]}", d, srcs, e.id, True, e.display_name)
        elif itype == "date_of_birth":
            nd = normalize_date(value)
            if nd:
                self._claim(e.identifiers, "date_of_birth", nd, nd, srcs, e.id, True, e.display_name)
        else:
            self._claim(e.identifiers, itype, value.strip(), normalize_account_number(value), srcs, e.id, False, e.display_name)

    def _value_kind(self, a: Account) -> BalanceKind:
        """Only statements value accounts; figures in agreements, schedules or returns are historical facts."""
        if a.value_basis == "initial_funding" or self.x.document.document_type == "trust_agreement":
            return "initial_funding"
        if a.value_basis == "statement_valuation" and self.x.document.document_type in STATEMENT_DOC_TYPES:
            return "statement_valuation"
        return "other_reported_value"

    def apply_account(self, a: Account) -> None:
        rid = self.map[a.ref]
        rec = self.state.accounts[rid]
        srcs = self.v.verify_all(a.evidence)
        _add_sources(rec.sources, srcs)
        aliases = {"number_alias": rec.number_aliases}
        if rec.account_number is None and a.account_number:
            rec.account_number = a.account_number.strip()
        for n in [x for x in [a.account_number] + a.other_numbers if x]:
            if n.strip() and normalize_account_number(n) != normalize_account_number(rec.account_number or ""):
                self._claim(aliases, "number_alias", n.strip(), normalize_account_number(n), srcs, rid, False, rec.id)
        unmasked = sorted({normalize_account_number(n) for n in [a.account_number] + a.other_numbers
                           if n and n.strip() and not is_masked(n)})
        clash = [(x, y) for i, x in enumerate(unmasked) for y in unmasked[i + 1:] if not account_numbers_compatible(x, y)]
        if clash:
            self.question(f"acct-number-discrepancy|{rid}|{'|'.join(unmasked)}", "conflict",
                          f"{self.state.label(rid)} is printed with different account numbers in "
                          f"{self.doc.path.name}: {', '.join(n for n in [a.account_number] + a.other_numbers if n)}. "
                          "Which number is the custodian's account of record?",
                          "All numbers are kept as aliases; none has been discarded.", related=[rid], sources=srcs,
                          severity="medium")
        if a.registration:
            self._claim({"registration": rec.registrations}, "registration", a.registration.strip(), normalize_value("registration", a.registration),
                        srcs, rid, False, rec.id)
        if rec.account_type == "other" and a.account_type != "other":
            rec.account_type = a.account_type
        elif a.account_type not in (rec.account_type, "other") and not (
                a.account_type in GENERIC_ACCOUNT_TYPES and rec.account_type in GENERIC_ACCOUNT_TYPES):
            self.question(f"acct-type|{rid}|{a.account_type}", "conflict",
                          f"{self.state.label(rid)} is described as {rec.account_type} in one source and "
                          f"{a.account_type} in {self.doc.path.name}.", related=[rid], sources=srcs, severity="high")
        if a.account_name and not rec.account_name:
            rec.account_name = a.account_name
        if a.is_aggregate and not rec.is_aggregate:
            rec.is_aggregate, rec.kind = True, "portfolio"
            self.changes.add("fact_added", rid, "marked as consolidated portfolio")
        if a.parent_ref and a.parent_ref in self.map:
            pid = self.map[a.parent_ref]
            if pid != rid:
                if rec.parent_id is None:
                    rec.parent_id = pid
                    self.changes.add("hierarchy_set", rid, f"underlying account of {pid}")
                elif rec.parent_id != pid:
                    self.question(f"parent|{rid}|{pid}", "conflict",
                                  f"{self.state.label(rid)} is shown under {pid} in {self.doc.path.name} but was "
                                  f"previously under {rec.parent_id}.", related=[rid, pid, rec.parent_id], sources=srcs)
        if a.market_value is not None:
            as_of = normalize_date(a.value_as_of) if a.value_as_of else None
            vsrc = srcs[0] if srcs else SourceRef(doc_id=self.doc_id, method="unverified")
            kind = self._value_kind(a)
            same = [b for b in rec.balances if b.as_of == as_of and b.kind == kind]
            if not any(abs(b.value - a.market_value) < 0.005 for b in same):
                rec.balances.append(Balance(value=a.market_value, as_of=as_of, kind=kind, source=vsrc))
                self.changes.add("balance_recorded", rid, f"{kind.replace('_', ' ')} {a.market_value:,.2f} as of {as_of}"
                                 + ("" if kind == "statement_valuation" else
                                    f" (from a {self.x.document.document_type}; not treated as an account valuation)"))
                if same and kind == "statement_valuation":
                    self.question(f"balance|{rid}|{as_of}", "conflict",
                                  f"Different values reported for {self.state.label(rid)} as of {as_of}: "
                                  + ", ".join(f"{b.value:,.2f}" for b in rec.balances if b.as_of == as_of),
                                  related=[rid], sources=[b.source for b in rec.balances if b.as_of == as_of], severity="high")
        if a.holdings_summary:
            rec.holdings_summary = a.holdings_summary
        # registration text such as "... DTD 12/19/2014" dates the owning trust
        if a.registration:
            for mdate in DATED_RE.finditer(a.registration):
                d = normalize_date(mdate.group(1))
                for r in self.x.relationships:
                    if r.object_ref == a.ref and r.predicate == "owner_of" and r.subject_ref in self.map:
                        tid = self.map[r.subject_ref]
                        t = self.state.entities.get(tid)
                        if t and t.kind == T and d:
                            self._claim(t.attributes, "trust_date", mdate.group(0).strip(), d, srcs, tid, True, t.display_name)

    def apply_relationship(self, r: Relationship) -> None:
        if r.subject_ref not in self.map or r.object_ref not in self.map:
            self.changes.add("rejected", f"{r.subject_ref}->{r.object_ref}", f"{r.predicate}: unknown reference")
            return
        sid, oid = self.map[r.subject_ref], self.map[r.object_ref]
        sk, ok = self.state.kind_of(sid), self.state.kind_of(oid)
        allowed = PREDICATE_TYPES.get(r.predicate)
        if sid == oid or not allowed or sk not in allowed[0] or ok not in allowed[1]:
            self.changes.add("rejected", f"{sid}->{oid}", f"{r.predicate} not valid between {sk} and {ok}")
            return
        if (r.predicate in ("custodian_of", "sub_custodian_of") and r.evidence
                and all(DEPOSIT_RE.search(e.quote) and not CUSTODY_RE.search(e.quote) for e in r.evidence)):
            self.changes.add("rejected", f"{sid}->{oid}", f"{r.predicate}: the evidence only describes a bank deposit or "
                             "sweep arrangement, not custody of the account")
            return
        if r.predicate == "parent_of" and (
                f"parent_of:{oid}->{sid}" in self.state.relationships or f"dependent_of:{sid}->{oid}" in self.state.relationships
                or any(o.predicate == "dependent_of" and (o.subject_ref, o.object_ref) == (r.subject_ref, r.object_ref)
                       for o in self.x.relationships)):
            self.changes.add("rejected", f"{sid}->{oid}", "parent_of contradicts an existing parent/dependent relationship "
                             "in the opposite direction; treated as inverted")
            return
        if r.predicate in SYMMETRIC and sid > oid:
            sid, oid = oid, sid
        rel_id = f"{r.predicate}:{sid}->{oid}"
        srcs = self.v.verify_all(r.evidence)
        ed = normalize_date(r.effective_date)
        if ed and (why := self._effective_date_problem(r, sid, oid, ed)):
            self.changes.add("effective_date_withheld", rel_id, f"{r.predicate} effective date {ed} not recorded: {why}")
            ed = None
        rel = self.state.relationships.get(rel_id)
        standing = "contingent" if r.predicate in FORCED_CONTINGENT else r.standing
        if rel is None:
            rel = RelationshipRecord(id=rel_id, subject_id=sid, predicate=r.predicate, object_id=oid,
                                     share_percent=r.share_percent, effective_date=ed,
                                     standing=standing, basis=r.basis)
            self.state.relationships[rel_id] = rel
            self.changes.add("relationship_added", rel_id,
                             f"{self.state.label(sid)} {r.predicate} {self.state.label(oid)}" + (f" ({r.share_percent}%)" if r.share_percent is not None else ""))
        else:
            if r.share_percent is not None:
                if rel.share_percent is None:
                    rel.share_percent = r.share_percent
                elif abs(rel.share_percent - r.share_percent) > 0.01:
                    rel.certainty = "disputed"
                    self.question(f"share|{rel_id}", "conflict",
                                  f"Share for {rel_id} reported as {rel.share_percent}% and {r.share_percent}%.",
                                  related=[sid, oid], sources=srcs, severity="high")
            if r.basis == "explicit":
                rel.basis = "explicit"
            if rel.standing == "unknown" and standing != "unknown":
                rel.standing = standing
            if ed and not rel.effective_date:
                rel.effective_date = ed
        if r.note and r.note not in rel.notes:
            rel.notes.append(r.note)
        if _add_sources(rel.sources, srcs):
            self.changes.add("evidence_added", rel_id, f"supported by {self.doc.path.name}")
        rel.certainty = relationship_certainty(rel, self.state)

    def _effective_date_problem(self, r: Relationship, sid: str, oid: str, ed: str) -> str | None:
        """Why a proposed relationship start date is unsupported, or None. The date must be printed in the cited evidence,
        and a date that dates the trust/entity itself (its instrument or formation date) is not when a role began."""
        hits = [(e.quote, m) for e in r.evidence for m in DATE_IN_TEXT_RE.finditer(e.quote)
                if normalize_date(m.group(1).replace(".", "")) == ed]
        if not hits:
            return "the date is not stated in the cited evidence"
        if any(ROLE_START_RE.search(q) for q, _ in hits):
            return None
        for eid in (oid, sid):
            ent = self.state.entities.get(eid)
            for attr in ENTITY_DATE_ATTRS:
                if ent and any(c.normalized == ed for c in ent.attributes.get(attr, [])):
                    return f"it is the recorded {attr.replace('_', ' ')} of {ent.display_name}, not when this relationship began"
        if all(INSTRUMENT_DATE_PREFIX_RE.search(q[:m.start()]) for q, m in hits) or any(
                normalize_date(m.group(1)) == ed for a in self.x.accounts if a.registration
                for m in DATED_RE.finditer(a.registration)):
            return "it is the date of the governing instrument (e.g. 'DTD' in an account title), not when this relationship began"
        return None

    def apply_issue(self, issue) -> None:
        related = [self.map[r] for r in issue.refs if r in self.map]
        self.question(f"model-issue|{self.doc_id}|{_ntext(issue.description)[:120]}", "model_flagged",
                      issue.description, f"Flagged by the extraction model while reading {self.doc.path.name}.",
                      related=related, sources=self.v.verify_all(issue.evidence), severity="medium")

    def ocr_review(self) -> None:
        """Ownership/identity/authority facts resting only on OCR'd or image-only evidence need human verification."""
        weak = []
        for rel in self.state.relationships.values():
            mine = [s for s in rel.sources if s.doc_id == self.doc_id]
            if mine and rel.predicate in SENSITIVE_PREDICATES and rel.certainty in ("ocr_dependent", "unverified"):
                weak.append((rel.id, mine))
        if weak:
            self.question(f"ocr|{self.doc_id}", "ocr_verification",
                          f"Verify against the original {self.doc.path.name}: these ownership/authority facts are "
                          f"supported only by OCR or image-derived text: {', '.join(w[0] for w in weak)}",
                          "OCR can misread names, suffixes, dates and account numbers. These facts are recorded "
                          "with certainty 'ocr_dependent'/'unverified' until corroborated by a native-text source.",
                          related=sorted({x for w in weak for x in w[0].split(':', 1)[1].split('->')}),
                          sources=[s for w in weak for s in w[1]][:10], severity="medium")

    def run(self) -> Changes:
        self.classify_identifiers()
        self.resolve()
        for p in self.x.parties:
            if p.kind != I and p.ref in self.map:
                self.apply_party(p)
        for a in self.x.accounts:
            self.apply_account(a)
        for r in self.x.relationships:
            self.apply_relationship(r)
        for a in self.x.accounts:  # re-run trust-date extraction now that owners are linked
            if a.registration and DATED_RE.search(a.registration):
                self.apply_account(a)
        for issue in self.x.issues:
            self.apply_issue(issue)
        self.ocr_review()
        return self.changes


def relationship_certainty(rel: RelationshipRecord, state: HouseholdState) -> Certainty:
    if rel.certainty == "disputed":
        return "disputed"
    explicit_sources = [s for s in rel.sources if s.method != "derived"]
    if rel.basis == "inferred":
        return "inferred"
    if any(s.method == "native_text" for s in explicit_sources):
        return "confirmed"
    weak_docs = {s.doc_id for s in explicit_sources if s.method in ("ocr", "vision_only")}
    if len(weak_docs) >= 2:
        return "corroborated"
    if weak_docs:
        return "ocr_dependent"
    return "unverified"
