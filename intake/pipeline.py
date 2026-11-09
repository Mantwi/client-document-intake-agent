"""Orchestrates extraction -> model -> reconciliation -> validation -> persistence for each document."""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .checks import compute_derived, find_unextracted_accounts, known_numbers, run_integrity_checks, unextracted_numbers
from .config import PROMPT_VERSION, Settings
from .llm import CacheContext, ExtractionClient, ModelError
from .pdf_extract import collect_pdfs, engine_info, extract_document, sha256_file
from .prompts import PROMPT_DIGEST, build_messages, build_recovery_messages
from .reconcile import Reconciler
from .schemas import merge_extractions
from .state import DocumentRecord, HouseholdState, dump_state, load_state, save_state

log = logging.getLogger(__name__)


@dataclass
class DocResult:
    path: str
    status: str  # ingested | skipped_duplicate | failed
    doc_id: str | None = None
    changes: list[dict] = field(default_factory=list)
    error: str | None = None


def _repo_relative(path: Path) -> str:
    try:
        return path.resolve().relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        return path.as_posix()


class IngestPipeline:
    def __init__(self, settings: Settings, client: ExtractionClient | None = None):
        self.settings = settings
        self.client = client or ExtractionClient(settings.model, settings.api_key, settings.cache_dir,
                                                 settings.max_retries, offline=settings.offline,
                                                 fallback_model=settings.fallback_model)

    def ingest(self, target: Path) -> list[DocResult]:
        state = load_state(self.settings.state_path)
        results = []
        for pdf in collect_pdfs(target):
            res = self._ingest_one(pdf, state)
            results.append(res)
            self._log(res)
        return results

    def _ingest_one(self, pdf: Path, state: HouseholdState) -> DocResult:
        sha = sha256_file(pdf)
        if state.has_document(sha):
            existing = next(d for d in state.documents.values() if d.sha256 == sha)
            return DocResult(str(pdf), "skipped_duplicate", existing.id,
                             [{"action": "skipped", "target": existing.id,
                               "detail": f"identical content already ingested as {existing.file_name}; no state change"}])
        doc_id = f"doc-{sha[:12]}"
        try:
            content = extract_document(pdf, self.settings.max_images_per_document)
            ctx = CacheContext(doc_sha256=sha, pass_name="extract", prompt_digest=PROMPT_DIGEST,
                               lineage=[d.sha256 for d in sorted(state.documents.values(), key=lambda d: d.ingest_sequence)],
                               environment=engine_info())
            result = self.client.extract(build_messages(content, state), ctx)
            x = result.extraction
            missing = unextracted_numbers(content, x, known_numbers(state), x.document.statement_identifiers)
            if missing:  # targeted second pass for accounts the model skipped (e.g. zero-balance rows)
                rec_ctx = CacheContext(doc_sha256=sha, pass_name="recovery", prompt_digest=PROMPT_DIGEST,
                                       lineage=ctx.lineage, parent_key=result.cache_key, environment=ctx.environment)
                rec_result = self.client.extract(build_recovery_messages(content, state, x.model_dump_json(), sorted(missing)),
                                                 rec_ctx)
                x = merge_extractions(x, rec_result.extraction, missing)
                recovery_meta = {"action": "recovery_pass", "target": doc_id, "cache_key": rec_result.cache_key,
                                 "detail": f"re-asked about {sorted(missing)}; "
                                           f"{len(x.accounts) - len(result.extraction.accounts)} account(s) added"}
        except (ModelError, ValueError, OSError) as exc:
            return DocResult(str(pdf), "failed", doc_id, error=str(exc))

        working = state.model_copy(deep=True)
        working.documents[doc_id] = DocumentRecord(
            id=doc_id, sha256=sha, file_name=pdf.name, path=_repo_relative(pdf),
            document_type=x.document.document_type, title=x.document.title, issuer=x.document.issuer,
            document_date=x.document.document_date, period_end=x.document.period_end,
            is_specimen_or_sample=x.document.is_specimen_or_sample, summary=x.document.summary,
            page_count=content.page_count, ocr_pages=[p.number for p in content.pages if p.method in ("ocr", "scan_text_layer")],
            vision_pages=[p.number for p in content.pages if p.image_png_b64], model=result.model,
            prompt_version=PROMPT_VERSION, ingest_sequence=len(state.documents) + 1)
        try:
            rec = Reconciler(working, content, x, doc_id)
            changes = rec.run().items
            working.documents[doc_id].statement_identifiers = rec.statement_identifiers
            changes += run_integrity_checks(working, doc_id)
            changes += find_unextracted_accounts(working, content, x, doc_id)
            working.derived = compute_derived(working)
            HouseholdState.model_validate_json(dump_state(working))  # schema round-trip guard
        except Exception as exc:  # never persist a partially reconciled state
            log.exception("reconciliation failed for %s", pdf)
            return DocResult(str(pdf), "failed", doc_id, error=f"reconciliation error: {exc}")
        working.documents[doc_id].change_count = len(changes)
        # commit
        for name in HouseholdState.model_fields:
            setattr(state, name, getattr(working, name))
        save_state(state, self.settings.state_path)
        meta = {"action": "model_extraction", "target": doc_id,
                "cache_key": result.cache_key,
                "detail": f"model={result.model} cached={result.cached} attempts={result.attempts} cost_usd={result.cost_usd:.5f}"
                          + ("" if result.inputs_match_cache else
                             "; cached response was generated from different extracted text/OCR/images (e.g. another "
                             "platform or Tesseract/PyMuPDF version); evidence re-validated against this extraction")}
        return DocResult(str(pdf), "ingested", doc_id, [meta] + ([recovery_meta] if missing else []) + changes)

    def _log(self, res: DocResult) -> None:
        self.settings.log_dir.mkdir(parents=True, exist_ok=True)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        entry = {"timestamp": now, "file": _repo_relative(Path(res.path)), "status": res.status, "doc_id": res.doc_id,
                 "error": res.error, "changes": res.changes}
        with open(self.settings.log_dir / "ingest_log.jsonl", "a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(entry) + "\n")
        with open(self.settings.log_dir / "processing_log.md", "a", encoding="utf-8", newline="\n") as fh:
            fh.write(f"\n## {now} — {Path(res.path).name} — {res.status}\n\n")
            if res.error:
                fh.write(f"- ERROR: {res.error}\n")
            fh.writelines(f"- **{c['action']}** `{c['target']}`: {c['detail']}\n" for c in res.changes)
