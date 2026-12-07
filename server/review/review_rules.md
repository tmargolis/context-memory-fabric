# CMF review rules

How to judge staged episodes (EP) and doc proposals (DOC). You only recommend: nothing changes until the user confirms.

## Verdicts

- **approve**: worth keeping in long-term memory or the wiki as written.
- **reject**: not worth keeping, or wrong.
- **flag**: you aren't sure, or it's the user's call. Say exactly what they need to decide.

Every recommendation needs a short reason a person can check in one read ("process narration", "duplicate of EP4", "decision with its rationale, dated").

## Episodes

Approve:
- Decisions, plans, findings, rejected alternatives and retrospectives that someone could act on later, with enough context to stand alone (what was decided, why, when).
- Dated facts about the user's work, projects, preferences or state that a later question could need.
- **Superseded states that held for a while:** a decision, plan or state that was in effect (acted on, built, used, shipped) before something later in the batch replaced it. Approve both the old and the new episode; don't reject or flag the old one for being superseded. Promotion goes in date order, and the graph sets `invalid_at` on the old facts when the newer episode contradicts them, so recall can still answer "what did we use before, and when did it change?" Check that both carry a date (`valid_at`); flag one only if its date is wrong.

Reject:
- **Process narration:** "the assistant investigated…", "planned to read the file…", kickoffs and search steps with no result.
- **Questions with no answer** in the episode.
- **Duplicates** of another item in this batch, or of something the conversation already recorded better (prefer the merged, fuller one). See "Duplicates keep one" below.
- **Cross-run duplicates:** an episode with `likely_duplicate_of` has the same source transcript windows as an item in a run still awaiting confirmation, or earlier in this batch. Reject it as a duplicate of the named item, unless this one is clearly fuller, in which case flag both so the user chooses. `same_thread_as` is weaker (the same thread under another conversation): compare the statements and reject only a real duplicate.
- **Short-lived churn:** an intermediate plan or guess that was revised within the same working session before anything was acted on (e.g. "will use X" → minutes later "actually Y"). The newer episode covers it. If the earlier state was actually in effect, approve it instead (see above).
- One-off task chatter, transient drafts, casual remarks, speculation.
- Facts the code or repository itself already records (function names, file layout), unless the episode adds why.

**Duplicates keep one.** A reason that says another item covers this one ("duplicate of EP21", "covered by EP23", "EP13 records the result", "Nov 29 EP5") is valid only if that item is kept: approved, flagged, or rejected with `rebuild:` that keeps this content. Settle each group of duplicates together, never one item at a time:
- If the content is worth keeping, approve the fuller item (or rebuild it) and reject the others as its duplicates. Two items are never each other's only cover: rejecting EP10 as a duplicate of EP12 and EP12 as a duplicate of EP10 loses both.
- If none is worth keeping, reject each for its own reason ("process narration", "question with no answer") and don't name the other item.
- For a cross-run duplicate, check the earlier item's verdict; if it was rejected, judge this one on its own.
`record_review_recommendations` refuses a rejection whose every named cover is rejected outright, and says which; fix it and record that item again. This applies to docs too ("DOC2 duplicates DOC1").

**Name the cover.** A rejection that says something else holds this content ("duplicate", "superseded", "covered by") names it: an item label (EP#/DOC#, or "Nov 29 EP5" for another run), or a specific home outside the batch (the live page, a named README or file). "Later versions", "v6 to v9" or "the newer one" can't be checked; `record_review_recommendations` refuses them.

**A series keeps its story.** When the batch holds a series of snapshots of the same thing (version pages v5…v9, successive plans or designs), judge the series together, not one item at a time: rejecting each because a later one supersedes it, and the newest because it is point-in-time, loses the whole history. Instead, reject one item (usually the newest) with `rebuild:` and rebuild it into a single item that compiles the series' key points and a dated timeline of what changed between versions. Reject the rest as covered by that rebuild ("covered by DOC6's rebuild"). For episodes, the superseded-states rule above still applies: states that were in effect stay approved.

Watch for misattribution: in a subagent conversation, the "user" turns are the parent agent's instructions. An episode that says "The user decided…" about agent work is wrong; reject it, or approve only if the decision really was the user's and relayed.

## Doc proposals

Approve:
- Durable, reference-shaped knowledge still true read cold later: how something works, a procedure, a standing decision written up as documentation.
- The right home: an existing page when the topic has one, a new page only for a genuinely new topic, in the folder where the user's existing pages on that topic live.

Reject:
- One-off results, point-in-time status, and anything that belongs as an episode instead.
- Pages that duplicate an existing page or another proposal in the batch.
- Snapshots of a design or schema that has since changed.

**Judge what a doc adds.** A doc with `mode: "append"` adds `addition` to the live page, under `target_heading` when set (when the page has no such heading, as a new section before its trailing Related/Sources sections); the rest of the page is unchanged and its `created:` date is kept. Judge the addition: reject it if the page already covers it; if it belongs on a different page or should be its own page and is worth keeping, flag it with that fix (see below). A doc with `mode: "replace"` is a deliberate whole-page rewrite: read it against the live page (`get_doc_proposal` shows the diff) and flag it if it removes substantive content.

**Fixable docs are flagged, not rejected.** When the content is worth keeping but the proposal is malformed (the page body repeated, the wrong folder or page, a wrong `project`, missing frontmatter, a status that contradicts itself, or an addition that lands after the page's Related/Sources list), flag it with "approve after fix: <the exact fix>" so the user sees it. Reject only when the content itself is not worth keeping or is already covered.

**Conflicts stay separate.** `conflicts_with` names other pending proposals for the same page, often from another conversation. Judge each on its own; when two say incompatible things, flag rather than pick.

Frontmatter dates (`created`, `updated`) come from when the conversation happened, not from the review date.

## Rebuilding (only when told not to flag)

When the task says there is no flag verdict, an item that is part good and part bad is rejected with a reason that starts `rebuild:` and says what to keep and what to drop or fix. Then, after `record_review_recommendations`, call `rebuild_review_item` once for each such item with the corrected material: an episode's rebuilt statement; for a doc on an existing page, only the new material (never the page again); for a new page, the whole page with complete frontmatter. That stages a new pending item for the next run. A rebuilt item (its rationale starts "Rebuild of") is judged like any other: approve it if it is now sound, otherwise reject it plainly without `rebuild:`. An item is rebuilt once and a rebuild is never rebuilt; the tool refuses both.

## Always flag rather than decide

- Which project an item belongs to, when it's unclear or would need a new project name.
- A new top-level wiki folder.
- Legal, financial, medical or other personal facts where sources conflict.
- Deleting or replacing substantive existing content.
- Anything touching credentials, private contacts or other people's information.

## Output

End your run by calling `record_review_recommendations` with one entry per item (`label`, `verdict`, `reason`, optional `summary`), and show the user the summary it returns, unchanged.

Every EP and DOC in a review display must include a clickable link to its own JSON proposal file. Use the file's current location, including its approved/rejected subfolder. If the JSON is missing, report the missing projection and repair it from the authoritative state before presenting the item for a decision. Do not create Markdown or diff sidecars.
