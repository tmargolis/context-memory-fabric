"""Chained rejections in the nightly review: "duplicate of EP21" when EP21 is rejected too.

A rejection that says another item covers this one is only safe when that other item
survives: approved, flagged (it stays in the queue), or rejected with a `rebuild:` reason
(a corrected copy is staged). When every item it points to is rejected outright, nothing
keeps the content. record() refuses such a recommendation and confirm() refuses verdicts
that would produce one.

References are labels in the reason ("EP21", "DOC3"). A label prefixed with a run name
("Nov 29 EP5", the form cross-run duplicate hints use) points into that run; "tonight EP3"
and bare labels point into the same run. Only rejections worded as coverage count, so a
reason like "point-in-time status, same as DOC1" (same reason, not same content) passes.
"""

from __future__ import annotations

import re
from typing import Mapping, Optional

_MONTHS = "Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec"
_REF = re.compile(rf"\b(?:(?P<run>(?:{_MONTHS}) \d{{1,2}}) )?(?P<label>(?:EP|DOC)\d+)\b")
_COVERAGE = re.compile(
    r"\b(duplicate[sd]?|dup|covered|covers|records|recorded (?:by|in)|supersed\w*|fuller|folded into|"
    r"in favou?r of|repeat(?:s|ed)?|same (?:decision|fact|item|episode|content|kickoff|plan) as)\b",
    re.I,
)

Verdicts = Mapping[str, tuple[str, str]]  # label -> (verdict, reason)


def is_rebuild(reason: Optional[str]) -> bool:
    return (reason or "").lstrip().lower().startswith("rebuild:")


def kept(verdict: Optional[str], reason: Optional[str]) -> bool:
    """Whether an item's content survives this verdict."""
    return verdict != "reject" or is_rebuild(reason)


def covered_by(label: str, reason: Optional[str]) -> list[tuple[Optional[str], str]]:
    """(run name or None, label) an outright rejection says covers it; [] if it claims no coverage."""
    if not reason or is_rebuild(reason) or not _COVERAGE.search(reason):
        return []
    refs: list[tuple[Optional[str], str]] = []
    for m in _REF.finditer(reason):
        ref = (m.group("run"), m.group("label").upper())
        if ref[1] != label or ref[0]:
            refs.append(ref)
    return list(dict.fromkeys(refs))


def broken_coverage(
    verdicts: Verdicts,
    *,
    run_name: Optional[str] = None,
    other_runs: Optional[Mapping[str, Verdicts]] = None,
) -> dict[str, list[str]]:
    """Map label -> the rejected items it points to, for each rejection whose every
    resolvable reference is rejected outright. References to unknown items are ignored."""
    other_runs = other_runs or {}
    out: dict[str, list[str]] = {}
    for label, (verdict, reason) in verdicts.items():
        if verdict != "reject":
            continue
        resolved: list[tuple[str, bool]] = []
        for run, ref in covered_by(label, reason):
            pool = verdicts if run is None or run == run_name else other_runs.get(run)
            if pool is None or ref not in pool or (pool is verdicts and ref == label):
                continue
            v, r = pool[ref]
            name = ref if pool is verdicts else f"{run} {ref}"
            resolved.append((f"{name} ({'rebuild' if is_rebuild(r) else v})", kept(v, r)))
        if resolved and not any(ok for _, ok in resolved):
            out[label] = [name for name, _ in resolved]
    return out


# A claim that something else holds this content: it must say what.
_COVER_CLAIM = re.compile(
    r"\b(duplicate[sd]?|dup|supersed\w*|covered by|replaced by|in favou?r of)\b", re.I)
# Homes outside the batch a reviewer may name instead of a label.
_OUTSIDE_HOME = re.compile(
    r"\b(live page|existing page|the page|wiki page|readme|repo(?:sitory)?|code|commit|claude\.md|"
    r"memory|graph|earlier run|already (?:on|in|recorded|approved|promoted))\b|\w\.md\b", re.I)


def unnamed_cover(label: str, reason: Optional[str]) -> bool:
    """An outright rejection that claims coverage ("superseded by v6 to v9", "duplicate") but
    names neither an item label nor a home outside the batch, so nothing can check it."""
    if not reason or is_rebuild(reason) or not _COVER_CLAIM.search(reason):
        return False
    if any(m.group("label").upper() != label or m.group("run") for m in _REF.finditer(reason)):
        return False
    return not _OUTSIDE_HOME.search(reason)


def describe_unnamed(label: str) -> str:
    return (f"{label}: the reason says something else covers or supersedes this item but doesn't say what. "
            "Name the covering item by its label (EP#/DOC#, or 'Nov 29 EP5' for another run) or the home "
            "outside the batch (the live page, a named README); 'later versions' or 'v6' can't be checked. "
            "If a series of snapshots supersede one another, rebuild one into a consolidated item and "
            "reject the rest as covered by it.")


def describe(label: str, refs: list[str]) -> str:
    those = "it is" if len(refs) == 1 else "they are"
    return (f"{label}: rejected as covered by {', '.join(refs)}, but {those} rejected too, so nothing keeps "
            "this content. Approve the fuller one (or rebuild it) and reject the other as its duplicate, "
            "or, if neither is worth keeping, give a reason that stands on its own (e.g. 'process narration') "
            "without pointing to a rejected item.")
