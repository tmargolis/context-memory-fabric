#!/usr/bin/env python3
"""Phase 5c: tune the extraction prompt (extract@1.7) offline with DSPy. Never imported by the server.

What is tuned: the episode instructions of the extract prompt (server.policies.extract._EPISODE_INSTRUCTIONS).
The document instructions and the JSON response format stay as they are. The winner is ported back BY HAND
as a plain prompt with a version bump; nothing here touches production.

How it works. DSPy is the proposer, not the evaluator: replaying extraction on one conversation takes
minutes on the Spark, so a MIPROv2 or GEPA run (hundreds of evaluations) is out of reach. Instead, a
hill-climb with few, expensive steps:

    1. replay the current best prompt on a small slice of tune conversations (scripts/replay_extract.py,
       local Spark, run inside cmf-server so the Spark lock is respected)
    2. judge the result with Opus 5.5 medium, no flag (scripts/score_extract_replay.py), and measure how many
       of Todd's approved episodes are still covered (a merged episode that holds them counts)
    3. a dspy.Predict module reads that feedback and rewrites the instructions (local qwen on the Spark,
       through the same lock) in a few directed variants
    4. replay + judge each variant; the best reward becomes the new current prompt

reward = approve_share - RETENTION_WEIGHT * (1 - retention)
  approve_share  share of replayed episode candidates the judge approves
  retention      share of Todd's approved episodes (in the slice) a replayed candidate covers

Splits are by conversation (manifest.json). The loop uses only `tune`. `dev` checks a winner; `held` is the
final gate and needs --confirm-held. All data stays under ~/.cmf/state (outside git); only counts print.

    uv run --group tune python scripts/tune_extract.py --mode baseline            # the slice, unchanged prompt
    uv run --group tune python scripts/tune_extract.py --mode tune --rounds 1     # propose + evaluate variants
    uv run --group tune python scripts/tune_extract.py --mode check --prompt NAME --split dev
    uv run --group tune python scripts/tune_extract.py --mode check --prompt NAME --split held --confirm-held
    uv run --group tune python scripts/tune_extract.py --mode check --prompt baseline --split held --confirm-held

Each replay can run for an hour or more: run it in the background. Replays resume per conversation.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
import types
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import score_extract_replay as S  # noqa: E402  (judge, gold matching, coverage)

TUNE = S.TUNE  # <state>/imports/extract_tune  (frozen replay inputs and run folders)
OUT = S.J.STATE / "extract-tune"  # tuner artifacts: history, proposals (private, outside git)
PROMPTS = TUNE / "prompts"
CONTAINER_TUNE = "/data/cmf/imports/extract_tune"  # the same folder inside cmf-server
RETENTION_WEIGHT = 1.0
SUPPRESS_WEIGHT = 0.5  # round 2: credit for no longer emitting Todd's (non-duplicate) rejects
os.environ.setdefault("DSPY_CACHEDIR", str(OUT / "cache"))

import dspy  # noqa: E402
from dspy.lm15 import Message, Response, TextPart, Usage  # noqa: E402
from server.policies import extract as X  # noqa: E402  (read-only: the starting prompt text)

# Runs inside cmf-server: one local-model completion, taken under the Spark lock.
_HELPER = '''
import asyncio, json, sys, time
from pathlib import Path
from server.adapters.spark_lock import spark_slot
from server.core.config import load_config
from server.providers.lmstudio_client import LMStudioCompatClient

req = json.load(sys.stdin)
cfg = load_config()

async def go():
    c = LMStudioCompatClient(cfg.local_llm_base_url, cfg.local_llm_api_key)
    try:
        r = await c.chat.completions.create(model=cfg.local_llm_model, messages=req["messages"],
                                            temperature=req.get("temperature", 0.7), max_tokens=req.get("max_tokens", 12000))
    finally:
        await c.close()
    return r.choices[0].message.content or ""

while True:
    with spark_slot(Path("/data/cmf/imports/journal/journal.db")) as busy:
        if not busy:
            text = asyncio.run(go())
            break
    time.sleep(30)
print(json.dumps({"text": text}))
'''


class SparkEngine:
    """DSPy 3.5 engine: `complete(Request) -> Response`, one completion through cmf-server (Spark lock)."""

    def __init__(self, temperature: float = 0.7, max_tokens: int = 12000) -> None:
        (TUNE / "spark_complete.py").write_text(_HELPER)
        self._helper = f"{CONTAINER_TUNE}/spark_complete.py"
        self.temperature, self.max_tokens = temperature, max_tokens

    @staticmethod
    def _text(parts) -> str:
        return "".join(p.text for p in parts if isinstance(p, TextPart))

    def complete(self, request):
        msgs = []
        if request.system is not None:
            msgs.append({"role": "system", "content": request.system if isinstance(request.system, str)
                         else self._text(request.system)})
        msgs += [{"role": m.role, "content": self._text(m.parts)} for m in request.messages]
        req = {"messages": msgs, "temperature": self.temperature, "max_tokens": self.max_tokens}
        proc = subprocess.run(["docker", "exec", "-i", "cmf-server", "python", self._helper],
                              input=json.dumps(req), capture_output=True, text=True, timeout=3600)
        if proc.returncode:
            raise RuntimeError(f"spark completion failed: {proc.stderr[-300:]}")
        text = json.loads(proc.stdout.strip().splitlines()[-1])["text"]
        return Response(id=None, model="spark-local", message=Message.assistant([TextPart(text)]),
                        finish_reason="stop", usage=Usage(input_tokens=0, output_tokens=0, total_tokens=0))

    def close(self) -> None:
        pass


def spark_lm() -> dspy.BaseLM:
    return dspy.BaseLM(model="spark-local", model_type="chat", engine=SparkEngine(), cache=False)


class Revise(dspy.Signature):
    """You improve the instructions of an episode-extraction prompt. The prompt reads a conversation window and
    lists the decisions, findings and plans worth remembering as short "episodes". A reviewer rates each
    episode approve or reject. You get the current instructions, feedback from the latest trial (episodes the
    reviewer rejected with reasons, episodes it approved, and approved episodes the trial lost), and a focus.

    Rewrite the instructions so more episodes get approved WITHOUT losing the kinds the reviewer approves.
    Rules: keep every instruction about the JSON fields, thread keys, turn numbers and the private-fixtures
    sentence; change wording and add or sharpen guidance only. State rules generally; never copy names,
    figures, quotes or episode text from the feedback into the instructions. Keep the length within about
    30% of the current text. Return the full revised instructions, with no commentary."""

    current_instructions: str = dspy.InputField()
    feedback: str = dspy.InputField(desc="counts, rejected episodes with reasons, approved examples, lost approved episodes")
    focus: str = dspy.InputField(desc="what this variant should concentrate on")
    revised_instructions: str = dspy.OutputField(desc="the complete revised instructions")


FOCI = [
    "Cut episodes the reviewer rejects as duplicates, process chatter or restatements of an earlier episode: "
    "say what is not an episode, and merge related points into one.",
    "Keep each episode complete: decisions keep their concrete parameters, windows and reasons, so approved "
    "episodes are not lost or thinned out. Tighten only what the reviewer rejects.",
    "Raise the bar for what is durable: prefer decisions, findings and conclusions that matter days later, "
    "and skip routine steps, status updates and one-off task results.",
]


def compose(ep_text: str) -> str:
    return ep_text + "\n" + X._DOC_INSTRUCTIONS + X._RESPONSE_FORMAT


def slice_conversations(n: int) -> list[str]:
    """A deterministic slice of the tune split: half conversations with approved episodes (retention signal),
    half reject-only (the rejects to cut)."""
    manifest = json.loads((TUNE / "manifest.json").read_text())
    tune = {c: m for c, m in manifest["conversations"].items() if m["split"] == "tune"}
    key = lambda c: hashlib.sha1(c.encode()).hexdigest()
    withapp = sorted((c for c, m in tune.items() if m["approved"]), key=key)
    without = sorted((c for c, m in tune.items() if not m["approved"]), key=key)
    k = (n + 1) // 2
    return withapp[:k] + without[:n - min(k, len(withapp))]


def pool_slice(n: int) -> list[str]:
    """Round 2: a deterministic slice of tune+dev, stratified by each conversation's dominant reject cause
    (Todd's causes), allocated in proportion to the pool so no single cause dominates as duplicates did in
    round 1's slice. Conversations with no rejects form their own stratum."""
    from collections import Counter, defaultdict
    manifest = json.loads((TUNE / "manifest.json").read_text())
    pool = {c for c, m in manifest["conversations"].items() if m["split"] in S.POOL}
    causes = defaultdict(Counter)
    for line in (TUNE / "gold.jsonl").read_text().splitlines():
        g = json.loads(line)
        if g["conversation_id"] in pool and g["verdict"] == "reject":
            causes[g["conversation_id"]][g.get("cause") or "other"] += 1
    key = lambda c: hashlib.sha1(c.encode()).hexdigest()
    strata = defaultdict(list)
    for c in sorted(pool, key=key):
        cc = causes.get(c)
        strata[min(cc, key=lambda k: (-cc[k], k)) if cc else "no_reject"].append(c)
    quota = {s: n * len(m) / len(pool) for s, m in strata.items()}
    take = {s: int(q) for s, q in quota.items()}
    for s in sorted(quota, key=lambda s: quota[s] - take[s], reverse=True)[: n - sum(take.values())]:
        take[s] += 1
    return sorted(c for s, m in strata.items() for c in m[: take[s]])


def split_conversations(split: str) -> list[str]:
    manifest = json.loads((TUNE / "manifest.json").read_text())
    return sorted(c for c, m in manifest["conversations"].items() if m["split"] == split)


def replay(tag: str, prompt_name: str, split: str, convs: list[str]) -> None:
    """Run the replay inside cmf-server (Spark lock, journal copy). Resumes per conversation."""
    cmd = ["docker", "exec", "-i", "cmf-server", "python", "-", "run", "--split", split, "--tag", tag,
           "--prompt-file", f"{CONTAINER_TUNE}/prompts/{prompt_name}.txt"]
    for c in convs:
        cmd += ["--conversation", c]
    with (REPO / "scripts" / "replay_extract.py").open() as src:
        proc = subprocess.run(cmd, stdin=src, capture_output=True, text=True)
    (OUT / f"replay_{tag}.log").write_text(proc.stdout + proc.stderr)
    if proc.returncode:
        raise RuntimeError(f"replay {tag} failed; see {OUT / f'replay_{tag}.log'}")


def evaluate(name: str, ep_text: str, split: str, convs: list[str]) -> dict:
    """Replay + judge one prompt on these conversations. Returns the report with detail."""
    PROMPTS.mkdir(exist_ok=True)
    (PROMPTS / f"{name}.txt").write_text(compose(ep_text))
    tag = f"x_{name}_{split}_{len(convs)}"
    print(f"evaluating {name} on {len(convs)} {split} conversations (tag {tag})", flush=True)
    t0 = time.time()
    replay(tag, name, split, convs)
    rep = S.score_run(tag, split, set(convs), calibration=False, detail=True)
    rec = rep["recall"]
    retention = rec["retained"] / rec["approved_gold"] if rec["approved_gold"] else 1.0
    rep["retention"] = round(retention, 4)
    rep["reward"] = round(rep["approve_share"] - RETENTION_WEIGHT * (1 - retention), 4)
    nd = rec["rejected_gold_nondup"]
    rep["suppression"] = round(rec["rejected_gold_nondup_suppressed"] / nd, 4) if nd else 0.0
    rep["reward_v2"] = round(rep["reward"] + SUPPRESS_WEIGHT * rep["suppression"], 4)
    rep["replay_minutes"] = round((time.time() - t0) / 60, 1)
    with (OUT / "history.jsonl").open("a") as f:
        f.write(json.dumps({"name": name, "split": split, "conversations": len(convs), "tag": tag,
                            "candidates": rep["candidates"], "approve_share": rep["approve_share"],
                            "retained": rec["retained"], "approved_gold": rec["approved_gold"],
                            "retention": rep["retention"], "reward": rep["reward"],
                            "suppressed": rec["rejected_gold_nondup_suppressed"], "rejected_nondup": nd,
                            "suppression": rep["suppression"], "reward_v2": rep["reward_v2"],
                            "at": time.strftime("%F %T")}) + "\n")
    print(f"  {name}: candidates {rep['candidates']}, approve_share {rep['approve_share']}, retained "
          f"{rec['retained']}/{rec['approved_gold']}, suppressed {rec['rejected_gold_nondup_suppressed']}/{nd}, "
          f"reward {rep['reward']}, reward_v2 {rep['reward_v2']}", flush=True)
    return rep


def build_feedback(rep: dict, gold_text: dict[str, str]) -> str:
    """Text for the proposer (goes only to the local model): what the reviewer rejected and why, what it approved,
    and which approved episodes this prompt lost."""
    cands, cv, reasons = rep["_cands"], rep["_verdicts"], rep["_reasons"]
    rej = [c for c in cands if cv.get(c["id"]) == "reject"]
    app = [c for c in cands if cv.get(c["id"]) == "approve"]
    lost = [r for r in rep["_gold_rows"] if r["verdict"] == "approve" and not r["matched"]]
    lines = [f"{len(cands)} episodes: {len(app)} approved, {len(rej)} rejected. "
             f"{len(lost)} of {rep['recall']['approved_gold']} previously approved episodes were lost.", "", "REJECTED:"]
    for c in rej[:14]:
        lines.append(f"- {c['item']['statement'][:280]} || reviewer: {(reasons.get(c['id']) or '')[:200]}")
    lines += ["", "APPROVED (keep producing this kind):"]
    lines += [f"- {c['item']['statement'][:220]}" for c in app[:6]]
    lines += ["", "LOST (approved before, not produced now):"]
    lines += [f"- {gold_text.get(r['id'], '')[:280]}" for r in lost[:6]]
    return "\n".join(lines)


def valid(new: str, cur: str) -> bool:
    return (bool(new.strip()) and 0.7 * len(cur) <= len(new) <= 1.4 * len(cur)
            and "thread_key" in new and "tests/fixtures/ms7_eval" in new and "Respond with JSON only" not in new)


def propose(cur: str, feedback: str, n: int) -> list[str]:
    lm = spark_lm()
    out = []
    for focus in FOCI[:n]:
        for attempt in range(3):
            with dspy.context(lm=lm):
                pred = dspy.Predict(Revise)(current_instructions=cur, feedback=feedback, focus=focus)
            new = (pred.revised_instructions or "").strip()
            if valid(new, cur):
                out.append(new)
                break
            print(f"  proposal rejected (attempt {attempt + 1}): length {len(new)} vs {len(cur)}", flush=True)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--mode", required=True, choices=["baseline", "tune", "check"])
    ap.add_argument("--slice", type=int, default=8, help="tune conversations per evaluation (default 8)")
    ap.add_argument("--rounds", type=int, default=1)
    ap.add_argument("--variants", type=int, default=3, choices=[1, 2, 3])
    ap.add_argument("--prompt", help="check: a prompt name under prompts/ (episode instructions), or 'baseline'")
    ap.add_argument("--split", default="dev", choices=["tune", "dev", "held"])
    ap.add_argument("--confirm-held", action="store_true", help="required to touch the held-out gate set")
    ap.add_argument("--pool", action="store_true", help="round 2: slice tune+dev stratified by reject cause")
    ap.add_argument("--label", default="", help="suffix for a repeat run of the same prompt, e.g. _r2")
    ap.add_argument("--list-slice", action="store_true", help="print the slice's counts and exit (no replay)")
    args = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    assert compose(X._EPISODE_INSTRUCTIONS) == X._EXTRACT_SYSTEM, "prompt composition no longer matches extract.py"
    if args.split == "held" and not args.confirm_held:
        sys.exit("the held-out set is the final gate; pass --confirm-held")
    gold_text = {json.loads(l)["item_id"]: json.loads(l)["statement"] for l in (TUNE / "gold.jsonl").read_text().splitlines()}

    if args.mode == "check":
        name = args.prompt or sys.exit("--prompt is required")
        ep = X._EPISODE_INSTRUCTIONS if name == "baseline" else (OUT / "proposals" / f"{name}.txt").read_text()
        rep = evaluate(f"{name}", ep, args.split, split_conversations(args.split))
        print(json.dumps({k: v for k, v in rep.items() if not k.startswith("_")}, indent=1))
        return 0

    convs = pool_slice(args.slice) if args.pool else slice_conversations(args.slice)
    src, tag_part = ("pool", f"pool{args.slice}") if args.pool else ("tune", f"slice{args.slice}")
    if args.list_slice:
        from collections import Counter
        rows = [json.loads(l) for l in (TUNE / "gold.jsonl").read_text().splitlines()]
        rows = [r for r in rows if r["conversation_id"] in set(convs)]
        print(f"{len(convs)} conversations, {len(rows)} gold: "
              f"{dict(Counter(r['verdict'] if r['verdict'] == 'approve' else 'reject:' + (r.get('cause') or 'other') for r in rows))}")
        return 0
    best_ep, best_name = X._EPISODE_INSTRUCTIONS, "baseline"
    best = evaluate(f"baseline_{tag_part}{args.label}", best_ep, src, convs)
    if args.mode == "baseline":
        return 0
    (OUT / "proposals").mkdir(exist_ok=True)
    for rnd in range(1, args.rounds + 1):
        print(f"round {rnd}: proposing {args.variants} variants from {best_name}", flush=True)
        variants = propose(best_ep, build_feedback(best, gold_text), args.variants)
        for i, ep in enumerate(variants, 1):
            name = f"r{rnd}v{i}"
            (OUT / "proposals" / f"{name}.txt").write_text(ep)
            rep = evaluate(f"{name}_slice{args.slice}", ep, "tune", convs)
            if rep["reward"] > best["reward"]:
                best, best_ep, best_name = rep, ep, name
        print(f"round {rnd} best: {best_name} reward {best['reward']}", flush=True)
    (OUT / "best_episode_instructions.txt").write_text(best_ep)
    print(f"best {best_name}: reward {best['reward']} -> {OUT / 'best_episode_instructions.txt'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
