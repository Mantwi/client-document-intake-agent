from helpers import ev, extraction, make_doc, person, rel

from intake.checks import compute_derived, run_integrity_checks
from intake.reconcile import Reconciler
from intake.state import HouseholdState

AGREEMENT = make_doc("agreement.pdf", [
    ("Trust Agreement dated April 12, 2019 between John D. Smith III and Jane S. Smith, Grantors, of 1 Elm St Atlanta GA, "
    "and Jordan A. Smith, Trustee. The Smith Family Trust. Margaret E. Caldwell shall serve as successor trustee "
    "if the trustee is unable or unwilling to serve. Assets at Acme Securities portfolio XXX-XX000-2 in the name of the Trust.")
])


def acct(state, number):
    return next(a.id for a in state.accounts.values() if a.account_number == number)


def ingest(state, doc, x):
    doc_id = f"doc-{doc.sha256[:12]}"
    from intake.state import DocumentRecord
    state.documents[doc_id] = DocumentRecord(id=doc_id, sha256=doc.sha256, file_name=doc.path.name, path=str(doc.path),
                                             document_type=x.document.document_type, title="t", page_count=doc.page_count,
                                             ingest_sequence=len(state.documents) + 1)
    changes = Reconciler(state, doc, x, doc_id).run().items
    changes += run_integrity_checks(state, doc_id)
    state.derived = compute_derived(state)
    return changes


def agreement_extraction():
    return extraction("trust_agreement", parties=[
        person("P1", "John D. Smith III", "John D. Smith III and Jane S. Smith, Grantors",
               attributes=[{"name": "address", "value": "1 Elm St Atlanta GA", "evidence": [{"page": 1, "quote": "of 1 Elm St Atlanta GA"}]}]),
        person("P2", "Jane S. Smith", "John D. Smith III and Jane S. Smith, Grantors"),
        person("P3", "Jordan A. Smith", "and Jordan A. Smith, Trustee"),
        person("P4", "Margaret E. Caldwell", "Margaret E. Caldwell shall serve as successor trustee"),
        {"ref": "T1", "kind": "trust", "name": "The Smith Family Trust", "evidence": [{"page": 1, "quote": "The Smith Family Trust"}],
         "attributes": [{"name": "trust_date", "value": "2019-04-12", "evidence": [{"page": 1, "quote": "Trust Agreement dated April 12, 2019"}]}]},
        {"ref": "I1", "kind": "institution", "name": "Acme Securities", "evidence": [{"page": 1, "quote": "Acme Securities"}]},
    ], accounts=[{"ref": "A1", "institution": "Acme Securities", "account_number": "XXX-XX000-2", "account_type": "custodial",
                  "evidence": [{"page": 1, "quote": "Acme Securities portfolio XXX-XX000-2 in the name of the Trust"}]}],
        relationships=[
        rel("P1", "grantor_of", "T1", "John D. Smith III and Jane S. Smith, Grantors"),
        rel("P2", "grantor_of", "T1", "John D. Smith III and Jane S. Smith, Grantors"),
        rel("P3", "trustee_of", "T1", "and Jordan A. Smith, Trustee", standing="current"),
        rel("P4", "successor_trustee_of", "T1", "Margaret E. Caldwell shall serve as successor trustee", standing="current"),
        rel("T1", "owner_of", "A1", "in the name of the Trust"),
        rel("P1", "spouse_of", "P2", "John D. Smith III and Jane S. Smith"),
    ])


def base_state():
    s = HouseholdState()
    ingest(s, AGREEMENT, agreement_extraction())
    return s


def test_grantors_trustee_and_successor_are_distinct():
    s = base_state()
    preds = {(r.subject_id, r.predicate) for r in s.relationships.values()}
    assert ("person:john-d-smith-iii", "grantor_of") in preds and ("person:jane-s-smith", "grantor_of") in preds
    assert ("person:jordan-a-smith", "trustee_of") in preds
    assert ("person:john-d-smith-iii", "trustee_of") not in preds
    succ = next(r for r in s.relationships.values() if r.predicate == "successor_trustee_of")
    assert succ.standing == "contingent"  # forced even though model said "current"


def test_authority_levels_never_institution_verified():
    s = base_state()
    rows = s.derived["authority_by_account"][acct(s, "XXX-XX000-2")]
    trustee = next(r for r in rows if r["capacity"] == "trustee")
    assert trustee["level"] == "trust_instrument_power" and trustee["institution_verified"] is False
    succ = next(r for r in rows if r["capacity"] == "successor trustee")
    assert succ["level"].startswith("none_currently")
    assert any(q.kind == "authority" for q in s.questions.values())


def test_evidence_methods_and_source_pages():
    s = base_state()
    rel_ = s.relationships["trustee_of:person:jordan-a-smith->trust:the-smith-family-trust"]
    assert rel_.sources[0].method == "native_text" and rel_.sources[0].page == 1
    assert rel_.certainty == "confirmed"


STATEMENT_TEXT = ("Acme Securities statement. SMITH FAMILY TRUST DTD 12/19/2014 JORDAN A SMITH TTEE "
                  "Portfolio No. XXX-XX000-2 Market value 1,000.00 Jordan A. Smith 9 Oak Ave")


def statement_extraction(with_owner=True, number="XXX-XX000-2"):
    rels = [rel("P1", "trustee_of", "T1", "JORDAN A SMITH TTEE")]
    if with_owner:
        rels.append(rel("T1", "owner_of", "A1", "SMITH FAMILY TRUST DTD 12/19/2014"))
    return extraction(parties=[
        person("P1", "Jordan A. Smith", "Jordan A. Smith 9 Oak Ave"),
        {"ref": "T1", "kind": "trust", "name": "SMITH FAMILY TRUST", "evidence": [{"page": 1, "quote": "SMITH FAMILY TRUST DTD 12/19/2014"}]},
    ], accounts=[{"ref": "A1", "institution": "Acme Securities", "account_number": number, "account_type": "trust_account",
                  "registration": "SMITH FAMILY TRUST DTD 12/19/2014 JORDAN A SMITH TTEE", "market_value": 1000.0,
                  "value_as_of": "2025-10-31", "evidence": [{"page": 1, "quote": "Portfolio No. XXX-XX000-2"}]}],
        relationships=rels)


def test_trust_date_conflict_preserved_and_ids_stable():
    s = base_state()
    ids_before = set(s.entities) | set(s.accounts)
    ingest(s, make_doc("stmt.pdf", [STATEMENT_TEXT]), statement_extraction())
    assert ids_before <= set(s.entities) | set(s.accounts)
    assert len([e for e in s.entities.values() if e.kind == "trust"]) == 1
    assert len(s.accounts) == 1  # masked number + institution + same trust owner -> same account
    trust = s.entities["trust:the-smith-family-trust"]
    assert {c.normalized for c in trust.attributes["trust_date"]} == {"2019-04-12", "2014-12-19"}
    conflict = s.conflicts["conflict:trust:the-smith-family-trust:trust_date"]
    assert s.questions[conflict.question_id].severity == "high"
    rows = s.derived["authority_by_account"][acct(s, "XXX-XX000-2")]
    trustee = next(r for r in rows if r["capacity"] == "trustee")
    assert trustee["level"] == "trust_instrument_power+named_on_account_registration"
    assert trustee["institution_verified"] is False


def test_masked_number_alone_does_not_merge_accounts():
    s = base_state()
    x = statement_extraction(with_owner=False)
    x.parties = [p for p in x.parties if p.kind != "trust"]
    x.relationships = []
    ingest(s, make_doc("stmt2.pdf", [STATEMENT_TEXT]), x)
    assert len(s.accounts) == 2
    new = next(a for a in s.accounts.values() if a.status == "provisional")
    assert any(q.kind == "identity" and new.id in q.related_ids for q in s.questions.values())


def test_similar_name_without_corroboration_is_not_merged():
    s = base_state()
    doc = make_doc("letter.pdf", ["Account 777 at Other Bank owned by John D. Smith"])
    ingest(s, doc, extraction(parties=[person("P1", "John D. Smith", "owned by John D. Smith")],
                              accounts=[{"ref": "A1", "institution": "Other Bank", "account_number": "777",
                                         "account_type": "brokerage", "evidence": [{"page": 1, "quote": "Account 777"}]}],
                              relationships=[rel("P1", "owner_of", "A1", "owned by John D. Smith")]))
    johns = [e for e in s.entities.values() if e.kind == "person" and e.display_name.startswith("John")]
    assert len(johns) == 2 and any(e.status == "provisional" for e in johns)
    assert any(q.kind == "identity" for q in s.questions.values())


def test_missing_suffix_merges_with_corroborating_evidence():
    s = base_state()
    doc = make_doc("rj.pdf", ["JOHN D.SMITH & JANE S. SMITH JT/WROS 1 Elm St Atlanta GA Account 12345678"])
    x = extraction(parties=[
        person("P1", "JOHN D.SMITH", "JOHN D.SMITH & JANE S. SMITH JT/WROS",
               attributes=[{"name": "address", "value": "1 Elm St Atlanta GA", "evidence": [{"page": 1, "quote": "1 Elm St Atlanta GA"}]}]),
        person("P2", "JANE S. SMITH", "JOHN D.SMITH & JANE S. SMITH JT/WROS")],
        accounts=[{"ref": "A1", "institution": "RJ", "account_number": "12345678", "account_type": "joint_brokerage",
                   "evidence": [{"page": 1, "quote": "Account 12345678"}]}],
        relationships=[rel("P1", "joint_owner_of", "A1", "JOHN D.SMITH & JANE S. SMITH JT/WROS"),
                       rel("P2", "joint_owner_of", "A1", "JOHN D.SMITH & JANE S. SMITH JT/WROS")])
    ingest(s, doc, x)
    assert len([e for e in s.entities.values() if e.kind == "person"]) == 4
    john = s.entities["person:john-d-smith-iii"]
    assert "JOHN D.SMITH" in {n.value for n in john.names}
    assert any("suffix" in r for h in john.match_history for r in h["reasons"])


def test_beneficiaries_have_no_authority_and_company_needs_controller():
    s = base_state()
    doc = make_doc("ira.pdf", [("Roth IRA 000L0001 owner John D. Smith III 1 Elm St Atlanta GA. Primary beneficiary Jane S. Smith 100%. "
                               "Statement for Smith Holdings, LP account 999 at Acme Securities")])
    x = extraction(parties=[
        person("P1", "John D. Smith III", "owner John D. Smith III"),
        person("P2", "Jane S. Smith", "Primary beneficiary Jane S. Smith 100%"),
        {"ref": "C1", "kind": "company", "name": "Smith Holdings, LP", "evidence": [{"page": 1, "quote": "Statement for Smith Holdings, LP"}]}],
        accounts=[{"ref": "A1", "institution": "Acme Securities", "account_number": "000L0001", "account_type": "roth_ira",
                   "evidence": [{"page": 1, "quote": "Roth IRA 000L0001"}]},
                  {"ref": "A2", "institution": "Acme Securities", "account_number": "999", "account_type": "brokerage",
                   "evidence": [{"page": 1, "quote": "account 999 at Acme Securities"}]}],
        relationships=[rel("P1", "owner_of", "A1", "owner John D. Smith III"),
                       rel("P2", "primary_beneficiary_of", "A1", "Primary beneficiary Jane S. Smith 100%", share_percent=100),
                       rel("C1", "owner_of", "A2", "Statement for Smith Holdings, LP")])
    ingest(s, doc, x)
    rows = s.derived["authority_by_account"][acct(s, "000L0001")]
    jane = next(r for r in rows if r["party_id"] == "person:jane-s-smith")
    assert jane["level"].startswith("none") and jane["capacity"] == "primary beneficiary"
    assert not any(r.predicate in ("owner_of", "joint_owner_of") and r.subject_id == "person:jane-s-smith"
                   for r in s.relationships.values())
    company = next(e for e in s.entities.values() if e.kind == "company")
    assert not [r for r in s.relationships.values() if r.object_id == company.id]
    assert any(q.kind == "missing_information" and company.id in q.related_ids and q.status == "open"
               for q in s.questions.values())


def test_consolidated_portfolio_not_double_counted():
    s = HouseholdState()
    doc = make_doc("ubs.pdf", [("Consolidated 9,000.00 Account 1T 111 6,000.00 Account 2T 222 3,000.00 "
                               "JOHN DOE JTWROS JANE DOE JTWROS")])
    acct = lambda ref, num, val, **kw: {"ref": ref, "institution": "UBS", "account_number": num, "account_type": "joint_brokerage",
                                        "market_value": val, "value_as_of": "2025-10-31",
                                        "evidence": [{"page": 1, "quote": f"Account {num}"}], **kw}
    x = extraction(parties=[person("P1", "John Doe", "JOHN DOE JTWROS"), person("P2", "Jane Doe", "JANE DOE JTWROS")],
                   accounts=[{"ref": "A0", "institution": "UBS", "account_number": "CONSOL", "account_type": "consolidated_portfolio",
                              "is_aggregate": True, "market_value": 9000.0, "value_as_of": "2025-10-31",
                              "evidence": [{"page": 1, "quote": "Consolidated 9,000.00"}]},
                             acct("A1", "1T 111", 6000.0, parent_ref="A0"), acct("A2", "2T 222", 3000.0, parent_ref="A0")],
                   relationships=[rel(p, "joint_owner_of", a, f"{n} JTWROS") for p, n in (("P1", "JOHN DOE"), ("P2", "JANE DOE"))
                                  for a in ("A1", "A2")])
    ingest(s, doc, x)
    assert s.derived["balances"]["sum_of_leaf_accounts"] == 9000.0
    assert sum(1 for a in s.accounts.values() if a.parent_id) == 2
    assert not any("aggregate-mismatch" in q.question for q in s.questions.values())


def test_ocr_only_ownership_is_marked_uncertain():
    s = HouseholdState()
    doc = make_doc("scan.pdf", ["Holder John Q Public Holder Account C000111 Shares 10"], scanned={1})
    x = extraction("transfer_agent_statement", parties=[person("P1", "John Q Public", "Holder John Q Public")],
                   accounts=[{"ref": "A1", "institution": "Transfer Co", "account_number": "C000111",
                              "account_type": "transfer_agent_plan", "evidence": [{"page": 1, "quote": "Holder Account C000111"}]}],
                   relationships=[rel("P1", "owner_of", "A1", "Holder John Q Public")])
    ingest(s, doc, x)
    r = next(r for r in s.relationships.values() if r.predicate == "owner_of")
    assert r.certainty == "ocr_dependent" and r.sources[0].method == "ocr"
    assert any(q.kind == "ocr_verification" for q in s.questions.values())


def test_invalid_relationships_and_fabricated_quotes_rejected_or_flagged():
    s = HouseholdState()
    doc = make_doc("x.pdf", ["Alice B Jones is trustee of the Jones Trust"])
    x = extraction(parties=[person("P1", "Alice B Jones", "Alice B Jones is trustee"),
                            {"ref": "T1", "kind": "trust", "name": "Jones Trust", "evidence": [{"page": 1, "quote": "the Jones Trust"}]}],
                   relationships=[rel("T1", "spouse_of", "P1", "Alice B Jones"),
                                  rel("P1", "trustee_of", "T1", "this sentence does not appear anywhere at all"),
                                  rel("P1", "grantor_of", "NOPE", "x")])
    changes = ingest(s, doc, x)
    assert not any(r.predicate == "spouse_of" for r in s.relationships.values())
    assert sum(1 for c in changes if c["action"] == "rejected") == 2
    t = next(r for r in s.relationships.values() if r.predicate == "trustee_of")
    assert t.certainty == "unverified"


def test_parties_without_any_role_are_ignored():
    s = base_state()
    doc = make_doc("stmt3.pdf", ["Your Financial Advisor: Pat Q Advisor. Issuer Mega Oil Corp"])
    changes = ingest(s, doc, extraction(parties=[person("P1", "Pat Q Advisor", "Your Financial Advisor: Pat Q Advisor"),
                                                 {"ref": "C1", "kind": "company", "name": "Mega Oil Corp",
                                                  "evidence": [{"page": 1, "quote": "Issuer Mega Oil Corp"}]}]))
    assert not any("advisor" in e.id or "mega" in e.id for e in s.entities.values())
    assert sum(1 for c in changes if c["action"] == "ignored") == 2


def test_unextracted_account_numbers_are_flagged():
    from intake.checks import find_unextracted_accounts
    s = HouseholdState()
    doc = make_doc("ubs2.pdf", ["Account 1T 11111 39 value 5.00. Account 3T 33333 39 value 0.00. Phone 555 1234"])
    x = extraction(parties=[person("P1", "Ann Lee", "Ann Lee")], accounts=[
        {"ref": "A1", "institution": "UBS", "account_number": "1T 11111 39", "account_type": "brokerage",
         "evidence": [{"page": 1, "quote": "Account 1T 11111 39"}]}],
        relationships=[rel("P1", "owner_of", "A1", "Ann Lee")])
    ingest(s, doc, x)
    changes = find_unextracted_accounts(s, doc, x, next(iter(s.documents)))
    assert len(changes) == 1 and "3T 33333 39" in changes[0]["detail"]


def _ubs_like(stmt_id="RPT0001234", with_third=True):
    rows = "Account number 1T 111 Growth 6,000.00 Account number 2T 222 Alts 3,000.00"
    rows += " Account number 3T 333 Liquidity 0.00" if with_third else ""
    doc = make_doc("ubs.pdf", [f"{stmt_id} Summary of your portfolio 9,000.00 {rows} JOHN DOE JTWROS JANE DOE JTWROS"])
    accts = [{"ref": "A0", "institution": "UBS", "account_number": stmt_id, "account_type": "consolidated_portfolio",
              "is_aggregate": True, "market_value": 9000.0, "value_as_of": "2025-10-31",
              "evidence": [{"page": 1, "quote": "Summary of your portfolio 9,000.00"}]}]
    for ref, num, val in (("A1", "1T 111", 6000.0), ("A2", "2T 222", 3000.0)) + ((("A3", "3T 333", 0.0),) if with_third else ()):
        accts.append({"ref": ref, "institution": "UBS", "account_number": num, "account_type": "joint_brokerage",
                      "market_value": val, "value_as_of": "2025-10-31", "parent_ref": "A0",
                      "evidence": [{"page": 1, "quote": f"Account number {num}"}]})
    x = extraction("consolidated_statement",
                   parties=[person("P1", "John Doe", "JOHN DOE JTWROS"), person("P2", "Jane Doe", "JANE DOE JTWROS")],
                   accounts=accts,
                   relationships=[rel(p, "joint_owner_of", "A0", f"{n} JTWROS") for p, n in (("P1", "JOHN DOE"), ("P2", "JANE DOE"))])
    return doc, x


def test_unlabeled_consolidated_number_becomes_statement_identifier():
    s = HouseholdState()
    doc, x = _ubs_like()
    rec = Reconciler(s, doc, x, "doc-1")
    s.documents["doc-1"] = __import__("intake.state", fromlist=["DocumentRecord"]).DocumentRecord(
        id="doc-1", sha256="x", file_name="ubs.pdf", path="ubs.pdf", document_type="consolidated_statement", title="t", page_count=1)
    rec.run()
    port = next(a for a in s.accounts.values() if a.is_aggregate)
    assert port.account_number is None and port.id.startswith("portfolio:")
    assert "RPT0001234" in rec.statement_identifiers
    assert not any(a.account_number == "RPT0001234" for a in s.accounts.values())
    # zero-balance underlying account is a real record and does not distort totals
    zero = s.accounts[acct(s, "3T 333")]
    assert zero.parent_id == port.id and zero.balances[0].value == 0.0
    s.derived = compute_derived(s)
    assert s.derived["balances"]["sum_of_leaf_accounts"] == 9000.0


def test_unnumbered_portfolio_matches_across_documents_only_via_same_children():
    s = HouseholdState()
    ingest(s, *_ubs_like("RPT1"))
    doc2, x2 = _ubs_like("RPT2")
    ingest(s, make_doc("ubs-nov.pdf", [doc2.pages[0].text_layer]), x2)
    assert sum(1 for a in s.accounts.values() if a.is_aggregate) == 1
    assert len(s.accounts) == 4


def test_trust_schedule_value_is_initial_funding_not_a_balance():
    s = HouseholdState()
    x = agreement_extraction()
    x.accounts[0].market_value, x.accounts[0].value_as_of = 231010.0, "2019-04-12"
    ingest(s, AGREEMENT, x)
    a = s.accounts[acct(s, "XXX-XX000-2")]
    assert [b.kind for b in a.balances] == ["initial_funding"]
    row = next(h for h in s.derived["balances"]["accounts"] if h["account_id"] == a.id)
    assert row["value"] is None and s.derived["balances"]["sum_of_leaf_accounts"] == 0


def test_totals_separate_household_trust_and_unresolved_entity_values():
    s = HouseholdState()
    ingest(s, AGREEMENT, agreement_extraction())
    doc = make_doc("stmt.pdf", [("Acme Securities Account 777 SMITH HOLDINGS LP 500.00 Account XXX-XX000-2 Trust 200.00 "
                                 "Account 888 JOHN D SMITH III 100.00")])
    x = extraction(parties=[{"ref": "C1", "kind": "company", "name": "Smith Holdings LP", "evidence": [{"page": 1, "quote": "SMITH HOLDINGS LP"}]},
                            {"ref": "T1", "kind": "trust", "name": "The Smith Family Trust", "evidence": [{"page": 1, "quote": "Trust"}]},
                            person("P1", "John D. Smith III", "JOHN D SMITH III")],
                   accounts=[{"ref": f"A{n}", "institution": "Acme Securities", "account_number": num, "account_type": "brokerage",
                              "market_value": v, "value_as_of": "2025-10-31", "evidence": [{"page": 1, "quote": f"Account {num}"}]}
                             for n, num, v in ((1, "777", 500.0), (2, "XXX-XX000-2", 200.0), (3, "888", 100.0))],
                   relationships=[rel("C1", "owner_of", "A1", "SMITH HOLDINGS LP"), rel("T1", "owner_of", "A2", "Trust"),
                                  rel("P1", "owner_of", "A3", "JOHN D SMITH III")])
    ingest(s, doc, x)
    by = s.derived["balances"]["by_attribution"]
    assert by["entity_owned_ownership_unresolved"]["total"] == 500.0
    assert by["trust_owned"]["total"] == 200.0
    assert by["household_persons_documented"]["total"] == 100.0
    assert by["household_persons_documented"]["as_of_dates"] == ["2025-10-31"]
    assert s.derived["balances"]["sum_of_leaf_accounts"] == 800.0


def test_dropped_prefix_restored_and_duplicate_valuation_withheld():
    s = HouseholdState()
    doc = make_doc("ta.pdf", [("Holder Account Number C0000111 JOHN Q PUBLIC 10.00 Account 1T 111 Growth 500.00 "
                               "Account 4T 999 Growth 500.00")])
    x = extraction("transfer_agent_statement", parties=[person("P1", "John Q Public", "JOHN Q PUBLIC")], accounts=[
        {"ref": "A1", "institution": "TA Co", "account_number": "0000111", "account_type": "transfer_agent_plan",
         "market_value": 10.0, "value_as_of": "2025-06-10", "evidence": [{"page": 1, "quote": "Holder Account Number C0000111"}]},
        {"ref": "A2", "institution": "TA Co", "account_number": "1T 111", "account_type": "brokerage",
         "market_value": 500.0, "value_as_of": "2025-06-10", "evidence": [{"page": 1, "quote": "Account 1T 111"}]},
        {"ref": "A3", "institution": "TA Co", "account_number": "4T 999", "account_type": "brokerage",
         "market_value": 500.0, "value_as_of": "2025-06-10", "evidence": [{"page": 1, "quote": "Account 4T 999"}]}],
        relationships=[rel("P1", "owner_of", a, "JOHN Q PUBLIC") for a in ("A1", "A2", "A3")])
    x.document.statement_identifiers = ["C0000111"]
    ingest(s, doc, x)
    numbers = {a.account_number for a in s.accounts.values()}
    assert numbers == {"C0000111", "1T 111"}  # 4T 999 is neither created nor merged into 1T 111
    assert s.derived["balances"]["sum_of_leaf_accounts"] == 510.0


def test_recovery_merge_accepts_only_targeted_numbers():
    from intake.schemas import merge_extractions
    acct = {"institution": "Acme", "account_type": "brokerage", "evidence": [{"page": 1, "quote": "x"}]}
    first = extraction(accounts=[{**acct, "ref": "A1", "account_number": "1T 111", "market_value": 5.0}])
    extra = extraction(accounts=[{**acct, "ref": "R1", "account_number": "3T 333", "market_value": 0.0},
                                 {**acct, "ref": "R2", "account_number": "747000111"},
                                 {**acct, "ref": "R3", "account_number": "FM 4T 111 4100"},
                                 {**acct, "ref": "R4", "account_number": "1T 111"},
                                 {**acct, "ref": "R5", "account_number": None}])
    merged = merge_extractions(first, extra, ["3T 333"])
    assert [a.account_number for a in merged.accounts] == ["1T 111", "3T 333"]
    assert sum("not one of the numbers asked about" in i.description for i in merged.issues) == 2


def _one_account(number, quote):
    return extraction(accounts=[{"ref": "A1", "institution": "Acme", "account_number": number, "account_type": "brokerage",
                                 "market_value": 10.0, "value_as_of": "2025-06-10", "evidence": [{"page": 1, "quote": quote}]}])


def test_text_layer_prefix_outranks_ocr_reading():
    doc = make_doc("ta.pdf", ["Holder Account Number C0000111 JOHN Q PUBLIC 10.00"])
    doc.pages[0].ocr_text = "Holder Account Number 0000111 JOHN Q PUBLIC 10.00"
    s = HouseholdState()
    ingest(s, doc, _one_account("0000111", "Holder Account Number C0000111"))
    (a,) = s.accounts.values()
    assert a.account_number == "C0000111"
    assert "0000111" in [x.value for x in a.number_aliases]


def test_masked_and_full_forms_in_same_document_give_one_stable_record():
    text = "Portfolio No: XXX-XX000-3 Summary PORTFOLIO NUMBER 111-00000-3 Total 10.00"
    ids = []
    for given in ("XXX-XX000-3", "111-00000-3"):
        s = HouseholdState()
        ingest(s, make_doc("st.pdf", [text]), _one_account(given, "Portfolio No: XXX-XX000-3"))
        (a,) = s.accounts.values()
        assert a.account_number == "111-00000-3"
        assert "XXX-XX000-3" in [x.value for x in a.number_aliases]
        ids.append(a.id)
    assert ids[0] == ids[1]


def test_masked_number_with_ambiguous_full_forms_is_left_masked():
    s = HouseholdState()
    doc = make_doc("st.pdf", ["Portfolio No: XXX-XX000-3 accounts 111-00000-3 and 999-00000-3"])
    ingest(s, doc, _one_account("XXX-XX000-3", "Portfolio No: XXX-XX000-3"))
    (a,) = s.accounts.values()
    assert a.account_number == "XXX-XX000-3"


def test_completed_portfolio_number_is_not_demoted_to_statement_identifier():
    s = HouseholdState()
    doc = make_doc("st.pdf", ["Portfolio No: XXX-XX000-5 PORTFOLIO NUMBER : BASE CURRENCY 555-00000-5 US DOLLAR"])
    x = extraction(accounts=[{"ref": "A1", "institution": "Acme", "account_number": "XXX-XX000-5", "is_aggregate": True,
                              "account_type": "brokerage", "market_value": 10.0, "value_as_of": "2025-06-10",
                              "evidence": [{"page": 1, "quote": "Portfolio No: XXX-XX000-5"}]}])
    x.document.statement_identifiers = ["555-00000-5"]
    ingest(s, doc, x)
    (a,) = s.accounts.values()
    assert a.account_number == "555-00000-5"
    assert "XXX-XX000-5" in [n.value for n in a.number_aliases]
    (d,) = s.documents.values()
    assert "555-00000-5" not in d.statement_identifiers


def test_deposit_sweep_bank_is_not_recorded_as_custodian():
    s = HouseholdState()
    text = ("Acme Securities LLC, custodian. Portfolio No: 123-45 Total 10.00. This is a bank deposit with Acme Bank USA, "
            "member FDIC, and is not cash held in your account.")
    inst = [{"ref": "I1", "kind": "institution", "name": "Acme Securities LLC", "evidence": ev(1, "Acme Securities LLC")},
            {"ref": "I2", "kind": "institution", "name": "Acme Bank USA", "evidence": ev(1, "Acme Bank USA")}]
    x = extraction(parties=inst, accounts=[{"ref": "A1", "institution": "Acme Securities LLC", "account_number": "123-45",
                                            "account_type": "brokerage", "market_value": 10.0, "value_as_of": "2025-06-10",
                                            "evidence": ev(1, "Portfolio No: 123-45")}],
                   relationships=[rel("I1", "custodian_of", "A1", "Acme Securities LLC, custodian"),
                                  rel("I2", "custodian_of", "A1", "This is a bank deposit with Acme Bank USA, member FDIC")])
    ingest(s, make_doc("st.pdf", [text]), x)
    custodians = {s.entities[r.subject_id].display_name for r in s.relationships.values() if r.predicate == "custodian_of"}
    assert custodians == {"Acme Securities LLC"}


def test_inverted_parent_relationship_is_rejected():
    s = HouseholdState()
    doc = make_doc("1040.pdf", ["John Q Public and Mary Public. Dependents: Ann Public, daughter"])
    x = extraction("tax_return", parties=[person("P1", "John Q Public", "John Q Public"), person("C1", "Ann Public", "Ann Public")],
                   relationships=[rel("P1", "parent_of", "C1", "Ann Public, daughter"),
                                  rel("C1", "dependent_of", "P1", "Dependents: Ann Public"),
                                  rel("C1", "parent_of", "P1", "Ann Public, daughter")])
    ingest(s, doc, x)
    parents = {(s.entities[r.subject_id].display_name, s.entities[r.object_id].display_name)
               for r in s.relationships.values() if r.predicate == "parent_of"}
    assert parents == {("John Q. Public", "Ann Public")}


def trustee_rel(s):
    return s.relationships["trustee_of:person:jordan-a-smith->trust:the-smith-family-trust"]


def test_instrument_date_in_account_title_is_not_the_trustee_effective_date():
    s = base_state()
    x = statement_extraction()
    x.relationships[0].evidence[0].quote = "SMITH FAMILY TRUST DTD 12/19/2014 JORDAN A SMITH TTEE"
    x.relationships[0].effective_date = "12/19/2014"
    changes = ingest(s, make_doc("stmt.pdf", [STATEMENT_TEXT]), x)
    rel = trustee_rel(s)
    assert rel.effective_date is None
    assert rel.certainty == "confirmed" and rel.standing == "current"
    assert any(c["action"] == "effective_date_withheld" and ("trust date" in c["detail"] or "governing instrument" in c["detail"])
               for c in changes)
    trust = s.entities["trust:the-smith-family-trust"]
    assert {c.normalized for c in trust.attributes["trust_date"]} == {"2019-04-12", "2014-12-19"}
    assert "conflict:trust:the-smith-family-trust:trust_date" in s.conflicts


def test_trust_date_is_not_copied_to_roles():
    s = HouseholdState()
    x = agreement_extraction()
    trustee = next(r for r in x.relationships if r.predicate == "trustee_of")
    trustee.evidence[0].quote = "Trust Agreement dated April 12, 2019"
    trustee.effective_date = "2019-04-12"
    changes = ingest(s, AGREEMENT, x)
    assert trustee_rel(s).effective_date is None
    assert any(c["action"] == "effective_date_withheld" for c in changes)


def test_effective_date_not_in_evidence_is_withheld():
    s = HouseholdState()
    x = agreement_extraction()
    next(r for r in x.relationships if r.predicate == "trustee_of").effective_date = "2020-01-01"
    changes = ingest(s, AGREEMENT, x)
    assert trustee_rel(s).effective_date is None
    assert any("not stated in the cited evidence" in c["detail"] for c in changes if c["action"] == "effective_date_withheld")


def test_explicit_appointment_date_is_kept():
    s = base_state()
    doc = make_doc("resign.pdf", ["Margaret E. Caldwell was appointed Trustee effective March 1, 2021 of The Smith Family Trust."])
    x = extraction("other", parties=[
        person("P1", "Margaret E. Caldwell", "Margaret E. Caldwell was appointed Trustee"),
        {"ref": "T1", "kind": "trust", "name": "The Smith Family Trust", "evidence": [{"page": 1, "quote": "The Smith Family Trust"}]},
    ], relationships=[rel("P1", "trustee_of", "T1", "Margaret E. Caldwell was appointed Trustee effective March 1, 2021",
                          effective_date="2021-03-01", standing="current")])
    changes = ingest(s, doc, x)
    rid = "trustee_of:person:margaret-e-caldwell->trust:the-smith-family-trust"
    assert s.relationships[rid].effective_date == "2021-03-01"
    assert not any(c["action"] == "effective_date_withheld" for c in changes)
