"""Check that an offline replay in <replay_dir> matches the committed snapshots and that logs/ agree with state.json.
Run from the repo root: python3 verification/check_consistency.py <replay_dir>"""
import json
import pathlib
import sys

R = pathlib.Path(sys.argv[1])
ok = True
def check(cond, msg):
    global ok
    print(("OK   " if cond else "FAIL ") + msg); ok &= bool(cond)
for f in ["state_after_batch_1", "state_after_batch_2", "state_after_batch_3", "state"]:
    src = R / ("state.json" if f == "state" else f + ".json")
    check(src.read_bytes() == pathlib.Path(f + ".json").read_bytes(), f"{f}.json identical to regenerated")
check((R / "before_reingest.json").read_bytes() == (R / "state.json").read_bytes(), "re-ingest left state byte-identical")
entries = [json.loads(line) for line in pathlib.Path("logs/ingest_log.jsonl").read_text(encoding="utf-8").splitlines()]
state = json.loads(pathlib.Path("state.json").read_text(encoding="utf-8"))
ing = [e for e in entries if e["status"] == "ingested"]
check(len(ing) == 8 and len(state["documents"]) == 8, f"8 ingested log entries, 8 documents in state ({len(ing)})")
check(all(e["status"] == "skipped_duplicate" for e in entries[8:]) and len(entries) == 16, f"8 duplicate skips logged ({len(entries)-8})")
for e in ing:
    d = state["documents"][e["doc_id"]]
    n = sum(c["action"] not in ("model_extraction", "recovery_pass") for c in e["changes"])
    check(d["change_count"] == n, f"{d['file_name']}: change_count {d['change_count']} == logged state changes {n}")
    check("\\" not in e["file"] and not e["file"].startswith("/"), f"{d['file_name']}: repo-relative POSIX path in log")
keys = {c["cache_key"] for e in ing for c in e["changes"] if "cache_key" in c}
cache = {p.stem for p in pathlib.Path("llm_cache").glob("*.json")}
check(keys == cache, f"logged cache keys == llm_cache files ({len(keys)} vs {len(cache)})")
check(all("cached=True" in c["detail"] for e in ing for c in e["changes"] if c["action"] == "model_extraction"), "all model calls replayed from cache")
w = [c["detail"] for e in ing for c in e["changes"] if c["action"] == "effective_date_withheld"]
check(len(w) == 3 and all("2014-12-19" in x for x in w), "3 withheld 2014-12-19 effective dates logged")
md = pathlib.Path("logs/processing_log.md").read_text(encoding="utf-8")
check(md.count("effective_date_withheld") == 3, "processing_log.md shows the 3 withheld dates")
rel = state["relationships"]["trustee_of:person:jordan-a-smith->trust:the-smith-children-irrevocable-trust"]
check(rel["effective_date"] is None and rel["certainty"] == "confirmed", "Jordan trustee: confirmed, no effective date")
c = next(v for v in state["conflicts"].values() if v["field"] == "trust_date")
q = state["questions"][c["question_id"]]
check(sorted(x["normalized"] for x in c["values"]) == ["2014-12-19", "2019-04-12"] and q["status"] == "open", "trust-date conflict open")
check(len(state["accounts"]) == 11, "11 accounts")
sys.exit(0 if ok else 1)
