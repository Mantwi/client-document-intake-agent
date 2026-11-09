# Verification records

## fresh_live_run/ (run 6)
A full live run from an empty cache in a temp folder (`google/gemini-2.5-flash` via OpenRouter, no cached responses).
It used the code in commit 586bb3e; `code_version.txt` shows the base commit plus the then-uncommitted diff.

- `commands.txt`: exact commands (`$R` = the temp folder)
- `batch_N.out`: CLI output, timings and exit codes per batch
- `entities.txt`: `intake entities` output after batch 3
- `reingest.out`: re-ingest of all 8 PDFs (all skipped; state byte-identical)
- `compare.py`: snapshot comparison script (`python3 compare.py <committed_root> <fresh_root>`)
- `compare_vs_committed.txt`: run 6 vs the snapshots committed before it
- `compare_vs_run5.txt`: run 6 vs the previous live run
- `run1_compare_vs_committed.txt`: first live run (before the fixes), which showed the 4 fake UBS accounts
- `logs/`: run 6's original live processing logs (`ingest_log.jsonl`, `processing_log.md`), with live costs and the original cache keys

## Committed artifacts
- `llm_cache/` (repo root) holds run 6's 9 model responses, re-keyed by document identity (format 2) so they replay on any OS; the extractions are unchanged.
- The committed snapshots and the repo's `logs/` are an offline replay of that cache with the current code (`cached=True`, cost 0), in batch order followed by a re-ingest of all 8 PDFs. Run 6's live logs are in `fresh_live_run/logs/`.
- The snapshots differ from run 6's in `documents[].path` (absolute in the live run) and, since the trustee effective-date fix, in Jordan A. Smith's `trustee_of` `effective_date` (2014-12-19 in run 6, now `null`; the logs record why) and the Goldman trust statement's `change_count` (45 to 48).
- `check_consistency.py <replay_dir>` checks that a replay matches the committed snapshots and that `logs/` agree with `state.json`.

## Reproduce offline
```bash
for b in 1 2 3; do intake --offline --state /tmp/v/state.json --log-dir /tmp/v/logs ingest documents/batch_$b --snapshot /tmp/v/state_after_batch_$b.json; done
cmp state.json /tmp/v/state.json
cp /tmp/v/state.json /tmp/v/before_reingest.json; intake --offline --state /tmp/v/state.json --log-dir /tmp/v/logs ingest documents
python3 -m pytest -q
```

## Checks on the committed snapshots
```
batch 1: docs [(1, 'Smith_Children_Irrevocable_Trust_Agreement.pdf'), (2, 'TEST Family 1040.pdf')] accounts 1 entities 9
batch 2: docs [(1, 'Smith_Children_Irrevocable_Trust_Agreement.pdf'), (2, 'TEST Family 1040.pdf'), (3, 'GS Smith Children Irrev Trust.pdf'), (4, 'GS Smith Stmt.pdf'), (5, 'RJ John Smith Roth x0832.pdf'), (6, 'RJ Smith JTWROS.pdf')] accounts 6 entities 14
batch 3: docs [(1, 'Smith_Children_Irrevocable_Trust_Agreement.pdf'), (2, 'TEST Family 1040.pdf'), (3, 'GS Smith Children Irrev Trust.pdf'), (4, 'GS Smith Stmt.pdf'), (5, 'RJ John Smith Roth x0832.pdf'), (6, 'RJ Smith JTWROS.pdf'), (7, 'ComputerShare - Exxon.pdf'), (8, 'Smith UBS JTWROS.pdf')] accounts 11 entities 16
final accounts 11
UBS ['portfolio:ubs-consolidated', '1T 19511 39', '2T 00222 39', '3T 19333 39']
leaf accounts 9 leaf sum 5732148.76 derived 5732148.76
parent account:goldman-sachs-xxxxx0002 649146.81 = children 649146.81
parent portfolio:ubs-consolidated 1951408.14 = children 1951408.14
```
