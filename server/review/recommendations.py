"""Recommended review verdicts, for the nightly auto-review (2026-10-08).

A scheduled task in whatever harness the user chooses (docs/NIGHTLY-REVIEW.md)
reviews what the pollers staged, using CMF's MCP tools:

1. `get_batch` hands it the review rules and the items no run has looked at yet
   (pending tier-1 episodes and doc proposals, oldest first, at most 50), with
   a run id.
2. It judges each item and calls `record`, which stores approve / reject /
   flag recommendations and returns the morning summary: EP and DOC tables,
   flagged items first, and how to confirm. A recommendation changes nothing
   in the review queue, memory or the wiki.
3. In the morning the user confirms in that chat with one "yes". `confirm`
   records the verdicts through the same review functions a person uses, then
   `go_live` applies the approved docs and starts promoting the approved
   episodes in a background process (one at a time, each holding the Spark
   slot), so nothing else needs confirming.

Doc proposals from extract@1.7 are additive (mode="append"): the batch shows
the addition and where it goes, and confirming applies exactly the reviewed
rendering. The additive-rebuild workflow (rebuild_proposal_id) was retired at
1.7's activation; the column stays so earlier runs still read back.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any, Optional
import uuid

from server.core.env import review_rules_path
from server.journal.store import DEFAULT_JOURNAL_PATH
from server.review.chains import broken_coverage, describe, describe_unnamed, unnamed_cover
from server.review.duplicates import find_duplicates

VERDICTS = ("approve", "reject", "flag")
MAX_BATCH = 50
RULES_PATH = Path(__file__).with_name("review_rules.md")

SCHEMA = """
CREATE TABLE IF NOT EXISTS review_runs (
    run_id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    recorded_at TEXT,
    confirmed_at TEXT,
    closed_at TEXT,
    close_reason TEXT,
    item_count INTEGER NOT NULL,
    items_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS review_recommendations (
    run_id TEXT NOT NULL,
    label TEXT NOT NULL,
    item_type TEXT NOT NULL,
    item_id TEXT NOT NULL,
    verdict TEXT NOT NULL,
    reason TEXT NOT NULL,
    rebuild_proposal_id TEXT,
    rebuilt_as TEXT,
    summary TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    final_verdict TEXT,
    decided_at TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (run_id, item_id)
);
CREATE INDEX IF NOT EXISTS idx_review_recommendations_item ON review_recommendations(item_id);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def review_rules() -> str:
    """The generic rules, plus the operator's own (CMF_REVIEW_RULES_PATH, else <state>/review-rules.md)."""
    text = RULES_PATH.read_text(encoding="utf-8").strip()
    path = review_rules_path()
    if path.is_file():
        text += "\n\n## Your own rules\n\n" + path.read_text(encoding="utf-8").strip()
    return text


class RecommendationStore:
    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else DEFAULT_JOURNAL_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path))
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(review_runs)")}
        for col in ("closed_at", "close_reason"):  # added 2026-10-18 for close_run
            if col not in cols:
                self._conn.execute(f"ALTER TABLE review_runs ADD COLUMN {col} TEXT")
        rec_cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(review_recommendations)")}
        if "rebuilt_as" not in rec_cols:  # added with the rebuild step; confirm never reads it (unlike rebuild_proposal_id)
            self._conn.execute("ALTER TABLE review_recommendations ADD COLUMN rebuilt_as TEXT")
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "RecommendationStore":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def seen_item_ids(self) -> set[str]:
        """Items already handed to a run that recorded recommendations."""
        rows = self._conn.execute(
            "SELECT item_id FROM review_recommendations WHERE status IN ('pending', 'confirmed', 'overridden', 'skipped')"
        ).fetchall()
        return {r["item_id"] for r in rows}

    def start_run(self, items: list[dict[str, Any]]) -> str:
        run_id = "rr_" + datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
        self._conn.execute(
            "INSERT INTO review_runs (run_id, started_at, item_count, items_json) VALUES (?, ?, ?, ?)",
            (run_id, _now(), len(items), json.dumps([
                {"label": i["label"], "item_type": i["item_type"], "item_id": i["item_id"],
                 "shown": (i.get("target_path") if i["item_type"] == "doc" else i.get("statement")) or i["item_id"]}
                for i in items
            ])),
        )
        self._conn.commit()
        return run_id

    def run(self, run_id: str) -> Optional[sqlite3.Row]:
        return self._conn.execute("SELECT * FROM review_runs WHERE run_id = ?", (run_id,)).fetchone()

    def latest_unconfirmed_run(self) -> Optional[str]:
        row = self._conn.execute(
            "SELECT run_id FROM review_runs WHERE recorded_at IS NOT NULL AND confirmed_at IS NULL "
            "AND closed_at IS NULL ORDER BY recorded_at DESC LIMIT 1"
        ).fetchone()
        return row["run_id"] if row else None

    def unconfirmed_runs(self) -> list[str]:
        rows = self._conn.execute(
            "SELECT run_id FROM review_runs WHERE recorded_at IS NOT NULL AND confirmed_at IS NULL "
            "AND closed_at IS NULL ORDER BY recorded_at"
        ).fetchall()
        return [r["run_id"] for r in rows]

    def save(self, run_id: str, recs: list[dict[str, Any]]) -> None:
        now = _now()
        with self._conn:
            for r in recs:
                self._conn.execute(
                    """INSERT OR REPLACE INTO review_recommendations
                       (run_id, label, item_type, item_id, verdict, reason, rebuild_proposal_id, summary, status, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)""",
                    (run_id, r["label"], r["item_type"], r["item_id"], r["verdict"], r["reason"],
                     r.get("rebuild_proposal_id"), r.get("summary"), now),
                )
            self._conn.execute("UPDATE review_runs SET recorded_at = ? WHERE run_id = ?", (now, run_id))

    def recommendations(self, run_id: str) -> list[sqlite3.Row]:
        return self._conn.execute(
            "SELECT * FROM review_recommendations WHERE run_id = ? ORDER BY item_type DESC, CAST(SUBSTR(label, 3) AS INTEGER), label",
            (run_id,),
        ).fetchall()

    def decide(self, run_id: str, item_id: str, status: str, final_verdict: Optional[str]) -> None:
        self._conn.execute(
            "UPDATE review_recommendations SET status = ?, final_verdict = ?, decided_at = ? WHERE run_id = ? AND item_id = ?",
            (status, final_verdict, _now(), run_id, item_id),
        )
        self._conn.commit()

    def set_rebuild(self, run_id: str, item_id: str, new_id: str) -> None:
        """Link a rejected item to the new item staged in its place (the rebuild step)."""
        self._conn.execute("UPDATE review_recommendations SET rebuilt_as = ? WHERE run_id = ? AND item_id = ?",
                           (new_id, run_id, item_id))
        self._conn.commit()

    def mark_closed(self, run_id: str, reason: Optional[str]) -> int:
        """Close a run; its still-pending recommendations become 'closed'. Returns how many."""
        now = _now()
        with self._conn:
            released = self._conn.execute(
                "UPDATE review_recommendations SET status = 'closed', decided_at = ? WHERE run_id = ? AND status = 'pending'",
                (now, run_id),
            ).rowcount
            self._conn.execute("UPDATE review_runs SET closed_at = ?, close_reason = ? WHERE run_id = ?",
                               (now, reason, run_id))
        return released

    def mark_confirmed(self, run_id: str) -> None:
        self._conn.execute("UPDATE review_runs SET confirmed_at = ? WHERE run_id = ?", (_now(), run_id))
        self._conn.commit()


# --- batch ------------------------------------------------------------------------


def _doc_shape(proposal: Any, wiki_root: Optional[Path]) -> dict[str, Any]:
    """What a reviewer needs to judge a doc: the addition and where it lands, or a replacement's size."""
    shape: dict[str, Any] = {"mode": getattr(proposal, "mode", "replace")}
    if getattr(proposal, "addition", None):
        shape.update(addition=proposal.addition, target_heading=proposal.target_heading)
    if getattr(proposal, "conflicts_with", None):
        shape["conflicts_with"] = proposal.conflicts_with
    if proposal.operation == "update" and wiki_root is not None:
        live = wiki_root / proposal.target_path
        if not live.is_file():
            shape["live_page"] = "missing"
        else:
            shape["live_page_lines"] = len(live.read_text(encoding="utf-8", errors="replace").splitlines())
    return shape


def _run_name(started_at: Optional[str]) -> str:
    """A run's Chicago-local date, 'Nov 12' (run ids carry a UTC time; the 11:11 PM run lands on the next UTC day)."""
    from zoneinfo import ZoneInfo

    try:
        started = datetime.fromisoformat(started_at or "")
    except ValueError:
        return "earlier run"
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    local = started.astimezone(ZoneInfo("America/Chicago"))
    return f"{local.strftime('%b')} {local.day}"


def _earlier_unconfirmed_episodes(store: RecommendationStore, mirrors_by_id: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Episodes of runs the user has not confirmed yet, as comparison rows for find_duplicates."""
    rows: list[dict[str, Any]] = []
    for run_id in store.unconfirmed_runs():
        run = store.run(run_id)
        verdicts = {r["item_id"]: r["verdict"] for r in store.recommendations(run_id)}
        name = _run_name(run["started_at"] if run else None)
        for it in json.loads(run["items_json"] or "[]") if run else []:
            if it.get("item_type") != "episode":
                continue
            m = mirrors_by_id.get(it["item_id"], {})
            rows.append({
                "ref": f"{name} {it['label']} ({verdicts.get(it['item_id'], 'pending')})",
                "item_id": it["item_id"],
                "thread_key": m.get("thread_key"),
                "conversation_id": m.get("conversation_id"),
            })
    return rows


def build_batch(
    store: RecommendationStore,
    *,
    max_items: int = MAX_BATCH,
    episode_base_dir: Optional[Path] = None,
    proposals_dir: Optional[Path] = None,
    wiki_root: Optional[Path] = None,
) -> dict[str, Any]:
    """Start a run over the pending items no earlier run has recommended on."""
    from server.episode_proposals import attach_valid_at, list_episode_mirrors
    from server.proposals import list_proposals

    max_items = max(1, min(int(max_items), MAX_BATCH))
    seen = store.seen_item_ids()

    queued = list_episode_mirrors(tier="tier1", approval_state="queued_for_review", base_dir=episode_base_dir)
    episodes = [m for m in queued if m.get("memory_id") and m["memory_id"] not in seen]
    episodes.sort(key=lambda m: m.get("written_at") or "")
    docs = [p for p in list_proposals(status="pending_review", proposals_dir=proposals_dir) if p.provider == "wiki" and p.proposal_id not in seen]
    docs.sort(key=lambda p: p.created_at or "")

    # Docs are fewer and slower to judge; give them up to a fifth of the batch.
    doc_take = min(len(docs), max(max_items // 5, max_items - len(episodes)))
    ep_take = min(len(episodes), max_items - doc_take)

    items: list[dict[str, Any]] = []
    for i, m in enumerate(attach_valid_at(episodes[:ep_take], db_path=store.db_path), 1):
        items.append({
            "label": f"EP{i}",
            "item_type": "episode",
            "item_id": m["memory_id"],
            "kind": m.get("reasoning_kind"),
            "statement": m.get("statement"),
            "driving_question": m.get("driving_question"),
            "rationale": m.get("rationale"),
            "project": m.get("project"),
            "harness": m.get("harness"),
            "conversation_id": m.get("conversation_id"),
            "thread_key": m.get("thread_key"),
            "evidence_turns": len(m.get("evidence_event_ids") or []),
            "valid_at": m["valid_at"],
            "date_precision": m["date_precision"],
            "written_at": m.get("written_at"),
        })
    for i, p in enumerate(docs[:doc_take], 1):
        items.append({
            "label": f"DOC{i}",
            "item_type": "doc",
            "item_id": p.proposal_id,
            "operation": p.operation,
            "target_path": p.target_path,
            "statement": getattr(p, "statement", None) or p.rationale[:300],
            "rationale": p.rationale,
            "project": getattr(p, "source_project", None),
            "conversation_id": getattr(p, "source_conversation_id", None),
            "valid_at": getattr(p, "source_date", None),
            "created_at": p.created_at,
            **_doc_shape(p, wiki_root),
        })

    # Cross-run duplicates: mark episodes that repeat one from a run still awaiting confirmation.
    ep_items = [i for i in items if i["item_type"] == "episode"]
    if ep_items:
        hits = find_duplicates(ep_items, _earlier_unconfirmed_episodes(store, {m["memory_id"]: m for m in queued if m.get("memory_id")}))
        for item in ep_items:
            item.update(hits.get(item["label"], {}))

    run_id = store.start_run(items) if items else None
    return {
        "run_id": run_id,
        "rules": review_rules(),
        "items": items,
        "remaining": {"episodes": len(episodes) - ep_take, "docs": len(docs) - doc_take},
        "unconfirmed_runs": store.unconfirmed_runs(),
    }


# --- record -----------------------------------------------------------------------


def _run_verdicts(store: RecommendationStore, run_id: str) -> dict[str, tuple[str, str]]:
    """label -> (verdict, reason) as the run stands: the user's final verdict once decided;
    an item left in the queue (skipped, closed, flagged) counts as 'flag', i.e. kept."""
    out: dict[str, tuple[str, str]] = {}
    for r in store.recommendations(run_id):
        if r["status"] in ("confirmed", "overridden"):
            v = r["final_verdict"] or r["verdict"]
        elif r["status"] == "pending":
            v = r["verdict"]
        else:
            v = "flag"
        out[r["label"]] = (v, r["reason"])
    return out


def _other_run_verdicts(store: RecommendationStore, run_id: str) -> dict[str, dict[str, tuple[str, str]]]:
    """Verdicts of the other unconfirmed runs, by run name ('Nov 29'), for cross-run references."""
    out: dict[str, dict[str, tuple[str, str]]] = {}
    for other in store.unconfirmed_runs():
        if other == run_id:
            continue
        run = store.run(other)
        out.setdefault(_run_name(run["started_at"] if run else None), {}).update(_run_verdicts(store, other))
    return out


def record(store: RecommendationStore, run_id: str, recommendations: list[dict[str, Any]],
           proposals_dir: Optional[Path] = None) -> dict[str, Any]:
    """Validate and store a run's recommendations; return the morning summary."""
    from server.proposals import get_proposal

    run = store.run(run_id)
    if run is None:
        raise ValueError(f"Unknown run_id {run_id!r}. Start one with get_review_batch.")
    if run["confirmed_at"]:
        raise ValueError(f"Run {run_id} is already confirmed.")
    if run["closed_at"]:
        raise ValueError(f"Run {run_id} was closed.")
    items = {i["label"]: i for i in json.loads(run["items_json"])}
    by_id = {i["item_id"]: i for i in items.values()}

    saved, errors = [], []
    for rec in recommendations:
        key = rec.get("label") or rec.get("item_id")
        item = items.get(key) or by_id.get(key)
        verdict = (rec.get("verdict") or "").strip().lower()
        reason = (rec.get("reason") or "").strip()
        if item is None:
            errors.append(f"{key!r}: not an item of run {run_id}")
            continue
        if verdict not in VERDICTS:
            errors.append(f"{item['label']}: verdict {verdict!r} is not one of {', '.join(VERDICTS)}")
            continue
        if not reason:
            errors.append(f"{item['label']}: a reason is required")
            continue
        if rec.get("rebuild_proposal_id"):
            errors.append(f"{item['label']}: rebuild_proposal_id was retired with extract@1.7; "
                          "proposals are additive now, so judge the proposal itself")
            continue
        if verdict == "reject" and unnamed_cover(item["label"], reason):
            errors.append(describe_unnamed(item["label"]))
            continue
        shown = item.get("shown")
        if item["item_type"] == "episode":
            shown = (rec.get("summary") or "").strip() or shown
        saved.append({**item, "verdict": verdict, "reason": reason, "rebuild_proposal_id": None, "summary": shown})

    # Chained rejections: "duplicate of EP21" is refused when EP21 is rejected outright too.
    # Judge against what this run already holds plus this call, so a partial re-record is checked whole.
    combined = {**_run_verdicts(store, run_id), **{s["label"]: (s["verdict"], s["reason"]) for s in saved}}
    broken = broken_coverage(combined, run_name=_run_name(run["started_at"]),
                             other_runs=_other_run_verdicts(store, run_id))
    this_call = {s["label"] for s in saved}
    for label, refs in broken.items():
        if label in this_call:
            errors.append(describe(label, refs))
        else:
            errors.append(f"{describe(label, refs)} (recorded earlier; record it again)")
    saved = [s for s in saved if s["label"] not in broken]

    missing = [label for label, i in items.items() if i["item_id"] not in {s["item_id"] for s in saved}]
    store.save(run_id, saved)
    return {"run_id": run_id, "recorded": len(saved), "errors": errors, "not_recommended": missing,
            "summary": format_summary(store, run_id, proposals_dir=proposals_dir)}


# --- summary ----------------------------------------------------------------------


def _cell(text: Optional[str], limit: int = 180) -> str:
    text = " ".join((text or "").split()).replace("|", "\\|")
    return text if len(text) <= limit else text[: limit - 1] + "…"


_VERDICT_WORD = {"approve": "**Approve.**", "reject": "**Reject.**", "flag": "**Flag.**"}


def _json_link(store: RecommendationStore, row: sqlite3.Row, *,
               episode_base_dir: Optional[Path] = None, proposals_dir: Optional[Path] = None) -> str:
    """Resolve the current JSON location, including files moved after review."""
    from server.episode_proposals import _locate_mirror, get_episode_proposals_dir
    from server.proposals import _locate_proposal_file, get_proposals_dir

    if row["item_type"] == "episode":
        root = episode_base_dir
        if root is None and store.db_path != DEFAULT_JOURNAL_PATH:
            root = store.db_path.parent / "proposals-episode"
        path = _locate_mirror(row["item_id"], get_episode_proposals_dir(root))
    else:
        root = proposals_dir
        if root is None and store.db_path != DEFAULT_JOURNAL_PATH:
            root = store.db_path.parent / "proposals-docs"
        path = _locate_proposal_file(row["item_id"], get_proposals_dir(root))
    if path is None:
        return "JSON missing"
    return f"[JSON](<{path.resolve()}>)"


def format_summary(store: RecommendationStore, run_id: str, *,
                   episode_base_dir: Optional[Path] = None, proposals_dir: Optional[Path] = None) -> str:
    recs = store.recommendations(run_id)
    if not recs:
        return f"Run `{run_id}`: no recommendations recorded."
    order = {"flag": 0, "approve": 1, "reject": 2}
    eps = sorted((r for r in recs if r["item_type"] == "episode"), key=lambda r: (order[r["verdict"]], int(r["label"][2:])))
    docs = sorted((r for r in recs if r["item_type"] == "doc"), key=lambda r: (order[r["verdict"]], int(r["label"][3:])))
    counts = {v: sum(1 for r in recs if r["verdict"] == v) for v in VERDICTS}
    pending = sum(1 for r in recs if r["status"] == "pending")
    out = [f"### Nightly review `{run_id}`",
           f"{len(eps)} EP, {len(docs)} DOC: {counts['approve']} approve, {counts['reject']} reject, {counts['flag']} flagged for you. "
           f"{pending} awaiting your confirmation; nothing has been changed yet."]
    if eps:
        out += ["", "**Episodes (EP)**", "", "| # | Statement | Reasoning | File |", "|---|---|---|---|"]
        for r in eps:
            link = _json_link(store, r, episode_base_dir=episode_base_dir, proposals_dir=proposals_dir)
            rebuilt = f" Rebuilt as `{r['rebuilt_as']}` for the next run." if r["rebuilt_as"] else ""
            out.append(f"| {r['label']} | {_cell(r['summary'])} | {_VERDICT_WORD[r['verdict']]} {_cell(r['reason'], 240)}{rebuilt} | {link} |")
    if docs:
        out += ["", "**Doc proposals (DOC)**", "", "| # | Target path | Rationale | File |", "|---|---|---|---|"]
        for r in docs:
            rebuild = f" Rebuild drafted as `{r['rebuild_proposal_id']}`." if r["rebuild_proposal_id"] else ""
            if r["rebuilt_as"]:
                rebuild += f" Rebuilt as `{r['rebuilt_as']}` for the next run."
            link = _json_link(store, r, episode_base_dir=episode_base_dir, proposals_dir=proposals_dir)
            out.append(f"| {r['label']} | `{r['summary']}` | {_VERDICT_WORD[r['verdict']]} {_cell(r['reason'], 240)}{rebuild} | {link} |")
    out += ["", f"Say **yes** to confirm (`confirm_review_recommendations(run_id=\"{run_id}\")`), or e.g. "
            "\"yes, but EP3 approve and skip DOC1\". Flagged items stay in the queue unless you give them a verdict. "
            "Confirming makes them live: approved docs are written to the wiki and approved episodes are promoted into memory."]
    return "\n".join(out)


# --- confirm ----------------------------------------------------------------------


def confirm(
    store: RecommendationStore,
    run_id: Optional[str] = None,
    overrides: Optional[dict[str, str]] = None,
    skip: Optional[list[str]] = None,
    *,
    reviewer: Optional[str] = None,
    review_db: Optional[Path] = None,
    proposals_dir: Optional[Path] = None,
    allow_chained_rejections: bool = False,
) -> dict[str, Any]:
    """Record the user's verdicts for a run: its recommendations, with overrides.

    `overrides` maps a label (EP3, DOC1) or item id to approve / reject;
    `skip` leaves those items in the queue. A flagged item without an
    override is left in the queue too.

    Before changing anything, refuses verdicts that would leave a chained
    rejection ("duplicate of EP21" with EP21 rejected too), unless
    `allow_chained_rejections` says the user accepts losing both.
    """
    from server.core.config import default_reviewer
    from server.proposals import get_proposal, review_proposal
    from server.review import actions
    from server.review.store import ReviewStore

    run_id = run_id or store.latest_unconfirmed_run()
    if run_id is None:
        raise ValueError("No recorded, unconfirmed review run.")
    run = store.run(run_id)
    if run is None:
        raise ValueError(f"Unknown run_id {run_id!r}.")
    if run["closed_at"]:
        raise ValueError(f"Run {run_id} was closed on {run['closed_at']}; it can't be confirmed.")
    reviewer = reviewer or default_reviewer()
    overrides = {k.strip().upper() if k.strip().upper().startswith(("EP", "DOC")) else k.strip(): v.strip().lower()
                 for k, v in (overrides or {}).items()}
    skip_keys = {s.strip().upper() if s.strip().upper().startswith(("EP", "DOC")) else s.strip() for s in (skip or [])}
    bad = [f"{k}: {v!r}" for k, v in overrides.items() if v not in ("approve", "reject")]
    if bad:
        raise ValueError("Overrides must be approve or reject: " + ", ".join(bad))

    if not allow_chained_rejections:
        final_view = _run_verdicts(store, run_id)
        for r in store.recommendations(run_id):
            if r["status"] != "pending":
                continue
            label, item_id = r["label"], r["item_id"]
            if label in skip_keys or item_id in skip_keys:
                final_view[label] = ("flag", r["reason"])
            else:
                final_view[label] = (overrides.get(label) or overrides.get(item_id) or r["verdict"], r["reason"])
        broken = broken_coverage(final_view, run_name=_run_name(run["started_at"]),
                                 other_runs=_other_run_verdicts(store, run_id))
        if broken:
            raise ValueError(
                "These verdicts would reject items whose content nothing keeps: "
                + " ".join(describe(label, refs) for label, refs in broken.items())
                + " Override one of each pair to approve, skip it, or confirm with "
                  "allow_chained_rejections if losing both is intended. Nothing was changed.")

    done: dict[str, list[str]] = {"approved": [], "rejected": [], "left_in_queue": [], "already_decided": [], "errors": []}
    # What this call approved, for go_live: a doc's id is its rebuild's when one was drafted.
    approved_items: list[dict[str, str]] = []
    with ReviewStore(review_db) as rs:
        for r in store.recommendations(run_id):
            label, item_id = r["label"], r["item_id"]
            if r["status"] != "pending":
                done["already_decided"].append(label)
                continue
            if label in skip_keys or item_id in skip_keys:
                store.decide(run_id, item_id, "skipped", None)
                done["left_in_queue"].append(label)
                continue
            final = overrides.get(label) or overrides.get(item_id) or (r["verdict"] if r["verdict"] != "flag" else None)
            if final is None:
                done["left_in_queue"].append(label)
                continue
            reason = f"Nightly review {run_id}, confirmed by {reviewer}: {r['reason']}"
            if final != r["verdict"]:
                reason = f"Nightly review {run_id}: {reviewer} changed {r['verdict']} to {final}. Recommendation was: {r['reason']}"
            try:
                if r["item_type"] == "episode":
                    fn = actions.approve_episode if final == "approve" else actions.reject_episode
                    fn(rs, item_id, reviewer=reviewer, reason=reason)
                else:
                    _confirm_doc(item_id, r["rebuild_proposal_id"], final, reviewer, reason, proposals_dir,
                                 get_proposal, review_proposal)
            except Exception as exc:  # one bad item must not sink the batch
                done["errors"].append(f"{label}: {exc}")
                continue
            store.decide(run_id, item_id, "confirmed" if final == r["verdict"] else "overridden", final)
            done["approved" if final == "approve" else "rejected"].append(label)
            if final == "approve":
                approved_items.append({"label": label, "item_type": r["item_type"],
                                       "item_id": (r["rebuild_proposal_id"] or item_id) if r["item_type"] == "doc" else item_id})

    if not any(r["status"] == "pending" and r["verdict"] != "flag" for r in store.recommendations(run_id)):
        store.mark_confirmed(run_id)
    return {"run_id": run_id, **done, "approved_items": approved_items}


def _confirm_doc(item_id, rebuild_id, final, reviewer, reason, proposals_dir, get_proposal, review_proposal) -> None:
    original = get_proposal(item_id, proposals_dir)
    if original is None:
        raise ValueError(f"proposal {item_id} not found")
    if original.provider != "wiki":
        raise ValueError("Provider proposals require manual digest-bound review.")
    if final == "approve" and rebuild_id:
        review_proposal(rebuild_id, "approved", reviewer=reviewer, notes=reason, proposals_dir=proposals_dir)
        if original.status == "pending_review":
            review_proposal(item_id, "rejected", reviewer=reviewer, notes=f"Rebuilt non-destructively as {rebuild_id}.",
                            proposals_dir=proposals_dir)
        return
    if original.status == "pending_review":
        review_proposal(item_id, "approved" if final == "approve" else "rejected", reviewer=reviewer, notes=reason,
                        proposals_dir=proposals_dir)
    if final == "reject" and rebuild_id:
        rebuilt = get_proposal(rebuild_id, proposals_dir)
        if rebuilt is not None and rebuilt.status == "pending_review":
            review_proposal(rebuild_id, "rejected", reviewer=reviewer, notes=reason, proposals_dir=proposals_dir)


# --- close ------------------------------------------------------------------------


def close_run(store: RecommendationStore, run_id: str, reason: Optional[str] = None) -> dict[str, Any]:
    """Close an unconfirmed run without recording any verdict.

    For a stale run whose items were decided some other way. Nothing in the
    review queue, memory or the wiki changes. The run stops showing as
    unconfirmed, and its still-pending items are released: any that are still
    queued are offered to the next run again.
    """
    run = store.run(run_id)
    if run is None:
        raise ValueError(f"Unknown run_id {run_id!r}.")
    if run["closed_at"]:
        raise ValueError(f"Run {run_id} is already closed.")
    if run["confirmed_at"]:
        raise ValueError(f"Run {run_id} is already confirmed.")
    reason = (reason or "").strip() or None
    released = store.mark_closed(run_id, reason)
    return {"run_id": run_id, "released": released, "reason": reason}


# --- go live ----------------------------------------------------------------------

PROMOTE_LOG_DIR = DEFAULT_JOURNAL_PATH.parent.parent / "review"


def go_live(
    confirmed: dict[str, Any],
    *,
    wiki_root: Optional[Path] = None,
    proposals_dir: Optional[Path] = None,
    journal_db: Optional[Path] = None,
    log_dir: Optional[Path] = None,
    spawn: Any = None,
) -> dict[str, Any]:
    """Make what `confirm` just approved live: apply the docs, start promoting the episodes.

    Docs are applied here (a file write and a wiki commit each). A doc the
    apply guards refuse is reported and stays approved for a manual look.
    Episodes go to a detached `server.review.cli promote` process, since each
    one takes 1-4 minutes on Spark: it promotes them one at a time, waits for
    the Spark slot before each, and outlives the chat that confirmed.
    """
    from server.proposals import apply_proposal, get_proposal

    out: dict[str, Any] = {"applied": [], "apply_errors": [], "promoting": [], "promote_log": None}
    for item in confirmed.get("approved_items", []):
        if item["item_type"] != "doc":
            continue
        try:
            proposal = get_proposal(item["item_id"], proposals_dir)
            if proposal is None:
                raise ValueError(f"proposal {item['item_id']} not found")
            if proposal.provider != "wiki":
                raise ValueError("Provider proposals are paused in automatic application.")
            apply_proposal(item["item_id"], expected_sha256=proposal.proposed_sha256, dry_run=False,
                           wiki_root=wiki_root, proposals_dir=proposals_dir)
            out["applied"].append(item["label"])
        except Exception as exc:  # one bad doc must not stop the rest
            out["apply_errors"].append(f"{item['label']}: {exc}")

    episodes = [i for i in confirmed.get("approved_items", []) if i["item_type"] == "episode"]
    if episodes:
        import subprocess
        import sys

        log_dir = Path(log_dir) if log_dir is not None else PROMOTE_LOG_DIR
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f"promote_{confirmed['run_id']}.log"
        cmd = [sys.executable, "-m", "server.review.cli"]
        if journal_db is not None:
            cmd += ["--db", str(journal_db)]
        cmd += ["promote", "--apply", "--spark-slot"]
        for i in episodes:
            cmd += ["--memory-id", i["item_id"]]
        with open(log_path, "a", encoding="utf-8") as log:
            (spawn or subprocess.Popen)(cmd, cwd=str(Path(__file__).resolve().parents[2]), stdout=log,
                                        stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
        out["promoting"] = [i["label"] for i in episodes]
        out["promote_log"] = str(log_path)
    return out
