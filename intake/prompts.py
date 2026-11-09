"""Prompt construction for structured fact extraction (stage 2)."""
from __future__ import annotations

import hashlib
import json

from .config import PROMPT_VERSION
from .pdf_extract import DocumentContent
from .state import HouseholdState

SYSTEM_PROMPT = """You are a meticulous document analyst for Ledgerline Wealth, a registered investment adviser.
You read one client document at a time and PROPOSE structured facts about a client household.
Deterministic software will verify every fact against the page text, so precision matters more than coverage.

Rules:
1. Extract only what the document states. Never invent people, entities, accounts, relationships, dates or percentages.
   If something is implied but not stated, either omit it or mark the relationship basis "inferred" and explain in note.
2. Every party, account, identifier, attribute and relationship must carry evidence: the 1-based page number and a SHORT
   verbatim quote (5-25 words) copied exactly from that page's text. Prefer quotes from the plain text layer.
3. Parties: include people and organisations with a legal or financial role relative to the household (account holders,
   owners, grantors, trustees, successor trustees, beneficiaries, spouses, dependents, partnerships/companies that hold
   accounts, and the financial institutions acting as custodian/broker/transfer agent). EXCLUDE witnesses, notaries,
   attorneys, tax preparers, financial advisers/branch staff, regulators, and issuers of securities held.
   Use kind "institution" for banks/brokers/custodians/transfer agents, "company" for other legal entities.
4. Names: give the name exactly as printed; list other spellings of the same party in this document in name_variants.
5. Identifiers: NEVER output a full SSN/ITIN. Replace every digit except the last four with X, keeping the printed
   punctuation and length (e.g. "123-45-6789" -> "XXX-XX-6789"). Report EINs as printed. Report date_of_birth as an
   identifier when stated.
   Use these attribute names when applicable: trust_date (date the trust agreement was signed/dated, YYYY-MM-DD),
   address, governing_law, trust_type, tax_status, formation_state, entity_type, filing_status, tax_year,
   relationship_to_taxpayer. Dates must be YYYY-MM-DD.
6. Accounts: one entry per distinct account or portfolio. account_number is the number printed for it, kept exactly
   (including masking X characters and spaces). Put every other number printed for the SAME account in other_numbers.
   A consolidated / summary portfolio that groups other accounts is_aggregate=true, and each underlying account has
   parent_ref pointing to it. market_value is the closing value for the statement period with value_as_of.
   Include EVERY account explicitly listed (e.g. each row of an "accounts in your portfolio" table), including
   accounts with a zero or blank balance; use market_value 0 when the value printed is 0.00.
   If a consolidated view has no number printed as its account number, set account_number to null. Statement,
   report, page-control or document numbers (often in page headers/footers) are NOT account numbers: list them in
   document.statement_identifiers instead.
   value_basis: statement_valuation for statement closing values; initial_funding for property listed when an
   account or trust was created (e.g. a trust's Schedule A); other for anything else.
   Holdings/positions inside an account (funds, securities, bank deposit sweeps, money market positions) are NOT
   accounts: describe them in the account's holdings_summary.
   registration is the account title exactly as printed (e.g. "JOHN DOE & JANE DOE JT TEN").
7. Relationships (subject predicate object):
   - spouse_of, parent_of (parent -> child), dependent_of (dependent -> taxpayer)
   - grantor_of / trustee_of / successor_trustee_of (person -> trust). A successor trustee is NOT a current trustee;
     use standing "contingent". Grantors are not trustees unless the document names them trustee.
   - beneficiary_of (-> trust), primary_beneficiary_of / contingent_beneficiary_of (-> account), with share_percent.
     Beneficiary designations do NOT confer ownership or authority to transact.
   - owner_of (sole owner -> account or company), joint_owner_of (each joint holder -> account; note JTWROS etc.).
     A trust that holds an account is owner_of that account. Do not state who owns a company unless the document says so.
   - custodian_of / sub_custodian_of (institution -> account). Only for an institution the document names as
     custodian/carrying firm/trustee of the account. A bank that merely receives swept cash (bank deposit or sweep
     program), an affiliate named in disclosures, or an issuer is NOT a custodian of the account.
   - general_partner_of, limited_partner_of, manager_of, member_of, authorized_agent_of only when explicitly stated.
   standing: current | contingent | historical | unknown. basis: explicit when directly stated.
8. Existing records are provided. If a party or account in this document appears to be one of them, put its id in
   suggested_existing_id with a reason. This is only a suggestion; software decides.
9. Use issues for anything a human reviewer should know: inconsistencies inside the document, conflicts with existing
   records (e.g. different dates, numbers or names), illegible or suspicious OCR text, specimen/sample markings.
10. Text marked [OCR] or coming from scanned pages may contain recognition errors (e.g. "Ill" for "III", "OTO" for
   "DTD"). Interpret carefully, and report the doubt as an issue when an identity, ownership or authority fact depends on it.
Return only JSON conforming to the schema."""


def summarize_state(state: HouseholdState) -> str:
    ents = []
    for e in state.entities.values():
        item: dict[str, object] = {"id": e.id, "kind": e.kind, "names": sorted({n.value for n in e.names})[:6]}
        ids = {k: sorted({v.value for v in vals}) for k, vals in e.identifiers.items()}
        if ids:
            item["identifiers"] = ids
        for attr in ("trust_date", "date_of_birth", "address"):
            if attr in e.attributes:
                item[attr] = sorted({v.value for v in e.attributes[attr]})
        ents.append(item)
    accts = []
    for a in state.accounts.values():
        accts.append({
            "id": a.id, "institution": state.label(a.institution_id), "account_number": a.account_number,
            "other_numbers": sorted({n.value for n in a.number_aliases}), "type": a.account_type,
            "is_aggregate": a.is_aggregate, "parent_id": a.parent_id,
        })
    rels = [f"{r.subject_id} {r.predicate} {r.object_id}" for r in state.relationships.values()]
    return json.dumps({"entities": ents, "accounts": accts, "relationships": rels[:200]}, indent=1)


def build_messages(doc: DocumentContent, state: HouseholdState) -> list[dict]:
    parts: list[dict] = []
    header = (f"Document file name: {doc.path.name}\nPages: {doc.page_count}\n\n"
              f"Existing household records (for suggested_existing_id only):\n{summarize_state(state)}\n\n"
              "Document text follows, page by page.")
    parts.append({"type": "text", "text": header})
    for p in doc.pages:
        if p.method == "blank":
            parts.append({"type": "text", "text": f"\n=== PAGE {p.number} (blank) ==="})
            continue
        notes = []
        if p.is_scanned:
            notes.append("scanned page; text is OCR-derived")
        if p.ocr_text:
            notes.append("includes Tesseract OCR output")
        if p.image_png_b64:
            notes.append("page image attached")
        label = f"\n=== PAGE {p.number}" + (f" ({'; '.join(notes)})" if notes else "") + " ===\n"
        parts.append({"type": "text", "text": label + p.combined_text})
        if p.image_png_b64:
            parts.append({"type": "text", "text": f"[Image of page {p.number}]"})
            parts.append({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{p.image_png_b64}"}})
    return [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": parts}]


RECOVERY_PROMPT = """A completeness check found these account-like numbers printed in the document that your extraction
did not include: {numbers}.
Return the SAME JSON schema containing ONLY additions:
- For each number the document explicitly identifies as an account (e.g. a row in an accounts table), add an account
  with a NEW ref (R1, R2, ...), its printed value (0 if 0.00), parent_ref to an existing consolidated ref if it is
  listed under it, evidence, and ownership relationships that reference existing party refs.
- Put numbers that are statement/report/page/document identifiers in document.statement_identifiers.
- For anything else (unclear, possibly a different number for an existing account), add an issue; do NOT
  add it to an existing account's other_numbers.
Do not repeat items already extracted. Copy the document fields from your previous answer."""


def build_recovery_messages(doc: DocumentContent, state: HouseholdState, first_json: str, numbers: list[str]) -> list[dict]:
    return build_messages(doc, state) + [
        {"role": "assistant", "content": first_json},
        {"role": "user", "content": RECOVERY_PROMPT.format(numbers=", ".join(numbers))},
    ]


PROMPT_DIGEST = hashlib.sha256(
    json.dumps([PROMPT_VERSION, SYSTEM_PROMPT, RECOVERY_PROMPT], ensure_ascii=True).encode()
).hexdigest()[:16]
