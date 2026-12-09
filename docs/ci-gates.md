# CI gates (consolidated)

## Required check on `main`

Branch protection requires **`smoke`** from [`.github/workflows/ci-smoke.yml`](../.github/workflows/ci-smoke.yml).

That job runs:

1. Static foundation guards (FastAPI/uvicorn, Procfile, no second server)
2. `py_compile server.py`
3. OpenAPI spec sync
4. A hand-listed `pytest` file list (contract, server, learning loop, cockpit, and the other files named in the workflow step), with `DISABLE_BACKGROUND_SCANS=1`
5. Homepage hydration smoke (`tests/test_homepage_hydration_smoke.py`)
6. `bandit` (high severity)
7. Lint report (black/flake8, **non-blocking**)
8. Live `GET /health` and `GET /api/subnets`

The runtime step does not call `GET /version`. The app still serves `/version`.

An exit 124 from the hydration step counts as a pass only when the output has a `[1-9][0-9]* passed` line and none of `[0-9]+ failed`, `[0-9]+ error`, `[0-9]+ errors`, `ERROR collecting`, or a `FAILED ` line. A timeout after a failed test stays a failure.

## Removed (2026-07-24)

| Old workflow | Why removed |
|--------------|-------------|
| `ci-check.yml` | Duplicated contract tests under a second workflow name |
| `phase-k.yml` | Eight gates with overlap (duplicate health/subnets), non-blocking lint theater, GATE 7/8 no-ops |

## `main` deploy path

[`.github/workflows/fly.yml`](../.github/workflows/fly.yml) runs only on `workflow_dispatch`. Push-to-main deploy was disabled after the 2026-08-19 incident. Deploy Guard (static checks plus the endpoint contract) still runs inside that dispatch, before `flyctl deploy`.

## Review-complete check (shadow)

`.github/scripts/review_complete.py` is the read-only evaluator. `evaluate(items, head_sha, head_committed_at=None)` decides one result for the current head. The CLI (`--dry-run --pr`, `--all-open`, `--merged-since`) only reads GitHub and prints a table. It does not write check-runs.

The workflow that posts the `review-complete` check is a later change. When it ships, the check is a **non-required shadow** check. It stays off the required list until at least two weeks and at least ten real pull requests in shadow show zero false wedges.

### Verdict formats

The parser reads one internal result, `PASS`, `PASS-WITH-NITS`, or `BLOCK`. `PASS-WITH-NITS` counts as a pass, and the nit is named in the summary. Bodies are read with the CommonMark parser (`markdown-it-py`, `commonmark` preset), not a line scanner. A `PASS` or `PASS-WITH-NITS` (Cursor or owner) counts only from Markdown outside any HTML: a top-level paragraph, heading, or top-level list item that has no html_inline token and is not inside an open HTML span. An html_block or html_inline that opens a tag, or a comment, starts a hidden span, and only the matching close ends it, at any distance or nesting (`<details>`, `<div>`, `<!-- ... -->`, and so on). A span left open hides the rest of the body. A `PASS` inside a hidden span is unparseable-block for that role. It also does not count inside a fence, an indented code block, or a blockquote. A `BLOCK` and every other non-PASS verdict word count from anywhere visible or wrapped: html_block content with the tags stripped, `<details>`, lists at any depth, blockquotes, an HTML comment, and the info string and content of a fence that never closes. A `BLOCK` inside a closed fence is not a verdict. A Ditto marker still counts only as a standalone comment in a top-level html_block. An indented `BLOCK` still blocks. A `BLOCK` at a head stays until a newer head: a later `PASS` line in the same review does not clear it, and it does not apply after the head moves. The newest review at the same head is the one that counts.

Owner lines (`REPLIT` or `GEMINI`) are read on every visible line. Bold, a leading `#`, backticks, and one list marker (`-`, `*`, `+`, or a number followed by `.` or `)`) are structure, not part of the line. Accepted words are `PASS`, `PASS-WITH-NITS`, and `BLOCK`. `APPROVED`, `ACCEPT`, and `REVISE` are not verdict words; an owner line that uses one is unparseable. A `PASS` or `PASS-WITH-NITS` binds on the full 40-hex head SHA after `@`. A trailing period counts. Backticks around the SHA count. The SHA is only the `@` in the slot right after the verdict word (optional parenthetical, then `@ <sha>`). An `@` inside that parenthetical, or later in the prose, is not the slot, so `REPLIT: PASS (see @alice)` is unparseable. A `PASS` with no SHA, when the comment is newer than the head or the head time is missing, is unparseable. So is a `PASS` whose SHA is a 7 to 39 hex prefix of the head. A short SHA that is not a prefix of the head is ignored, and pre-head no-SHA chatter is ignored. A `BLOCK` with no slot SHA still blocks at the head, including `BLOCK, regression from @<other>` and `BLOCK: regression from @<other>`. A `BLOCK` binds on a 7 to 40 hex prefix of the head in that slot, including when the line has trailing prose. An owner line with no SHA counts only when its comment is newer than the head commit, or when that commit time is missing. An edited `BLOCK` or unparseable line is dated by the later of `updated_at` and `created_at`. A `PASS` keeps `created_at`. Those stamps are per role, so a `PASS` in an edited comment does not move to the edit time. A line that names some other SHA is not a verdict at this head. One comment can carry both roles; each role keeps its own verdict.

Cursor (`cursor[bot]`) lines start with `VERDICT:` from that same visible text, plus an optional `Verdict evidence line:` prefix. Accepted words are `PASS`, `PASS-WITH-NITS`, `PASS WITH NITS`, `BLOCK`, `FAIL`, `CHANGES REQUESTED`, `ISSUES FOUND`, `REJECT`, and `DO NOT MERGE`. A SHA is a 7 to 40 hex prefix of the head, read only from the slot right after the word (`@ <sha>` or `at head <sha>`, optional parenthetical before it). One trailing period still counts. On a SHA-bound `PASS` or `PASS-WITH-NITS` line, the only parenthetical that counts is `(non-blocking)` (any case, optional surrounding spaces). Any other parenthetical makes that line unparseable-block. A `BLOCK` line keeps any parenthetical. Any visible paragraph or list item in the review that contains `do not merge`, `don't merge`, `not ready to merge`, or `not ready for merge` blocks, not only the paragraph that holds the verdict line. Other prose is not scanned for `BLOCK`, `FAIL`, or `REJECT`. Prose after the verdict word is otherwise ignored. A review whose only verdict lines are prose stays pending until a structured `VERDICT` line is posted. A SHA-bound structured line is authoritative for that review at that head. A SHA-bound `PASS` or `PASS-WITH-NITS` with any text beyond that period or parenthetical blocks (`at head <sha> but see P1`). A non-PASS word in the verdict position blocks. A review of only neutral lines leaves Cursor pending, and so does a newer neutral-only review at the same head.

Ditto (`ditto-code[bot]`) markers are `<!-- ditto-review-verdict:v1:APPROVE:<SHA> -->` (pass) and `<!-- ditto-review-verdict:v1:REQUEST_CHANGES:<SHA> -->` (block). Any other action blocks. The SHA is a 7 to 40 hex prefix of the head. A marker counts only as a standalone HTML comment in a top-level HTML block, not mid-line and not nested inside another comment.

Cursor and Ditto verdicts come only from pull request reviews whose `review.commit_id` equals the head. A marker for an older SHA is not a verdict at the head. The newest head-bound review wins. A newer head review from Cursor or Ditto with no parseable verdict leaves that role pending. An older SHA cannot mask one at the head. A review whose body starts with `<details>` then `<summary>Stale comment</summary>` (a newline between the tags is fine) is skipped. An empty `APPROVED` or `COMMENTED` review is skipped. `state == CHANGES_REQUESTED` blocks, including when the marker says `APPROVE`. A non-dismissed, non-stale `CHANGES_REQUESTED` review from either bot at the head with no parseable marker blocks.

```verdict-examples
REPLIT: PASS @ <head> => PASS
GEMINI: PASS-WITH-NITS @ <head> => PASS-WITH-NITS
GEMINI: BLOCK @ <head> => BLOCK
GEMINI: BLOCK @ <prefix> => BLOCK
`REPLIT: PASS @ <head>` => PASS
**GEMINI: BLOCK @ <head>** => BLOCK
VERDICT: PASS @ <head> => PASS
VERDICT: PASS-WITH-NITS @ <head> => PASS-WITH-NITS
VERDICT: PASS WITH NITS @ <head> => PASS-WITH-NITS
VERDICT: BLOCK @ <head> => BLOCK
VERDICT: FAIL @ <head> => BLOCK
VERDICT: CHANGES REQUESTED @ <head> => BLOCK
VERDICT: ISSUES FOUND @ <head> => BLOCK
**Verdict evidence line:** `VERDICT: PASS @ <head>` => PASS
<!-- ditto-review-verdict:v1:APPROVE:<head> --> => PASS
<!-- ditto-review-verdict:v1:REQUEST_CHANGES:<head> --> => BLOCK
<!-- ditto-review-verdict:v1:COMMENT:<head> --> => BLOCK
VERDICT: PASS. => PASS
VERDICT: PASS @ <head>. => PASS
VERDICT: PASS. looks good => pending
- **Verdict:** `PASS` at head `<head>`. => PASS
- **Verdict:** `BLOCK` at head `<head>`. => BLOCK
- **Verdict:** `PASS` at head `<head>` but see P1 => BLOCK
- GEMINI: BLOCK @ <head> => BLOCK
1. REPLIT: PASS @ <head> => PASS
VERDICT: PASS @ <head> (BLOCK) => BLOCK
VERDICT: PASS (DO NOT MERGE) @ <head> => BLOCK
VERDICT: PASS (non-blocking) @ <head> => PASS
VERDICT: PASS (needs changes) @ <head> => BLOCK
VERDICT: PASS (not ready for merge) @ <head> => BLOCK
VERDICT: PASS. DO NOT MERGE => BLOCK
REPLIT: BLOCK: regression => BLOCK
```

### Owner app allowlist

A `cryptoreporthub` comment counts only when `performed_via_github_app` is null or its slug is `antigravity-for-github`. Comments posted through the `claude` app are never verdicts.

### Schedule auto-disable

GitHub turns off scheduled workflows on a public repository after 60 days without repository activity (no commits, issues, pull requests, or comments). A shadow check that depends on `schedule` stops updating until someone pushes or re-enables the workflow. The reconciliation lag is otherwise up to 30 minutes when a `check_run` event is missed.

### Break-glass

Branch protection has `enforce_admins` on, so an admin merge of a red `review-complete` check uses this path. Do it only for a hotfix.

1. The branch is up to date with `main`.
2. `smoke` is green.
3. No auto-merge is queued.
4. Settings, Branches, `main`. Untick `review-complete`.
5. Merge.
6. Post a pull request comment whose first line is `GATE-OVERRIDE: <reason>`.
7. Re-tick `review-complete` immediately.

Before the check is required, a ruleset with an admin bypass can replace the untick step so one merge does not clear the check for every other pull request.

### Accepted risks while the check is shadow

A workflow on the pull request can post a check of the same name with `GITHUB_TOKEN`. `ci-smoke.yml` already patches check-runs. Pinning the check to a GitHub App later removes that. Until the check is required, a forged result does not block merge.

Any script or workflow holding an owner personal token can post a `REPLIT` or `GEMINI` line as `cryptoreporthub` (`performed_via_github_app` is null). App attestation or separate bot identities are required before review-complete becomes a required check.

## If you rename the required job

GitHub, Settings, Branches, `main`, Require status checks. Set **`smoke`** (the job name, not the workflow file name). Pin that required check's source to GitHub Actions rather than any source.
