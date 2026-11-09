"""Human-readable rendering of household state for the `entities` command."""
from __future__ import annotations

from collections import defaultdict

from .state import HouseholdState, SourceRef

METHOD_TAG = {"native_text": "", "ocr": " [OCR]", "vision_only": " [image]", "unverified": " [UNVERIFIED]", "derived": " [derived]"}


def _src(state: HouseholdState, sources: list[SourceRef], limit: int = 4) -> str:
    seen, out = set(), []
    for s in sources:
        d = state.documents.get(s.doc_id)
        tag = f"{d.file_name if d else s.doc_id} p.{s.page}{METHOD_TAG.get(s.method, '')}"
        if tag not in seen:
            seen.add(tag)
            out.append(tag)
    more = f" +{len(out) - limit} more" if len(out) > limit else ""
    return "; ".join(out[:limit]) + more if out else "no source"


def render(state: HouseholdState) -> str:
    L: list[str] = []
    w = L.append
    rels_by: dict[str, list] = defaultdict(list)
    for r in state.relationships.values():
        rels_by[r.subject_id].append(r)
        rels_by[r.object_id].append(r)

    w(f"HOUSEHOLD RECORDS — {len(state.documents)} documents, {len(state.entities)} parties, "
      f"{len(state.accounts)} accounts, {len(state.relationships)} relationships, "
      f"{sum(q.status == 'open' for q in state.questions.values())} open questions\n")

    titles = {"person": "PEOPLE", "trust": "TRUSTS", "company": "COMPANIES / LEGAL ENTITIES", "institution": "FINANCIAL INSTITUTIONS"}
    for kind, title in titles.items():
        ents = [e for e in state.entities.values() if e.kind == kind]
        if not ents:
            continue
        w(f"== {title} ==")
        for e in sorted(ents, key=lambda x: x.id):
            flag = "  (PROVISIONAL — identity unconfirmed)" if e.status == "provisional" else ""
            w(f"* {e.display_name}  [{e.id}]{flag}")
            variants = sorted({n.value for n in e.names} - {e.display_name})
            if variants and kind != "institution":
                w(f"    also written: {', '.join(variants)}")
            for k, vals in e.identifiers.items():
                w(f"    {k}: " + " | ".join(f"{v.value} ({_src(state, v.sources, 2)})" for v in vals))
            for k, vals in e.attributes.items():
                disputed = len({v.normalized for v in vals}) > 1 and f"conflict:{e.id}:{k}" in state.conflicts
                w(f"    {k}{' (DISPUTED)' if disputed else ''}: " + " | ".join(f"{v.value} ({_src(state, v.sources, 2)})" for v in vals))
            if kind != "institution":
                w(f"    sources: {_src(state, e.sources)}")
        w("")

    w("== ACCOUNTS (consolidated portfolios shown with underlying accounts) ==")
    children = defaultdict(list)
    for a in state.accounts.values():
        children[a.parent_id].append(a)

    def show(a, depth):
        pad = "    " * depth
        vals = [b for b in a.balances if b.kind == "statement_valuation"]
        lb = max(vals, key=lambda b: b.as_of or "", default=None)
        bal = f"{lb.value:,.2f} as of {lb.as_of}" if lb else "no statement valuation"
        for b in a.balances:
            if b.kind != "statement_valuation":
                bal += f"; {b.kind.replace('_', ' ')}: {b.value:,.2f} ({b.as_of}, not a current valuation)"
        agg = (" CONSOLIDATED VIEW (not counted in totals)" if children.get(a.id)
               else (" (marked consolidated; no underlying accounts identified)" if a.is_aggregate else ""))
        prov = " (PROVISIONAL)" if a.status == "provisional" else ""
        w(f"{pad}* {state.label(a.id)}  [{a.id}]{agg}{prov}")
        w(f"{pad}    type: {a.account_type}; value: {bal}")
        if a.number_aliases:
            w(f"{pad}    other numbers: {', '.join(n.value for n in a.number_aliases)}")
        for reg in a.registrations:
            w(f"{pad}    registration: \"{reg.value}\" ({_src(state, reg.sources, 2)})")
        for row in state.derived.get("authority_by_account", {}).get(a.id, []):
            who = state.label(row["party_id"]) if row.get("party_id") else "(unknown)"
            w(f"{pad}    - {row['capacity']}: {who} — authority: {row['level']}; institution-verified: no"
              + (f"; evidence: {row['relationship_certainty']}" if row.get("relationship_certainty") else ""))
        w(f"{pad}    sources: {_src(state, a.sources)}")
        for c in sorted(children.get(a.id, []), key=lambda x: x.id):
            show(c, depth + 1)

    for a in sorted(children.get(None, []), key=lambda x: x.id):
        show(a, 0)
    bal = state.derived.get("balances", {})
    if bal:
        w("\n  VALUES (latest statement valuation per leaf account; consolidated parents excluded; NOT a point-in-time total)")
        w(f"  All identified accounts: {bal.get('sum_of_leaf_accounts', 0):,.2f}")
        for row in bal.get("by_attribution", {}).values():
            dates = row["as_of_dates"]
            span = f"as of {dates[0]}" + (f" to {dates[-1]}" if len(dates) > 1 else "") if dates else "undated"
            w(f"    - {row['label']}: {row['total']:,.2f} ({len(row['accounts'])} account(s), {span})")
        documented = bal.get("by_attribution", {}).get("household_persons_documented", {}).get("total", 0)
        w(f"  Documented household-owned value: {documented:,.2f}. Other buckets are owned by separate legal owners or "
          "depend on open review questions; they are not verified household wealth.")
    w("")

    w("== RELATIONSHIPS ==")
    for r in sorted(state.relationships.values(), key=lambda r: (r.predicate, r.subject_id, r.object_id)):
        extra = []
        if r.share_percent is not None:
            extra.append(f"{r.share_percent:g}%")
        if r.standing not in ("unknown", "current"):
            extra.append(r.standing)
        if r.effective_date:
            extra.append(f"effective {r.effective_date}")
        extra.append(r.certainty)
        w(f"* {state.label(r.subject_id)} --{r.predicate}--> {state.label(r.object_id)}  ({', '.join(extra)})")
        w(f"    evidence: {_src(state, r.sources, 3)}")
    w("")

    w("== CONFLICTS ==")
    if not state.conflicts:
        w("(none)")
    for c in state.conflicts.values():
        w(f"* {state.label(c.subject_id)} — {c.field}:")
        for v in c.values:
            w(f"    '{v.value}'  ({_src(state, v.sources, 3)})")
    w("")

    w("== OPEN QUESTIONS FOR HUMAN REVIEW ==")
    order = {"high": 0, "medium": 1, "low": 2}
    open_q = sorted((q for q in state.questions.values() if q.status == "open"), key=lambda q: (order[q.severity], q.kind, q.id))
    if not open_q:
        w("(none)")
    for q in open_q:
        w(f"* [{q.severity.upper()}] ({q.kind}) {q.question}  [{q.id}]")
        if q.details:
            w(f"    {q.details}")
        if q.sources:
            w(f"    evidence: {_src(state, q.sources, 3)}")
    resolved = [q for q in state.questions.values() if q.status == "resolved"]
    if resolved:
        w(f"\n({len(resolved)} question(s) auto-resolved by later evidence)")
    w("")

    w("== DOCUMENTS ==")
    for d in sorted(state.documents.values(), key=lambda d: d.ingest_sequence):
        w(f"* {d.file_name} [{d.id}] {d.document_type}: {d.title}"
          + (" (SPECIMEN/SAMPLE)" if d.is_specimen_or_sample else ""))
        if d.ocr_pages:
            w(f"    OCR-derived pages: {d.ocr_pages}; page images sent to model: {d.vision_pages}")
    return "\n".join(L)
