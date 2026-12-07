"""Phase 5c: replay extraction on stored journal conversations (offline, local only).

Re-runs ExtractPolicyV1 over the source conversations of the extract@1.7
episodes Todd has reviewed, in an isolated scratch copy, so a candidate prompt
can be measured without touching production. Production code is reused as is
(run_reasoning_consolidation: windowing, triage, B18 splitting, thread merge);
only the policy's system prompt can be swapped (--prompt-file).

Never writes the operational journal, never calls a cloud model. Every call
goes to the local LLM and takes the Spark slot, one conversation at a time.
Output stays under <state>/imports/extract_tune/ (gitignored, private).

Run INSIDE cmf-server, where the journal and the Spark lock live:

    docker exec -i cmf-server python - prepare < scripts/replay_extract.py
    docker exec -i cmf-server python - run --split dev --limit 2 --tag base \\
        < scripts/replay_extract.py

Known limits of a replay, versus live extraction: cross-conversation open
threads are not seeded (no production thread history), and wiki grounding uses
the WIKI/ snapshot taken by `prepare`. Compare replay with replay, never with
the original production output.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone

STATE = Path(os.environ.get("CMF_STATE_DIR", "/data/cmf"))
JOURNAL = STATE / "imports" / "journal" / "journal.db"
EVAL_ROWS = STATE / "imports" / "review_eval" / "all.jsonl"
OUT = STATE / "imports" / "extract_tune"
POLICY = "extract@1.7"
SPLIT_SHARES = (("tune", 0.5), ("dev", 0.25), ("held", 0.25))  # held = held-out gate set


def _bucket(conv: str) -> float:
    return int(hashlib.sha256(conv.encode()).hexdigest()[:8], 16) / 0xFFFFFFFF


def _stratum(approved: int, rejected: int) -> str:
    if approved == 0:
        return "reject_only"
    return "approve_heavy" if approved >= rejected else "mixed"


def prepare() -> None:
    if OUT.exists():
        sys.exit(f"{OUT} exists; the frozen replay inputs are not overwritten")
    from server.journal.store import SCHEMA_SQL

    con = sqlite3.connect(f"file:{JOURNAL}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    gold, convs = [], defaultdict(lambda: {"approved": 0, "rejected": 0})
    for line in EVAL_ROWS.open():
        r = json.loads(line)
        if r["item_type"] != "episode" or POLICY not in r["item_id"] or r["final_verdict"] not in ("approve", "reject"):
            continue
        row = None
        for cand in (r["item_id"], r["item_id"].split("::part")[0]):
            row = con.execute(
                "SELECT m.memory_id, m.statement, m.reasoning_kind, m.confidence, e.conversation_id, e.harness "
                "FROM derived_memories m JOIN events e ON e.event_id=m.source_event_id WHERE m.memory_id=?", (cand,)).fetchone()
            if row:
                break
        if not row:
            continue
        convs[row["conversation_id"]]["approved" if r["final_verdict"] == "approve" else "rejected"] += 1
        gold.append({"item_id": r["item_id"], "conversation_id": row["conversation_id"], "harness": row["harness"],
                     "verdict": r["final_verdict"], "run_date": r["run_date"], "cause": r.get("cause"),
                     "statement": row["statement"], "reasoning_kind": row["reasoning_kind"], "confidence": row["confidence"]})

    # Deterministic split by conversation, stratified so each set holds approve-heavy,
    # mixed and reject-only conversations.
    split, by_stratum = {}, defaultdict(list)
    for c, n in convs.items():
        by_stratum[_stratum(n["approved"], n["rejected"])].append(c)
    for members in by_stratum.values():
        members.sort(key=_bucket)
        total, cut, acc = len(members), 0, 0.0
        for name, share in SPLIT_SHARES:
            acc += share
            end = round(acc * total)
            for c in members[cut:end]:
                split[c] = name
            cut = end

    OUT.mkdir(parents=True)
    db = sqlite3.connect(OUT / "source.db")
    db.executescript(SCHEMA_SQL)
    n_events = 0
    for c in sorted(convs):
        for row in con.execute("SELECT * FROM events WHERE conversation_id=? ORDER BY observed_at", (c,)):
            db.execute("INSERT OR IGNORE INTO events VALUES (" + ",".join("?" for _ in row) + ")", tuple(row))
            n_events += 1
    db.commit()
    db.close()

    wiki_src, wiki_dst = Path(os.environ.get("LLM_WIKI_PATH", "/wiki")), OUT / "wiki"
    n_pages = 0
    for p in (wiki_src / "WIKI").rglob("*.md"):
        dest = wiki_dst / p.relative_to(wiki_src)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, dest)
        n_pages += 1

    manifest = {"created_at": datetime.now(timezone.utc).isoformat(), "policy": POLICY,
                "conversations": {c: {**convs[c], "split": split[c], "stratum": _stratum(**convs[c])} for c in sorted(convs)},
                "events": n_events, "wiki_pages": n_pages}
    (OUT / "manifest.json").write_text(json.dumps(manifest, indent=1))
    (OUT / "gold.jsonl").write_text("".join(json.dumps(g) + "\n" for g in gold))
    tally = defaultdict(lambda: [0, 0, 0])
    for c, m in manifest["conversations"].items():
        t = tally[m["split"]]
        t[0] += 1
        t[1] += m["approved"]
        t[2] += m["rejected"]
    print(f"events={n_events} wiki_pages={n_pages} gold={len(gold)}")
    for name, (n, a, r) in sorted(tally.items()):
        print(f"{name:5s} conversations={n:3d} approved={a:3d} rejected={r:3d}")


def run(split: str, limit: int | None, tag: str, prompt_file: str | None, conversations: list[str]) -> None:
    manifest = json.loads((OUT / "manifest.json").read_text())
    work = OUT / "runs" / tag
    work.mkdir(parents=True, exist_ok=True)
    os.environ["CMF_STATE_DIR"] = str(work / "state")
    os.environ["CMF_IMPORT_REGISTRY"] = str(work / "import_registry.json")
    os.environ["LLM_WIKI_PATH"] = str(OUT / "wiki")
    os.environ["CMF_LLM_PROVIDER"] = "local"
    os.environ["CMF_LLM_PROVIDERS"] = "local"  # replay must never fall over to a cloud model
    db = work / "journal.db"
    if not db.exists():
        shutil.copy2(OUT / "source.db", db)

    from server.adapters.spark_lock import spark_slot
    from server.consolidation.pipeline import run_reasoning_consolidation
    from server.consolidation.store import ConsolidationStore
    from server.journal.store import SqliteEventStore
    from server.policies.extract import ExtractPolicyV1

    policy = ExtractPolicyV1()
    if prompt_file:
        policy._system = Path(prompt_file).read_text()
    meta = {"tag": tag, "split": split, "version": policy.version, "prompt_file": prompt_file,
            "prompt_sha": hashlib.sha256(policy._system.encode()).hexdigest()[:12]}
    (work / "meta.json").write_text(json.dumps(meta))

    todo = conversations or [c for c, m in sorted(manifest["conversations"].items()) if m["split"] == split]
    if limit:
        todo = todo[:limit]
    for conv in todo:
        marker = work / "done" / (hashlib.sha1(conv.encode()).hexdigest()[:12])
        if marker.exists():
            continue
        started = time.time()
        while True:
            with spark_slot(JOURNAL) as busy:
                if not busy:
                    with SqliteEventStore(db) as js, ConsolidationStore(db) as cs:
                        result = run_reasoning_consolidation(
                            js, cs, policy, conversation_id=conv, wiki_root=OUT / "wiki",
                            proposals_dir=work / "state" / "proposals-docs", merge_threads=True)
                    break
            print("Spark busy; waiting 30s", flush=True)
            time.sleep(30)
        result = {k: (dict(v) if isinstance(v, defaultdict) else v) for k, v in result.items()}
        print(f"{conv} {time.time() - started:.0f}s windows_sent={result['windows_sent_to_model']} "
              f"failed={result['windows_failed']} oversize={result['windows_oversize']} "
              f"episodes={result['episodes_created']} docs={result['doc_proposals_created']}", flush=True)
        if result["windows_failed"]:
            sys.exit(f"window failures in {conv}; stopping to inspect: {result['errors'][:2]}")
        marker.parent.mkdir(exist_ok=True)
        marker.write_text(json.dumps(result))
    dump(work, manifest)


def dump(work: Path, manifest: dict) -> None:
    """Write every surviving episode candidate of this run to candidates.jsonl."""
    con = sqlite3.connect(work / "journal.db")
    con.row_factory = sqlite3.Row
    rows = con.execute(
        "SELECT m.memory_id, m.statement, m.reasoning_kind, m.confidence, m.project, m.thread_key, "
        "m.approval_state, m.evidence_event_ids_json, e.conversation_id "
        "FROM derived_memories m JOIN events e ON e.event_id=m.source_event_id "
        "WHERE m.policy_name='extract' AND m.approval_state!='rejected' AND m.category='episodic' "
        "AND m.superseded_by IS NULL").fetchall()  # survivors only, as the review queue shows them
    with (work / "candidates.jsonl").open("w") as f:
        for r in rows:
            d = dict(r)
            d["split"] = manifest["conversations"].get(d["conversation_id"], {}).get("split")
            f.write(json.dumps(d) + "\n")
    print(f"wrote {len(rows)} candidates -> {work / 'candidates.jsonl'}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["prepare", "run"])
    ap.add_argument("--split", choices=["tune", "dev", "held", "pool"])  # pool = tune+dev, with --conversation
    ap.add_argument("--limit", type=int)
    ap.add_argument("--tag", default="base")
    ap.add_argument("--prompt-file")
    ap.add_argument("--conversation", action="append", default=[])
    a = ap.parse_args()
    if a.action == "prepare":
        prepare()
    else:
        run(a.split, a.limit, a.tag, a.prompt_file, a.conversation)
