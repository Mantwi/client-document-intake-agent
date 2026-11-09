"""Deterministic household-level integrity rules and derived (recomputed) views.

Rule-driven questions are keyed by stable ids and resolve themselves when the
underlying condition no longer holds (e.g. later evidence documents a company's owner).
"""
from __future__ import annotations

import hashlib
import re
from collections import defaultdict

from .names import account_numbers_compatible
from .state import HouseholdState, Question, SourceRef

OWNERSHIP = {"owner_of", "joint_owner_of"}
CONTROL = {"owner_of", "general_partner_of", "limited_partner_of", "manager_of", "member_of", "authorized_agent_of"}
BENEFICIARY = {"beneficiary_of", "primary_beneficiary_of", "contingent_beneficiary_of"}


def _qid(key: str) -> str:
    return "q-" + hashlib.sha256(key.encode()).hexdigest()[:10]


def _latest_balance(acct):
    vals = [b for b in acct.balances if b.kind == "statement_valuation"]
    dated = [b for b in vals if b.as_of]
    if dated:
        return max(dated, key=lambda b: b.as_of)
    return vals[-1] if vals else None


def _rels(state: HouseholdState, predicates: set[str], subject=None, obj=None):
    return [r for r in state.relationships.values() if r.predicate in predicates
            and (subject is None or r.subject_id == subject) and (obj is None or r.object_id == obj)]


def run_integrity_checks(state: HouseholdState, doc_id: str | None = None) -> list[dict]:
    """Evaluate rules, raise new questions and resolve stale rule questions. Returns change entries."""
    wanted: dict[str, Question] = {}

    def want(key, kind, text, related, severity="medium", details=""):
        qid = _qid("rule|" + key)
        wanted[qid] = Question(id=qid, kind=kind, severity=severity, question=text, details=details,
                               related_ids=sorted(set(related)), raised_by_doc=doc_id, origin="rule")

    accounts_of: dict[str, list[str]] = defaultdict(list)
    for r in state.relationships.values():
        if r.predicate in OWNERSHIP:
            accounts_of[r.subject_id].append(r.object_id)

    for e in state.entities.values():
        if e.kind == "company":
            controllers = _rels(state, CONTROL, obj=e.id)
            if not controllers:
                held = [state.label(a) for a in accounts_of.get(e.id, [])]
                want(f"company-control|{e.id}", "missing_information",
                     f"Who owns and controls {e.display_name}? No document establishes its partners, members, "
                     "managers or authorized signers" + (f" (it holds {', '.join(held)})" if held else "") + ".",
                     [e.id], "high",
                     "Do not treat this entity or its accounts as household-owned or household-controlled until its "
                     "governing documents (e.g. partnership agreement, K-1s, certificate of formation) are provided.")
        if e.kind == "trust":
            trustees = [r for r in _rels(state, {"trustee_of"}, obj=e.id) if r.standing != "historical"]
            if not trustees:
                want(f"trust-no-trustee|{e.id}", "missing_information",
                     f"No current trustee is documented for {e.display_name}.", [e.id], "high")
            for g in _rels(state, {"grantor_of"}, obj=e.id):
                if any(t.subject_id == g.subject_id for t in trustees):
                    want(f"grantor-trustee|{e.id}|{g.subject_id}", "validation",
                         f"{state.label(g.subject_id)} is recorded as both grantor and trustee of {e.display_name}. "
                         "Confirm this is permitted by the trust instrument.", [e.id, g.subject_id], "high")
            held = accounts_of.get(e.id, [])
            if held and trustees:
                want(f"trust-authority|{e.id}", "authority",
                     f"Before accepting instructions on {', '.join(state.label(a) for a in held)}, obtain institution-"
                     f"confirmed authorization (e.g. certification of trust / signer card) for "
                     f"{', '.join(state.label(t.subject_id) for t in trustees)}.",
                     [e.id] + held + [t.subject_id for t in trustees], "medium",
                     "Trustee powers described in the trust agreement and a trustee name printed on a statement are "
                     "not institution-verified authority to transact.")

    for a in state.accounts.values():
        owners = _rels(state, OWNERSHIP, obj=a.id)
        if not owners:
            parent_owned = bool(a.parent_id and _rels(state, OWNERSHIP, obj=a.parent_id))
            if not parent_owned:
                want(f"account-owner|{a.id}", "missing_information",
                     f"Who is the owner of record of {state.label(a.id)}? No document states its registration.",
                     [a.id], "medium")
        joint = [r for r in owners if r.predicate == "joint_owner_of"]
        if len(joint) == 1:
            want(f"joint-single|{a.id}", "validation",
                 f"{state.label(a.id)} is registered jointly but only one joint owner is documented.", [a.id])
        if a.is_aggregate:
            children = [c for c in state.accounts.values() if c.parent_id == a.id]
            lb = _latest_balance(a)
            if not children:
                want(f"aggregate-no-children|{a.id}", "missing_information",
                     f"{state.label(a.id)} is a consolidated view but its underlying accounts are not identified.",
                     [a.id], "low")
            elif lb and lb.as_of:
                vals = [next((b.value for b in c.balances if b.as_of == lb.as_of), None) for c in children]
                known_vals = [v for v in vals if v is not None]
                if len(known_vals) == len(vals) and abs(sum(known_vals) - lb.value) > 1.0:
                    want(f"aggregate-mismatch|{a.id}|{lb.as_of}", "validation",
                         f"Underlying accounts of {state.label(a.id)} sum to {sum(known_vals):,.2f} but the consolidated "
                         f"value is {lb.value:,.2f} as of {lb.as_of}.", [a.id] + [c.id for c in children], "high")

    groups: dict[tuple, list] = defaultdict(list)
    for r in state.relationships.values():
        if r.predicate in BENEFICIARY and r.share_percent is not None:
            groups[(r.object_id, r.predicate)].append(r)
    for (obj, pred), rels in groups.items():
        total = sum(r.share_percent for r in rels)
        if abs(total - 100) > 0.1:
            want(f"bene-shares|{obj}|{pred}", "validation",
                 f"{pred.replace('_', ' ')} shares for {state.label(obj)} total {total:g}%, not 100%.",
                 [obj] + [r.subject_id for r in rels], "medium")

    changes = []
    for qid, q in wanted.items():
        cur = state.questions.get(qid)
        if cur is None:
            state.questions[qid] = q
            changes.append({"action": "question_raised", "target": qid, "detail": q.question, "kind": q.kind})
        elif cur.status == "resolved" and cur.details.startswith("[auto-resolved]"):
            cur.status, cur.details = "open", q.details
            changes.append({"action": "question_reopened", "target": qid, "detail": q.question})
        elif cur.question != q.question:
            cur.question, cur.related_ids = q.question, q.related_ids
            changes.append({"action": "question_updated", "target": qid, "detail": q.question})
    for qid, q in state.questions.items():
        if q.origin == "rule" and qid not in wanted and q.status == "open":
            q.status = "resolved"
            q.details = "[auto-resolved] condition no longer holds given current evidence. " + q.details
            changes.append({"action": "question_resolved", "target": qid, "detail": q.question})
    return changes


ATTRIBUTION_LABELS = {
    "household_persons_documented": "Owned by household members (ownership printed in native document text)",
    "household_persons_pending_verification": "Owned by household members, but ownership evidence is OCR-only/unverified",
    "trust_owned": "Owned by trusts (separate legal owner; not personal assets of the grantors)",
    "entity_owned_ownership_unresolved": "Owned by legal entities whose owners/controllers are not established",
    "entity_owned_controlled": "Owned by legal entities with documented control",
    "unknown_owner": "No owner of record identified",
}


def _attribution(state: HouseholdState, orels) -> str:
    if not orels:
        return "unknown_owner"
    kinds = {state.kind_of(r.subject_id) for r in orels}
    if "company" in kinds:
        controlled = all(_rels(state, CONTROL - {"owner_of"}, obj=r.subject_id) or _rels(state, {"owner_of"}, obj=r.subject_id)
                         for r in orels if state.kind_of(r.subject_id) == "company")
        return "entity_owned_controlled" if controlled else "entity_owned_ownership_unresolved"
    if "trust" in kinds:
        return "trust_owned"
    if all(r.certainty in ("confirmed", "corroborated") for r in orels):
        return "household_persons_documented"
    return "household_persons_pending_verification"


def _bucket_totals(holdings: list[dict]) -> dict:
    out: dict[str, dict] = {}
    for h in holdings:
        b = h.get("attribution")
        if not b:
            continue
        row = out.setdefault(b, {"label": ATTRIBUTION_LABELS[b], "total": 0.0, "accounts": [], "as_of_dates": []})
        row["total"] = round(row["total"] + (h["value"] or 0), 2)
        row["accounts"].append(h["account_id"])
        if h["as_of"] and h["as_of"] not in row["as_of_dates"]:
            row["as_of_dates"] = sorted(row["as_of_dates"] + [h["as_of"]])
    return out


def compute_derived(state: HouseholdState) -> dict:
    """Recomputed every run; never a source of truth, only a reading of the evidence graph."""
    authority: dict[str, list[dict]] = {}
    doc_types = {d.id: d.document_type for d in state.documents.values()}
    for a in state.accounts.values():
        rows: list[dict] = []
        owner_rels = _rels(state, OWNERSHIP, obj=a.id)
        via_parent = False
        if not owner_rels and a.parent_id:
            owner_rels = _rels(state, OWNERSHIP, obj=a.parent_id)
            via_parent = bool(owner_rels)
        acct_docs = {s.doc_id for s in a.sources}
        for o in owner_rels:
            okind = state.kind_of(o.subject_id)
            base = {"institution_verified": False, "relationship_certainty": o.certainty}
            if okind == "person":
                rows.append({**base, "party_id": o.subject_id,
                             "capacity": "joint owner" if o.predicate == "joint_owner_of" else "owner",
                             "level": "owner_of_record_per_statement" + ("_via_parent_portfolio" if via_parent else ""),
                             "basis": o.id})
            elif okind == "trust":
                rows.append({**base, "party_id": o.subject_id, "capacity": "owner (trust)", "level": "legal_owner",
                             "basis": o.id})
                for t in _rels(state, {"trustee_of", "successor_trustee_of"}, obj=o.subject_id):
                    if t.predicate == "successor_trustee_of" or t.standing == "contingent":
                        rows.append({"party_id": t.subject_id, "capacity": "successor trustee",
                                     "level": "none_currently (contingent on trustee vacancy)",
                                     "institution_verified": False, "relationship_certainty": t.certainty,
                                     "basis": t.id})
                        continue
                    tdocs = {s.doc_id for s in t.sources}
                    levels = []
                    if any(doc_types.get(d) == "trust_agreement" for d in tdocs):
                        levels.append("trust_instrument_power")
                    if tdocs & acct_docs and any(doc_types.get(d) != "trust_agreement" for d in tdocs & acct_docs):
                        levels.append("named_on_account_registration")
                    rows.append({"party_id": t.subject_id, "capacity": "trustee",
                                 "level": "+".join(levels) or "trustee_role_only",
                                 "institution_verified": False, "relationship_certainty": t.certainty,
                                 "basis": t.id})
            elif okind == "company":
                rows.append({**base, "party_id": o.subject_id, "capacity": "owner (entity)", "level": "legal_owner",
                             "basis": o.id})
                signers = _rels(state, {"authorized_agent_of", "general_partner_of", "manager_of"}, obj=o.subject_id)
                if not signers:
                    rows.append({"party_id": None, "capacity": "authorized signer",
                                 "level": "unknown (no evidence of who may act for the entity)",
                                 "institution_verified": False, "basis": o.id})
        for b in _rels(state, BENEFICIARY, obj=a.id):
            rows.append({"party_id": b.subject_id, "capacity": b.predicate.replace("_of", "").replace("_", " "),
                         "level": "none (beneficial designation confers no authority to transact)",
                         "institution_verified": False, "relationship_certainty": b.certainty, "basis": b.id})
        for g in _rels(state, {"authorized_agent_of"}, obj=a.id):
            rows.append({"party_id": g.subject_id, "capacity": "authorized agent", "level": "agent_per_document",
                         "institution_verified": False, "relationship_certainty": g.certainty, "basis": g.id})
        authority[a.id] = rows

    holdings = []
    total = 0.0
    for a in sorted(state.accounts.values(), key=lambda x: x.id):
        lb = _latest_balance(a)
        orels = _rels(state, OWNERSHIP, obj=a.id) or (_rels(state, OWNERSHIP, obj=a.parent_id) if a.parent_id else [])
        owners = [r.subject_id for r in orels]
        bucket = _attribution(state, orels)
        has_children = any(c.parent_id == a.id for c in state.accounts.values())
        counted = not has_children
        if counted and lb:
            total += lb.value
        holdings.append({"account_id": a.id, "value": lb.value if lb else None, "as_of": lb.as_of if lb else None,
                         "owners": owners, "is_aggregate": a.is_aggregate, "parent_id": a.parent_id,
                         "counted_in_total": counted, "attribution": bucket if counted else None,
                         "note": "consolidated view of underlying accounts; excluded to avoid double counting" if has_children
                         else ("marked consolidated but no underlying accounts identified; counted once" if a.is_aggregate else "")})
    return {
        "authority_by_account": authority,
        "balances": {"accounts": holdings, "sum_of_leaf_accounts": round(total, 2),
                     "by_attribution": _bucket_totals(holdings),
                     "note": "Latest reported value per leaf account (consolidated parents excluded); as-of dates differ by statement. "
                             "Includes entity-owned accounts whose household attribution is unverified."},
    }


def _shape(number: str) -> str | None:
    """Regex for numbers printed in the same structured format (needs a letter or separator to avoid noise)."""
    n = number.strip().upper()
    if re.search(r"[X*]", n) or sum(c.isdigit() for c in n) < 5 or not re.search(r"[A-Z \-]", n):
        return None
    parts = []
    for c in n:
        parts.append(r"\d" if c.isdigit() else "[A-Z]" if c.isalpha() else r"\s?" if c == " " else re.escape(c))
    return r"(?<![A-Z0-9])" + "".join(parts) + r"(?![A-Z0-9])"


def _key(n: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", n.upper())


def known_numbers(state: HouseholdState) -> list[str]:
    return [n for a in state.accounts.values() for n in [a.account_number or ""] + [x.value for x in a.number_aliases] if n]


def unextracted_numbers(content, extraction, known: list[str], exclude: list[str]) -> dict[str, list[int]]:
    """Account-like numbers printed in the same format as an extracted account number but not extracted."""
    numbers = known + [n for a in extraction.accounts for n in [a.account_number or ""] + a.other_numbers if n]
    keys = {_key(n) for n in numbers}
    excluded = {_key(n) for n in exclude}
    shapes = {s for a in extraction.accounts if a.account_number and (s := _shape(a.account_number))}
    found: dict[str, list[int]] = defaultdict(list)
    for page in content.pages:
        text = ((page.text_layer or "") + "\n" + (page.ocr_text or "")).upper()
        for shape in shapes:
            for m in re.finditer(shape, text):
                k = _key(m.group(0))
                if k in keys or k in excluded or any(account_numbers_compatible(m.group(0), n) for n in numbers):
                    continue
                if page.number not in found[m.group(0)]:
                    found[m.group(0)].append(page.number)
    return dict(found)


def find_unextracted_accounts(state: HouseholdState, content, extraction, doc_id: str) -> list[dict]:
    """Record numbers still unextracted after the recovery pass as unresolved identifiers and ask about them.
    They are never merged into an existing account, even when printed beside one."""
    doc = state.documents[doc_id]
    found = unextracted_numbers(content, extraction, known_numbers(state), doc.statement_identifiers)
    names = {a.account_name: a.account_number for a in extraction.accounts if a.account_name and a.account_number}
    changes = []
    for number, pages in found.items():
        related = []
        for page in content.pages:
            if page.number not in pages:
                continue
            text = re.sub(r"\s+", " ", (page.text_layer or "") + " " + (page.ocr_text or ""))
            for m in re.finditer(r"\s*".join(re.escape(c) for c in _key(number)), text, re.IGNORECASE):
                window = text[max(0, m.start() - 250):m.end() + 250].upper()
                related += [f"{n} ('{nm}')" for nm, n in names.items()
                            if nm.upper()[:20] in window and f"{n} ('{nm}')" not in related]
        doc.unresolved_identifiers.append({"value": number, "pages": pages, "printed_near_accounts": related})
        qid = _qid(f"unextracted|{doc_id}|{number}")
        if qid in state.questions:
            continue
        near = f" It is printed near {', '.join(related)}; it has NOT been merged with that account." if related else ""
        state.questions[qid] = Question(
            id=qid, kind="missing_information", severity="medium", raised_by_doc=doc_id, related_ids=[],
            sources=[SourceRef(doc_id=doc_id, page=pg, quote=number, method="native_text") for pg in pages],
            question=f"{doc.file_name} prints account-like number '{number}' (pages {', '.join(map(str, pages))}) that "
                     f"matches no account record.{near} Is it a separate account, a former number, or a misprint?")
        changes.append({"action": "question_raised", "target": qid, "detail": state.questions[qid].question,
                        "kind": "missing_information"})
    return changes
