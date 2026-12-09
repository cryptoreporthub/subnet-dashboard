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

An exit 124 from the hydration step counts as a pass only when the output has a `[0-9]+ passed` line and none of `[0-9]+ failed`, `[0-9]+ error`, `[0-9]+ errors`, `ERROR collecting`, or a `FAILED ` line. A timeout after a failed test stays a failure.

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

The parser reads one internal result, `PASS`, `PASS-WITH-NITS`, or `BLOCK`. `PASS-WITH-NITS` counts as a pass, and the nit is named in the summary. For an owner line, a strict pass is that word bound to the head with no trailing prose, and any other in-scope verdict line counts as `BLOCK`. A `BLOCK` word in the verdict position stays sticky. For Cursor, a SHA-bound structured line is authoritative and leftover `PASS` prose is neutral, as below.

Owner lines (`REPLIT` or `GEMINI`) are read on every line. Markdown that is stripped first: bold (`**` or `__`), a leading `#`, and backticks. Accepted words are `PASS`, `PASS-WITH-NITS`, and `BLOCK`. A `PASS` or `PASS-WITH-NITS` binds on the full 40-hex head SHA after `@`. A trailing period counts. Backticks around the SHA count. A `BLOCK` binds on a 7 to 40 hex prefix of the head after `@`, including when the line has trailing prose. An owner line with no SHA counts only when its comment is newer than the head commit, or when that commit time is missing. An edited comment whose current text is `BLOCK` is dated by the later of `updated_at` and `created_at`. A comment whose current text is `PASS` keeps `created_at`. A line that names some other SHA is not a verdict at this head. One leading list marker (`-`, `*`, `+`, or a number followed by `.` or `)`) is stripped before the line is read.

Cursor (`cursor[bot]`) lines start with `VERDICT:` after the same bold and backtick stripping, plus a leading list marker and an optional `Verdict evidence line:` prefix. Accepted words are `PASS`, `PASS-WITH-NITS`, `PASS WITH NITS`, `BLOCK`, `FAIL`, `CHANGES REQUESTED`, and `ISSUES FOUND`. A SHA on the line is a 7 to 40 hex prefix of the head. Backticks and bold count. One trailing period after the word or the SHA still counts. `at head <sha>` counts the same way as `@ <sha>` on a Cursor line, including that one trailing period. A SHA-bound line in that form is authoritative for the review at that head. Other prose verdict lines in the same review are ignored, except a line whose word right after `Verdict:` is `BLOCK`, `FAIL`, `CHANGES REQUESTED`, or `ISSUES FOUND`, which still blocks. Words later in the sentence are not read. A `PASS` or `PASS-WITH-NITS` line with anything beyond that tail is neutral: not a pass and not a block. A review of only neutral lines leaves Cursor pending, and so does a newer neutral-only review at the same head. Post a structured line to clear it.

Ditto (`ditto-code[bot]`) markers are `<!-- ditto-review-verdict:v1:APPROVE:<SHA> -->` (pass) and `<!-- ditto-review-verdict:v1:REQUEST_CHANGES:<SHA> -->` (block). Any other action blocks. The SHA is a 7 to 40 hex prefix of the head.

A `PASS` or `PASS-WITH-NITS` inside a fence, on an indented code line (four spaces or a tab), or on the lazy continuation of a blockquote does not count. A fence opener or closer needs 0 to 3 leading spaces, so a four-space `` ``` `` does not close a fence. A non-PASS verdict line inside an unclosed fence, or on an indented code line, still blocks. A line that itself starts with `>` is skipped.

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
- **Verdict:** `PASS` at head `<head>` but see P1 => pending
- GEMINI: BLOCK @ <head> => BLOCK
1. REPLIT: PASS @ <head> => PASS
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

## If you rename the required job

GitHub, Settings, Branches, `main`, Require status checks. Set **`smoke`** (the job name, not the workflow file name). Pin that required check's source to GitHub Actions rather than any source.
