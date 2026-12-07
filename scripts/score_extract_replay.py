#!/usr/bin/env python3
"""Phase 5c: score a replay with the review judge (Opus 5.5 medium, no flag by default).

Local files only; model calls go to Anthropic (the judge), as the Phase 2 review
evals did. Reads <state>/imports/extract_tune/runs/<tag>/ (made by
scripts/replay_extract.py) and gold.jsonl (Todd's recorded verdicts), writes
judge outputs under runs/<tag>/judge/. Prints counts and rates only, no text.

What it reports for one replay:
  approve_share   share of replayed episode candidates the judge approves
  calibration     the same judge on the production episodes Todd decided in the
                  same conversations, against his verdicts (agreement, false approves)
  recall          of Todd's approved episodes, how many have a replayed candidate
                  that matches them, and how many of those the judge approves

    python scripts/score_extract_replay.py --tag base_dev --split dev
"""

from __future__ import annotations

import argparse
import difflib
import json
import re
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import eval_review_judge as J  # noqa: E402  (reuses the judge prompt, rules and provider call)

TUNE = J.STATE / "imports" / "extract_tune"
CHUNK = 30  # items per judge call; candidates are ordered by conversation so duplicates sit together
MATCH = 0.55  # statement similarity treated as the same item (same threshold as the B10 report)


def norm(s: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", (s or "").lower()))


def parts(statement: str) -> list[str]:
    pieces = [p.strip() for p in re.split(r"\(\d+\)\s*", statement or "") if p.strip()]
    return pieces or [statement or ""]


def similar(a: str, b: str) -> float:
    return max(difflib.SequenceMatcher(None, norm(x), norm(y)).ratio() for x in parts(a) for y in parts(b))


_STOP = set("the a an and or of to in on for with that this is are was were be been it its as by at from not but "
            "user users assistant decided decision todd chose planned wants want will would should which their they "
            "them also than then into over about after before while when where what who how all any each more most "
            "one two new use used using made make has have had does did do".split())


def content_tokens(s: str) -> set[str]:
    return {t for t in norm(s).split() if len(t) > 2 and t not in _STOP}


COVER = 0.45  # share of the gold episode's content words a candidate must contain (calibrated on the merged-episode cases)


def coverage(gold: str, cand: str) -> float:
    """Merge-aware: how much of the gold episode's content a single candidate contains.
    A replay that folds two of Todd's episodes into one larger one still covers both."""
    c = content_tokens(cand)

    def share(text: str) -> float:
        g = content_tokens(text)
        return len(g & c) / len(g) if g else 0.0

    # whole statement, or the average over its numbered parts (a merged candidate may phrase each part briefly)
    return max(share(gold), sum(share(p) for p in parts(gold)) / len(parts(gold)))


POOL = ("tune", "dev")  # round 2 tunes on tune+dev; held and the temporal set stay out


def in_split(conv_split: str | None, split: str) -> bool:
    return conv_split in POOL if split == "pool" else conv_split == split


def load_candidates(run_dir: Path, split: str, convs: set[str] | None = None) -> list[dict]:
    manifest = json.loads((TUNE / "manifest.json").read_text())
    con = sqlite3.connect(f"file:{run_dir / 'journal.db'}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    rows = con.execute(
        "SELECT m.memory_id, m.statement, m.reasoning_kind, m.confidence, m.project, m.thread_key, m.reason, "
        "m.event_date, m.date_precision, m.evidence_event_ids_json, e.conversation_id, e.harness "
        "FROM derived_memories m JOIN events e ON e.event_id=m.source_event_id "
        "WHERE m.policy_name='extract' AND m.category='episodic' AND m.approval_state!='rejected' "
        "AND m.superseded_by IS NULL ORDER BY m.event_date, e.conversation_id, m.memory_id").fetchall()
    out = []
    for r in rows:
        if not in_split(manifest["conversations"].get(r["conversation_id"], {}).get("split"), split):
            continue
        if convs is not None and r["conversation_id"] not in convs:
            continue
        out.append({
            "id": r["memory_id"], "conversation_id": r["conversation_id"],
            "item": {"statement": r["statement"], "kind": r["reasoning_kind"], "project": r["project"],
                     "event_date": r["event_date"], "date_precision": r["date_precision"], "thread_key": r["thread_key"],
                     "confidence": r["confidence"], "policy_version": "1.7", "rationale": r["reason"],
                     "evidence_turns": len(json.loads(r["evidence_event_ids_json"] or "[]")), "harness": r["harness"]},
        })
    # Stand-in for the nightly duplicate check (same as scripts/build_review_eval.py): the last 3 earlier
    # items on the same thread that sit in a previous judge chunk, shown with the item.
    seen: dict[str, list[tuple[int, str]]] = {}
    for idx, c in enumerate(out):
        tk = c["item"].get("thread_key")
        if tk:
            prior = [t for ch, t in seen.get(tk, []) if ch != idx // CHUNK][-3:]
            c["item"]["earlier_same_thread"] = [t[:200] for t in prior]
            seen.setdefault(tk, []).append((idx // CHUNK, c["item"]["statement"] or ""))
    return out


def load_gold(split: str, convs: set[str] | None = None) -> list[dict]:
    manifest = json.loads((TUNE / "manifest.json").read_text())
    gold = []
    for line in (TUNE / "gold.jsonl").read_text().splitlines():
        g = json.loads(line)
        if in_split(manifest["conversations"][g["conversation_id"]]["split"], split) and (convs is None or g["conversation_id"] in convs):
            gold.append({
                "id": g["item_id"], "conversation_id": g["conversation_id"], "verdict": g["verdict"],
                "cause": g.get("cause"),
                "item": {"statement": g["statement"], "kind": g["reasoning_kind"], "confidence": g["confidence"],
                         "policy_version": "1.7", "harness": g["harness"]},
            })
    gold.sort(key=lambda g: (g["conversation_id"], g["id"]))
    return gold


def stored_verdicts() -> dict[str, str]:
    """Opus 5.5 medium no-flag verdicts on the production episodes, from the Phase 2 eval run
    (whole nightly runs, full item context, batch peers), keyed by item_id."""
    rows = {}
    for line in (J.EVAL_DIR / "all.jsonl").read_text().splitlines():
        r = json.loads(line)
        rows[(r["run_id"], r["label"])] = r["item_id"]
    out = {}
    for line in (J.EVAL_DIR / "results" / "anthropic_claude-opus-5-5_noflag_med.jsonl").read_text().splitlines():
        rec = json.loads(line)
        for label, v in rec["verdicts"].items():
            if (rec["run_id"], label) in rows:
                out[rows[(rec["run_id"], label)]] = v.get("verdict")
    return out


def judge(items: list[dict], out_file: Path, model: str, effort: str, env: dict, system: str) -> tuple[dict[str, str], dict[str, str]]:
    """Judge items in chunks; returns ({item id: approve|reject|None}, {item id: reason}). Resumes from out_file."""
    done: dict[str, dict] = {}
    if out_file.is_file():
        for line in out_file.read_text().splitlines():
            rec = json.loads(line)
            done[rec["chunk"]] = rec
    verdicts: dict[str, str] = {}
    reasons: dict[str, str] = {}
    t_in = t_out = 0
    with out_file.open("a") as fh:
        for k in range(0, len(items), CHUNK):
            chunk = items[k:k + CHUNK]
            key = f"{k}:{len(chunk)}"
            if key not in done:
                labelled = []
                for n, it in enumerate(chunk, 1):
                    d = dict(it["item"])
                    d.update(label=f"EP{n}", item_type="episode")
                    labelled.append(d)
                for attempt in range(5):
                    try:
                        text, ci, co = J.call("anthropic", model, system, json.dumps(labelled, ensure_ascii=False), env)
                    except (TimeoutError, OSError, RuntimeError):
                        if attempt == 4:
                            raise
                        time.sleep(30 * (attempt + 1))
                        continue
                    if J.parse_verdicts(text) or attempt == 4:
                        break
                parsed = J.parse_verdicts(text)
                done[key] = {"chunk": key, "in": ci, "out": co,
                             "verdicts": {it["id"]: (parsed.get(f"EP{n}") or {}).get("verdict") for n, it in enumerate(chunk, 1)},
                             "reasons": {it["id"]: (parsed.get(f"EP{n}") or {}).get("reason") for n, it in enumerate(chunk, 1)}}
                fh.write(json.dumps(done[key]) + "\n")
                fh.flush()
            verdicts.update(done[key]["verdicts"])
            reasons.update({k: v for k, v in done[key].get("reasons", {}).items() if v})
            t_in += done[key]["in"]
            t_out += done[key]["out"]
    print(f"  judged {len(items)} items; tokens in {t_in:,} out {t_out:,}", flush=True)
    return verdicts, reasons


def judge_system() -> str:
    system = J.SYSTEM.replace("approve|reject|flag", "approve|reject") + J.rules_text()
    return system.replace("# Rules\n\n", J.NO_FLAG + "# Rules\n\n", 1)


def score_run(tag: str, split: str, convs: set[str] | None = None, model: str = "claude-opus-5-5",
              effort: str = "medium", calibration: bool = True, env: dict | None = None, detail: bool = False) -> dict:
    """Score one replay (optionally only some conversations). Returns the report dict; with detail=True the
    report also carries the per-item judge verdicts/reasons and per-gold matches (text lives in the files, not here)."""
    J.EFFORT = effort
    run_dir = TUNE / "runs" / tag
    jdir = run_dir / "judge"
    jdir.mkdir(exist_ok=True)
    env = env or J.load_env()
    suffix = f"{model}_{effort}_{split}" + (f"_{len(convs)}c" if convs is not None else "") + "_v2"

    cands = load_candidates(run_dir, split, convs)
    gold = load_gold(split, convs)
    print(f"{tag}/{split}: {len(cands)} candidates, {len(gold)} gold episodes", flush=True)
    cv, reasons = judge(cands, jdir / f"candidates_{suffix}.jsonl", model, effort, env, judge_system())
    counts = Counter(cv.get(c["id"]) or "no_answer" for c in cands)
    n = len(cands)
    report: dict = {"candidates": n, "verdicts": dict(counts), "approve_share": round(counts["approve"] / max(n, 1), 4)}

    if calibration:
        gv = stored_verdicts()  # no new calls: the same judge, judged under the real nightly conditions
        agree = sum(gv.get(g["id"]) == g["verdict"] for g in gold)
        report["calibration"] = {
            "n": len(gold), "agree": round(agree / max(len(gold), 1), 4),
            "false_approve": sum(gv.get(g["id"]) == "approve" and g["verdict"] == "reject" for g in gold),
            "missed_approve": sum(gv.get(g["id"]) != "approve" and g["verdict"] == "approve" for g in gold),
            "judge_approve_share_on_gold": round(sum(gv.get(g["id"]) == "approve" for g in gold) / max(len(gold), 1), 4),
        }

    # Todd's decided episodes: a replayed candidate from the same conversation matches (similar wording) or
    # covers (merge-aware: one larger candidate holds most of the gold episode's content words) it.
    by_conv = defaultdict(list)
    for c in cands:
        by_conv[c["conversation_id"]].append(c)
    gold_rows = []
    for g in gold:
        pool = by_conv[g["conversation_id"]]
        sims = [(similar(g["item"]["statement"], c["item"]["statement"]), c) for c in pool]
        covs = [(coverage(g["item"]["statement"], c["item"]["statement"]), c) for c in pool]
        bs, bc = max(sims, key=lambda t: t[0], default=(0.0, None))
        cs, cc = max(covs, key=lambda t: t[0], default=(0.0, None))
        matched = bc if bs >= MATCH else (cc if cs >= COVER else None)
        gold_rows.append({"id": g["id"], "verdict": g["verdict"], "cause": g.get("cause"),
                          "matched": bool(matched), "sim": round(bs, 3),
                          "cover": round(cs, 3), "replay_id": matched["id"] if matched else None,
                          "replay_judge": cv.get(matched["id"]) if matched else None})
    appr = [r for r in gold_rows if r["verdict"] == "approve"]
    rej = [r for r in gold_rows if r["verdict"] == "reject"]
    report["recall"] = {
        "approved_gold": len(appr),
        "retained": sum(r["matched"] for r in appr),
        "retained_and_judge_approved": sum(r["replay_judge"] == "approve" for r in appr),
        "rejected_gold": len(rej),
        "rejected_gold_still_emitted": sum(r["matched"] for r in rej),
        "rejected_gold_emitted_and_judge_approved": sum(r["replay_judge"] == "approve" for r in rej),
        # Suppression of Todd's rejects, duplicates left out: a duplicate repeats content an approved candidate
        # already covers, so it always "matches"; the judge (earlier_same_thread) scores duplicates instead.
        "rejected_gold_nondup": sum(r["cause"] != "duplicate" for r in rej),
        "rejected_gold_nondup_suppressed": sum(r["cause"] != "duplicate" and not r["matched"] for r in rej),
    }
    (jdir / f"report_{suffix}.json").write_text(json.dumps({"report": report, "gold_rows": gold_rows}, indent=1))
    if detail:
        report["_cands"], report["_verdicts"], report["_reasons"], report["_gold_rows"] = cands, cv, reasons, gold_rows
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--tag", required=True)
    ap.add_argument("--split", required=True, choices=["tune", "dev", "held", "pool"])
    ap.add_argument("--model", default="claude-opus-5-5")
    ap.add_argument("--effort", default="medium")
    ap.add_argument("--no-calibration", action="store_true", help="skip the calibration block")
    args = ap.parse_args()
    print(json.dumps(score_run(args.tag, args.split, None, args.model, args.effort, not args.no_calibration), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
