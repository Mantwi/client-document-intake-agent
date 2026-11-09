# Client Document Intake Agent

An AI-powered command-line agent that processes financial documents incrementally and maintains evidence-backed household records for Ledgerline Wealth.

As documents arrive, the agent identifies people, trusts, companies, financial accounts, and their relationships. It reconciles new information against existing records, preserves supporting evidence, and flags conflicts or uncertain facts for human review.

The application maintains persistent JSON state across runs and supports both live AI extraction through OpenRouter and reproducible offline processing using cached model responses.

## Installation

### Prerequisites

- Python 3.10 or later
- Tesseract OCR
- An OpenRouter API key for live AI processing

### Windows

Install Python from https://www.python.org/downloads/.

Install Tesseract OCR using the Windows installer available at:
https://github.com/UB-Mannheim/tesseract/wiki

Ensure the Tesseract installation directory is included in your system PATH:

`C:\Program Files\Tesseract-OCR`

From the repository's root directory, install the application:

```powershell
python -m pip install -e ".[dev]"
```

Verify the installation:

```powershell
intake --help
tesseract --version
```

### Linux (Ubuntu/Debian)

```bash
sudo apt-get update
sudo apt-get install -y tesseract-ocr
python3 -m pip install -e ".[dev]"
```

### macOS

```bash
brew install tesseract
python3 -m pip install -e ".[dev]"
```

The installation makes the `intake` command available in the terminal.

An API key is not required to run the automated tests or reproduce the supplied results using the committed model-response cache.

## Configuration

| Setting | How | Default |
|---|---|---|
| OpenRouter API key | `OPENROUTER_API_KEY` env var | required unless `--offline` |
| Model | `--model` or `INTAKE_MODEL` | `google/gemini-2.5-flash` (falls back to `openai/gpt-4.1-mini` on repeated failure) |
| State file | `--state` | `state.json` |
| Logs | `--log-dir` | `logs/` |
| Model response cache | `--cache-dir` | `llm_cache/` |
| Replay cache only, no network | `--offline` | off |

Validated model responses are cached so that re-running costs nothing and gives the same result. `llm_cache/` is committed so the snapshots and integration tests can be reproduced offline on Windows, Linux and macOS.

The cache key is the document's identity and extraction context, not the extracted page content: SHA-256 of the PDF bytes, the extraction pass (first pass or recovery, which also keys on the first-pass response it continues), the SHA-256 of every document ingested before it (in order, since the prompt includes a summary of existing records), the requested model, the prompt version/text digest and the extraction-schema digest. Page text, Tesseract OCR output and rendered page images are deliberately left out of the key, because they vary with the OS, Tesseract and PyMuPDF versions (PyMuPDF renders different PNG bytes for the same page across releases). Each entry records its identity, a digest of the exact request it was generated from and the platform/library versions. A replay is accepted only if the recorded identity matches and the stored extraction validates against the current schema, and every quote is then re-checked against the page text extracted on the current machine. If the replay came from different extracted text/OCR/images, the ingest log says so. Older entries keyed on the full request are still accepted for an exact request match and upgraded in place.

## Commands

The application provides two primary commands:

- `ingest <file-or-folder>`: Processes documents and updates the persistent household records.
- `entities`: Displays the current entities, accounts, relationships, supporting evidence, conflicts, and unresolved questions.

### Process the supplied documents

The eight PDFs are organized into three batches. Process them in order to simulate documents arriving over time.

```bash
intake ingest documents/batch_1 --snapshot state_after_batch_1.json
intake ingest documents/batch_2 --snapshot state_after_batch_2.json
intake ingest documents/batch_3 --snapshot state_after_batch_3.json
```

Each batch updates `state.json` while preserving information from earlier batches.

The three snapshot files capture the accumulated household records after each batch.

### Inspect household records

Display a human-readable summary:

```bash
intake entities
```

Display the complete structured state:

```bash
intake entities --json
```

### Reproduce results offline

The repository includes cached AI responses, allowing the supplied documents to be processed without an OpenRouter API key.

To avoid modifying the committed snapshots, create a separate test directory.

Windows PowerShell:

```powershell
New-Item -ItemType Directory -Force local_verification
```

Process the three batches:

```powershell
intake --offline --state local_verification/state.json --log-dir local_verification/logs --cache-dir llm_cache ingest documents/batch_1 --snapshot local_verification/state_after_batch_1.json
```

```powershell
intake --offline --state local_verification/state.json --log-dir local_verification/logs --cache-dir llm_cache ingest documents/batch_2 --snapshot local_verification/state_after_batch_2.json
```

```powershell
intake --offline --state local_verification/state.json --log-dir local_verification/logs --cache-dir llm_cache ingest documents/batch_3 --snapshot local_verification/state_after_batch_3.json
```

Inspect the results:

```powershell
intake --state local_verification/state.json entities
```

The same `intake` commands can be used on Linux and macOS with appropriate shell syntax.

Additional reproduction details and execution evidence are available in [Verification Records](verification/README.md).

### Run automated tests

```bash
python -m pytest -q
```

The complete test suite includes unit tests and integration tests using all eight supplied PDFs.

The committed cache allows the integration tests to run without making live API calls.

### Expected results

After processing all three batches:

| Record | Expected count |
|---|---:|
| Documents | 8 |
| People | 7 |
| Trusts | 1 |
| Companies | 1 |
| Account records | 11 |

The final state includes seven open human-review questions.

The latest reported values of the underlying accounts total $5,732,148.76. This includes trust-owned assets, company-owned assets with unresolved beneficial ownership, and accounts requiring OCR verification. It should not be interpreted as the household's confirmed net worth.

### Duplicate-document handling

Documents are identified using SHA-256 fingerprints.

Re-ingesting a previously processed document skips it without changing the saved household state.

This makes document ingestion idempotent.

## Architecture

```
PDF ─► pdf_extract ─► llm (OpenRouter, JSON schema) ─► reconcile ─► checks ─► state.json + logs
        text layer      structured facts with            deterministic   integrity rules,
        + OCR/vision    page + quote citations           matching and    derived views
        page triage                                      validation
```

| Module | Responsibility |
|---|---|
| `intake/pdf_extract.py` | Text per page (PyMuPDF). Triage flags scanned, sparse or vector-drawn pages; those get Tesseract OCR, and sparse scans are also sent to the model as images. SHA-256 fingerprint. |
| `intake/llm.py`, `prompts.py`, `schemas.py` | One structured-output call per document. Responses are validated with Pydantic (strict, no extra fields); invalid JSON or schema violations are retried with the validation error, then a fallback model is tried. The model only *proposes* facts; every fact must cite a page and an exact quote. Full SSNs are never requested or stored (last 4 only). |
| `intake/reconcile.py` | Deterministic entity resolution, relationship validation, evidence verification, conflict detection. |
| `intake/checks.py` | Household-level rules that raise or auto-resolve review questions, a completeness check for unextracted account numbers, and recomputed views (authority by account, balances). |
| `intake/state.py` | Pydantic state model, stable IDs, atomic JSON persistence. |
| `intake/pipeline.py` | Orchestration, per-document commit/rollback, JSONL + Markdown processing logs. |
| `intake/render.py`, `cli.py` | `entities` output and the click CLI. |

### Data model (`state.json`)

- `entities`: people, trusts, companies and institutions. Each has a stable readable ID (`person:john-d-smith-iii`), every spelling seen (`names`), and attributes (DOB, last 4 of SSN, EIN, address, trust date). Every attribute value is a claim with its own source pages. Differing values are all kept and marked disputed.
- `accounts`: institution, number and number aliases (masked and unmasked), type, registration, dated balances, `parent_id` for underlying accounts of a consolidated portfolio, and `is_aggregate`.
- `relationships`: typed edges (`grantor_of`, `trustee_of`, `successor_trustee_of`, `beneficiary_of`, `primary_/contingent_beneficiary_of`, `owner_of`, `joint_owner_of`, `custodian_of`, `spouse_of`, `parent_of`, `dependent_of`, `general_partner_of`, `authorized_agent_of`, ...). Each has a `standing` (current / contingent / historical), effective dates, share %, `certainty` and source references.
- `conflicts` and `questions`: open items for human review, each with its source pages.
- `documents`: fingerprint, type, pages that needed OCR or images, the model used and the change count.
- `derived`: recomputed after every document.
  - `authority_by_account`: who may act on each account and at what level.
  - `balances`: per-account latest values, plus a total over leaf accounts only.

Each source reference has a `method`, and each relationship has a `certainty` built from those methods:

| Source `method` | Meaning |
|---|---|
| `native_text` | Quote found in the PDF's own text layer |
| `ocr` | Quote found only in OCR text |
| `vision_only` | Quote only visible in a page image |
| `unverified` | Quote not found on the cited page |

| Relationship `certainty` | Meaning |
|---|---|
| `confirmed` | Supported by native text |
| `ocr_dependent` | Supported only by OCR/image text |
| `inferred` | Derived, not stated |
| `unverified` | Quote not found |
| `disputed` | Conflicting evidence |

### Authority is tracked in levels, never collapsed

| Level | Source |
|---|---|
| `trust_instrument_power` | Trustee powers granted by the trust agreement |
| `named_on_account_registration` | Person printed in the account title (e.g. "... JORDAN A. SMITH, TRUSTEE") |
| `owner_of_record_per_statement` | Owner shown on a statement |
| `institution_verified` | Always `false` until an institution-issued authorization document (certification of trust, signer card, POA acceptance) is ingested. None of the eight documents establishes it. |

Successor trustees get `none_currently (contingent on trustee vacancy)`. The code forces their relationship to `contingent` even if the model says otherwise. Beneficiaries get `none`.

## Reconciliation strategy

- **People**: names are parsed into first, middle, last and suffix. OCR suffix confusions (`Ill` → `III`) are normalized. A different suffix, middle initial or first name rules a match out. A missing suffix or middle name only makes the names *compatible*.
- **Merging people**: a compatible name alone never merges. The match is scored on corroborating signals: last 4 of SSN, DOB, address, shared accounts or co-owners, and relationships to already-matched records. The model's suggested match only adds a little to the score.
  - Below the threshold, a **provisional** record is created with an identity question, rather than merging.
- **Accounts**: matching requires the same institution plus a number match.
  - **Masked numbers** (`XXX-XX000-2`) are compatible only in their visible digits. They never merge on their own; the same owner or registration is also required. Otherwise a provisional account and a question are created.
  - **Number conflicts**: two incompatible numbers printed for the same account are both kept and raise a question.
- **Organizations**: matched on normalized legal name, ignoring registration noise such as "DTD ...", "TTEE" and "TR" vs "TRUST", plus legal form, EIN and address. Institution names also match acronyms (`RJ Trust Co NH` ~ `Raymond James Trust Company of New Hampshire`).
- **Conflicts**: a differing attribute value from a new source is added next to the existing one, never overwrites it. It creates a conflict and a high-severity question. Normalized values are compared (e.g. `OTO 12/19/2014` is read as `2014-12-19`), so pure formatting differences don't conflict.
- **Relationships**: subject and object kinds are validated per predicate (e.g. a trust can't be a spouse). Relationships that reference unknown parties are rejected and logged.
- **Unused parties**: people and companies with no role in the document and no match to an existing record are ignored and logged. Examples are financial advisors and stock issuers.
- **Evidence and OCR**: every quote is checked against the cited page. Ownership, identity and authority facts supported only by OCR or images are marked `ocr_dependent` and raise an `ocr_verification` question.
- **Consolidated portfolios**: kept as parent records with `parent_id` links from their underlying accounts. Only leaf accounts count toward totals, and a parent's value is checked against the sum of its children.
  - **Completeness and recovery pass**: if the document prints account-like numbers in the same format as extracted ones that the model skipped, a second, targeted model call asks about exactly those numbers (e.g. a zero-balance sub-account). Only accounts whose number is one of the numbers asked about are accepted; any other number it proposes (e.g. a transfer counterparty or a service-line number) is not added and is recorded as a question. Accepted accounts go through the same evidence checks. Numbers still unexplained are stored in the document's `unresolved_identifiers` and raise a question naming the accounts printed near them; they are never merged into those accounts.
  - **Identifier types**: account numbers, statement/report/page-control identifiers (`documents[].statement_identifiers`) and internally generated portfolio IDs (`portfolio:...`, `account_number: null`) are kept apart. A consolidated view's number is accepted as an account number only if it is masked, or printed with an account/portfolio label; otherwise it is recorded as a statement identifier. Unnumbered consolidated views match across documents only through shared underlying accounts. If the model drops a printed prefix (e.g. a leading letter), the printed form is restored; the PDF text layer outranks Tesseract OCR when the two disagree. When a document prints both a masked and a full form of the same number (e.g. `XXX-XX000-3` in a header and `111-00000-3` in a summary), the unique full form in the text layer is used and the masked form is kept as an alias, so IDs don't depend on which form the model returned. This is same-document only; masked numbers still never merge records across documents on their own.
  - **Holdings vs accounts**: an underlying "account" must use its parent/siblings' numbering format or be labeled as an account number; otherwise (e.g. a bank deposit sweep or fund position) it is recorded in the parent's `holdings_summary`.
  - **Duplicate valuations**: two different numbers at one institution with the same value and date in one document are not both counted and not merged; the second is left unresolved with a question.
- **Relationship guards**: `custodian_of` is rejected when its only evidence describes a bank deposit or sweep program (e.g. "bank deposit with ... member FDIC") rather than custody. `parent_of` is rejected when the same pair already has a `dependent_of` or reverse `parent_of` edge (an inverted relationship).
- - **Relationship effective dates**: A date is assigned to a relationship only when the supporting evidence establishes when that relationship began. The agent does not treat a trust's creation date, an entity's formation date, or an account registration date as the effective date of a person's role. Unsupported dates are withheld and recorded in the processing log. For example, Jordan A. Smith is confirmed as trustee of the Smith Children Irrevocable Trust, but his appointment date remains unspecified because the supplied documents do not establish it.
- **Values**: `balances[].kind` separates `statement_valuation` (only from statements) from `initial_funding` (e.g. a trust's Schedule A) and `other_reported_value`. Only statement valuations are used in totals.
  - `derived.balances.by_attribution` splits the leaf total into: household members (documented in native text), household members (ownership evidence OCR-only), trust-owned, entity-owned with unresolved ownership, entity-owned with documented control, and unknown owner. Each bucket lists its as-of dates; the totals are sums of latest statements, not a point-in-time net worth.
- **Company control**: ownership or control of a company is recorded only from explicit evidence (partnership agreement, K-1, signer list). Otherwise a high-severity question is raised. Rule-generated questions resolve themselves when later evidence satisfies the rule.

## Results on the supplied documents

See `state_after_batch_{1,2,3}.json`, `logs/processing_log.md` (what changed and why, per document) and `logs/ingest_log.jsonl`. Highlights after batch 3:

- **People**: 7 (John D. Smith III, Jane S. Smith, Jordan A. Smith, Margaret E. Caldwell, and the children William D., Emmett P. and Elizabeth E. Smith).
  - John's name variants (`JOHN D.SMITH`, `Smith III, John`, `JOHN D SMITH III`) merged on address, co-owner and SSN evidence.
- **Trust**: The Smith Children Irrevocable Trust (EIN 58-6412093).
  - Grantors: John and Jane. Trustee: Jordan. Successor trustee: Margaret (contingent). Beneficiaries: the three children.
  - Trust date conflict: 2019-04-12 in the agreement vs 12/19/2014 in the Goldman Sachs registration.
- **Accounts**: 11 records across Goldman Sachs, Raymond James, UBS and Computershare, including the zero-balance UBS `3T 19333 39` (Liquidity) and Goldman Sachs `XXX-XX000-3`.
  - UBS: the consolidated portfolio has no printed account number (`portfolio:ubs-consolidated`). `CNP7009440235...` values are page-control identifiers and are stored as statement identifiers. `4T 19521 39` (printed once, in the opening-value row where the summary shows `1T 19511 39`) is unresolved and raises a question; it is not merged with `1T 19511 39`.
  - The trust agreement's Schedule A figure ($231,010, 2019) is stored as `initial_funding`, not as an account balance.
- **Values** (latest statement per leaf account; as-of dates range 2025-06-10 to 2025-10-31; consolidated parents excluded):

  | Attribution | Value |
  |---|---|
  | Household members, ownership in native text (RJ Roth, RJ joint, UBS 2T) | $2,076,991.34 |
  | Household members, ownership evidence OCR-only (Computershare, UBS 1T, 3T) | $1,459,067.77 |
  | Smith Children Irrevocable Trust (GS) | $649,146.81 |
  | Smith Investment Company, LP (ownership unresolved) | $1,546,942.84 |
  | All identified accounts | $5,732,148.76 |

  Only the first row is documented household-owned wealth. The trust and company rows are separate legal owners.
- **Smith Investment Company, LP**: has a Goldman Sachs account, but no owner or controller is recorded; a high-severity question asks for its governing documents.

## Operational limitations

- **Model variability**: extraction is non-deterministic across uncached runs (account numbers in masked vs unmasked form, which numbers are listed as statement identifiers, whether skipped accounts are returned by the recovery pass). The deterministic rules limit the damage, and the committed `llm_cache/` makes the snapshots reproducible, but a fact the model never proposes in either pass is only flagged, not recovered.
- **Fresh live runs** (six full runs from an empty cache during review): totals, attribution buckets, the three UBS accounts, trust roles, beneficiaries, the trust-date conflict and the unresolved company ownership were identical in every run. What still varies: optional relationships (`dependent_of` Jane, a UBS `custodian_of` on the zero-balance account), some model-flagged questions (10-digit SSN, alternate UBS numbers), and which statement identifiers are listed. `google/gemini-2.5-flash` often cuts off its output for the 1040 (`finish_reason=OTHER`); retries or the `openai/gpt-4.1-mini` fallback recovered it every time, at the cost of up to ~5 minutes for that document.
- **Heuristic identifier rules**: label/format checks for account numbers, holdings and duplicate valuations are general but heuristic; an unusual statement layout can still need human correction.
- **One call per document**: very long documents (over roughly 60 pages) may exceed model context or output limits. Page-chunked extraction isn't implemented.
- **Untested OCR**: OCR quality on poor scans hasn't been tested beyond the supplied files. OCR-only facts are flagged, not corrected.
- **No review workflow**: there is no UI to answer questions or apply human decisions. Answers must currently be applied by editing the state or ingesting a clarifying document.
- **Specimen documents**: the trust agreement is marked "Specimen". The agent records this (`is_specimen_or_sample`) but still extracts it.
- **Single household**: the agent assumes one household per state file.

## Human review guidance

**What Ledgerline should provide before production**
- An executed (non-specimen) trust agreement and any amendments, to settle the trust-date conflict (the agreement says 2019-04-12; the Goldman Sachs registration says 12/19/2014).
- Governing documents for every entity (partnership agreement, operating agreement, K-1s, authorized-signer lists), e.g. for Smith Investment Company, LP.
- Institution-issued authority evidence: certifications of trust on file, signer cards, POA acceptances.
- Client-verified identity data (full legal names, DOB, SSN through a secure channel). The 1040 shows a 10-digit SSN for one child.
- A complete list of accounts per custodian, to reconcile against what was extracted.

**Identity and authority verification**
- Treat every `provisional` record, `ocr_dependent` relationship and `identity` question as unverified until a person checks the original document.
- Never act on `trust_instrument_power` or `named_on_account_registration` alone. Confirm with the custodian that the person is an authorized signer on that specific account.
- Successor trustees have no authority until the trustee's resignation, incapacity or death is documented.

**Actions that must require human approval**
- Merging or splitting people, entities or accounts, or resolving any identity question.
- Resolving a conflict (choosing one value).
- Recording company ownership or control, or attributing an entity's assets to the household.
- Any money movement, trade, beneficiary change, or new account authority.
- Correcting any OCR-derived identifier, ownership or authority fact.

**Conflict handling**: conflicts are never auto-resolved. Each one keeps every value with its source pages. Resolve it by ingesting an authoritative document, or by a reviewer recording the decision with a reason.

## Security, reliability and operational controls

- **Secrets**: the API key is read only from the environment and never logged.
- **Sensitive data**: full SSNs are masked in the prompt instructions and rejected in reconciliation; only the last 4 digits are stored.
  - Document text is sent to OpenRouter and the chosen model provider. For production, use a provider with zero data retention or a self-hosted model, encrypt state and cache at rest, and restrict access to them.
- **Reliability**:
  - Strict schema validation, with retries and a fallback model for malformed responses.
  - Connect and read timeouts plus a hard deadline per request.
  - Per-document atomic commit. A failed document leaves state untouched and is logged as `failed`; re-running retries it.
- **Auditability**: every change is logged with the document, page, quote and reason. The prompt version and model are stored per document, and cached responses make runs replayable.
- **Production gaps**:
  - No access control, encryption or locking for concurrent writers.
  - No PII redaction before sending documents to the model.
  - No review workflow, and no monitoring or alerting.
