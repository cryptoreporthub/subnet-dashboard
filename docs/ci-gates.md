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

`.github/scripts/review_complete.py` is the read-only evaluator. `evaluate(items, head_sha)` decides one result for the current head. The CLI (`--dry-run --pr`, `--all-open`, `--merged-since`) only reads GitHub and prints a table. It does not write check-runs.

The workflow that posts the `review-complete` check is a later change. When it ships, the check is a **non-required shadow** check. It stays off the required list until at least two weeks and at least ten real pull requests in shadow show zero false wedges.

### Verdict formats

Line 1 of a Replit or Gemini review comment, with no bold, no backticks, and no prefix text, then a blank line:

```text
REPLIT: PASS|PASS-WITH-NITS|BLOCK @ <40-hex head sha>
GEMINI: PASS|PASS-WITH-NITS|BLOCK @ <40-hex head sha>
```

Use the full head SHA that was reviewed. A `REPLIT:` or `GEMINI:` line anywhere but line 1 fails the check. Do not start a non-verdict comment with either prefix.

The evaluator maps one internal result, `PASS`, `PASS-WITH-NITS`, or `BLOCK`. `PASS-WITH-NITS` counts as a pass, and the nit is named in the summary. Owner comments also accept the words already used on this repo, so an old line does not fall open to an older pass:

| Words | Result |
|---|---|
| `PASS`, `APPROVED`, `ACCEPT`, `PASS / ACCEPT` | pass |
| `PASS-WITH-NITS`, `PASS WITH NIT`, `PASS WITH NITS`, `APPROVED WITH NITS` | pass with nits |
| `BLOCK`, `CHANGES REQUESTED`, `ISSUES FOUND`, `REVISE`, `MODIFY`, `FAIL` | block |

Replit and Gemini bind on the full 40-hex head SHA after `@`. `at` does not count, and a 7-character prefix does not count. Backticks around the SHA count. A trailing period counts.

Cursor (`cursor[bot]`) and Ditto (`ditto-code[bot]`) bind on `review.commit_id` equal to the head. When the Cursor `VERDICT:` line or the Ditto `ditto-review-verdict:v1:<ACTION>:<SHA>` marker also carries a SHA, that SHA must be a 7 to 40 hex prefix of the head. A marker for an older SHA is not a verdict at the head. The newest head-bound verdict wins. An older SHA cannot mask one at the head.

Cursor whole-line words are `PASS`, `PASS-WITH-NITS`, `PASS WITH NITS`, `CHANGES REQUESTED`, `ISSUES FOUND`, `FAIL`, and `BLOCK`. Bold, backticks, and a `Verdict evidence line:` prefix are stripped. A `VERDICT:` mention in the middle of a sentence does not count. A BLOCK in a body is sticky; otherwise the last standalone verdict wins. A review whose body starts with `<details>` then `<summary>Stale comment</summary>` (a newline between the tags is fine) is skipped. An empty `APPROVED` or `COMMENTED` review is skipped.

Ditto `APPROVE` passes. `REQUEST_CHANGES` blocks. Any other action is missing, not a pass. `state == CHANGES_REQUESTED` also blocks, including when the marker says `APPROVE`. A non-dismissed, non-stale `CHANGES_REQUESTED` review from either bot at the head with no parseable marker blocks.

A line that starts with `REPLIT:` or `GEMINI:` and is not one of the words above is not a verdict. It does not clear a real block at the same head.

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
