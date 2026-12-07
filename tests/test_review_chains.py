"""Chained rejections in the nightly review (server.review.chains): an item rejected as a duplicate of,
or covered by, another item that is rejected too. Invented items only (fixtures from test_nightly_review)."""

import pytest

from server.review import recommendations as rec
from server.review.chains import broken_coverage, covered_by, unnamed_cover
from server.review.store import ReviewStore
from tests.test_nightly_review import _batch, env  # noqa: F401  (env is a fixture)


# --- the checker ------------------------------------------------------------------


def test_duplicate_of_a_rejected_item_is_broken():
    v = {"EP21": ("reject", "Reviewer agent's own approval; process narration."),
         "EP22": ("reject", "Duplicate of EP21; reviewer-agent process narration.")}
    assert broken_coverage(v) == {"EP22": ["EP21 (reject)"]}


@pytest.mark.parametrize("cover", [("approve", "decision"), ("flag", "which project?"),
                                   ("reject", "rebuild: keep the decision, drop the narration")])
def test_duplicate_of_a_kept_item_is_fine(cover):
    assert broken_coverage({"EP1": cover, "EP2": ("reject", "Duplicate of EP1.")}) == {}


def test_mutual_duplicates_are_both_broken_unless_a_third_item_covers_them():
    v = {"EP10": ("reject", "Duplicate of EP12."), "EP12": ("reject", "Duplicate of EP10.")}
    assert set(broken_coverage(v)) == {"EP10", "EP12"}
    v = {"EP10": ("reject", "Duplicate of EP12 and covered better by EP11."),
         "EP11": ("approve", "records the outcome"),
         "EP12": ("reject", "Duplicate of EP10; covered by EP11.")}
    assert broken_coverage(v) == {}


def test_same_reason_references_and_rebuild_reasons_are_not_coverage_claims():
    assert covered_by("DOC2", "Per-version snapshot page; point-in-time status, same as DOC1.") == []
    assert covered_by("EP4", "rebuild: drop the recipient decision (EP5 records the sent email)") == []
    assert covered_by("EP3", "Short-lived churn, settled within the hour by EP4 and EP5.") == []
    assert covered_by("EP14", "Duplicate of EP17 with misattributed approvals; EP17's rebuild keeps it.") == [(None, "EP17")]


def test_docs_and_unknown_labels():
    v = {"DOC1": ("reject", "point-in-time status"), "DOC2": ("reject", "Duplicates DOC1 and DOC9.")}
    assert broken_coverage(v) == {"DOC2": ["DOC1 (reject)"]}  # DOC9 isn't in the run: ignored
    assert broken_coverage({"EP2": ("reject", "Duplicate of EP9.")}) == {}


def test_cross_run_references_resolve_against_that_run():
    v = {"EP3": ("reject", "Cross-run duplicate of Nov 29 EP5.")}
    assert broken_coverage(v, run_name="Dec 1", other_runs={"Nov 29": {"EP5": ("reject", "narration")}}) \
        == {"EP3": ["Nov 29 EP5 (reject)"]}
    assert broken_coverage(v, run_name="Dec 1", other_runs={"Nov 29": {"EP5": ("approve", "decision")}}) == {}
    # The same name as this run means this run.
    assert broken_coverage({"EP3": ("reject", "Duplicate of Dec 1 EP1."), "EP1": ("reject", "narration")},
                           run_name="Dec 1") == {"EP3": ["EP1 (reject)"]}


# --- record and confirm ---------------------------------------------------------------


def _recs(**overrides):
    base = {"EP1": ("approve", "decision"), "EP2": ("approve", "plan"), "EP3": ("approve", "decision"),
            "DOC1": ("reject", "already covered by the live page"), "DOC2": ("approve", "new topic")}
    base.update(overrides)
    return [{"label": k, "verdict": v, "reason": r} for k, (v, r) in base.items()]


def test_record_refuses_a_chained_rejection(env):
    batch = _batch(env)
    out = rec.record(env["store"], batch["run_id"],
                     _recs(EP1=("reject", "process narration"), EP2=("reject", "Duplicate of EP1.")),
                     proposals_dir=env["docs"])
    assert out["recorded"] == 4
    assert "EP2" in out["not_recommended"]
    assert any(e.startswith("EP2: rejected as covered by EP1 (reject)") for e in out["errors"])
    # Re-recording EP2 on its own merits fixes it.
    again = rec.record(env["store"], batch["run_id"], [{"label": "EP2", "verdict": "reject", "reason": "process narration"}],
                       proposals_dir=env["docs"])
    assert again["errors"] == []
    assert {r["label"] for r in env["store"].recommendations(batch["run_id"])} == {"EP1", "EP2", "EP3", "DOC1", "DOC2"}


def test_record_reports_an_earlier_item_a_new_verdict_breaks(env):
    batch = _batch(env)
    rec.record(env["store"], batch["run_id"], _recs(EP2=("reject", "Duplicate of EP1.")), proposals_dir=env["docs"])
    out = rec.record(env["store"], batch["run_id"], [{"label": "EP1", "verdict": "reject", "reason": "narration"}],
                     proposals_dir=env["docs"])
    assert any("EP2: rejected as covered by EP1" in e and "recorded earlier" in e for e in out["errors"])


def test_confirm_refuses_an_override_that_creates_a_chain(env):
    batch = _batch(env)
    rec.record(env["store"], batch["run_id"], _recs(EP2=("reject", "Duplicate of EP1.")), proposals_dir=env["docs"])
    kw = dict(reviewer="tester", review_db=env["db"], proposals_dir=env["docs"])
    with pytest.raises(ValueError, match="EP2: rejected as covered by EP1"):
        rec.confirm(env["store"], batch["run_id"], overrides={"EP1": "reject"}, **kw)
    with ReviewStore(env["db"]) as rs:  # nothing was changed
        assert rs._conn.execute("SELECT COUNT(*) FROM reviews").fetchone()[0] == 0
    assert all(r["status"] == "pending" for r in env["store"].recommendations(batch["run_id"]))
    # Skipping the cover keeps it in the queue, so that is fine; so is an explicit allow.
    out = rec.confirm(env["store"], batch["run_id"], overrides={"EP1": "reject"},
                      allow_chained_rejections=True, **kw)
    assert sorted(out["rejected"]) == ["DOC1", "EP1", "EP2"]


def test_confirm_allows_a_chain_when_the_cover_is_skipped(env):
    batch = _batch(env)
    rec.record(env["store"], batch["run_id"], _recs(EP2=("reject", "Duplicate of EP1.")), proposals_dir=env["docs"])
    out = rec.confirm(env["store"], batch["run_id"], overrides={"EP1": "reject"}, skip=["EP1"], reviewer="tester",
                      review_db=env["db"], proposals_dir=env["docs"])
    assert "EP1" in out["left_in_queue"] and "EP2" in out["rejected"]


# --- unnamed covers and snapshot series ------------------------------------------------


@pytest.mark.parametrize("reason", [
    "Snapshot superseded by v7 to v9.",
    "Duplicate.",
    "Superseded by the later version pages.",
])
def test_a_cover_claim_must_say_what_covers_it(reason):
    assert unnamed_cover("DOC3", reason)


@pytest.mark.parametrize("reason", [
    "Superseded by DOC6.",
    "Cross-run duplicate of Nov 29 EP5.",
    "Snapshot superseded by v7 to v9; the v006 README already records it.",
    "Already covered by the live page.",
    "Point-in-time status.",                               # no cover claimed
    "rebuild: consolidate v5 to v9 into one timeline page",  # a rebuild keeps it
])
def test_named_or_outside_covers_and_plain_reasons_pass(reason):
    assert not unnamed_cover("DOC3", reason)


def test_a_snapshot_series_rejected_one_by_one_is_refused_and_a_consolidating_rebuild_passes():
    one_by_one = {f"DOC{n}": ("reject", f"Snapshot superseded by DOC{n + 1}.") for n in range(2, 6)}
    one_by_one["DOC6"] = ("reject", "Point-in-time test results.")
    assert set(broken_coverage(one_by_one)) == {"DOC2", "DOC3", "DOC4", "DOC5"}
    consolidated = {f"DOC{n}": ("reject", "Snapshot covered by DOC6's rebuild.") for n in range(2, 6)}
    consolidated["DOC6"] = ("reject", "rebuild: compile v5 to v9's key points and a dated timeline of changes")
    assert broken_coverage(consolidated) == {}


def test_record_refuses_an_unnamed_cover(env):
    batch = _batch(env)
    out = rec.record(env["store"], batch["run_id"], _recs(EP3=("reject", "Superseded by the later plan.")),
                     proposals_dir=env["docs"])
    assert "EP3" in out["not_recommended"]
    assert any(e.startswith("EP3: the reason says something else covers") for e in out["errors"])
