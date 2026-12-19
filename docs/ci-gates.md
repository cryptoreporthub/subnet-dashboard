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

The parser reads one internal result, `PASS`, `PASS-WITH-NITS`, or `BLOCK`. `PASS-WITH-NITS` counts as a pass, and the nit is named in the summary. Matching is on the raw line after at most one leading BOM, a split on `\n` / `\r\n` / `\r`, and trailing ASCII spaces and tabs. There is no decoding, no stripping of tags, emphasis, links or entities, and no Unicode handling. `PASS` and `BLOCK` are exact lines on line 1. Everything else is `PENDING`, never `BLOCK`.

Head time is the earlier of the head commit's committer date and the earliest `created_at` of a check suite for that SHA on this repo, including suites on later paginated pages. If there is no check suite, the committer date alone. Using the earlier stamp only makes more comments count. Stamps are `created_at` (or `submitted_at` for a review), never `updated_at`. An edit of an old comment does not make it newest.

Closed fences and lines matching `^ {0,3}>` are skipped when parsing a strict `PASS` and when parsing a Ditto marker. A fence opener is `^ {0,3}(`{3,}|~{3,})(.*)$`, and a backtick fence whose info string contains a backtick is not a fence. The closer is `^ {0,3}` plus the same character repeated at least as many times as the opener, then only spaces or tabs. A fence with no closer stays open and is never a `PASS`. A `PASS` line between `<!--` and the next `-->` does not count, except a Ditto marker, which is an HTML comment by design.

The SHA slot on an owner line is the 7 to 40 hex right after `@` on a line shaped `^(REPLIT|GEMINI):` (`REPLIT: looks good @ <sha>` still has a slot). On a Cursor header it is the hex after `@` on a `VERDICT:` line. If that slot names a commit other than the head (prefix match against the head SHA fails) and the line does not name the head elsewhere, the line is off-head and ignored, any time, whatever the word. It neither sets nor resets the role. A strict line whose SHA binds the head counts even when the comment is older than the head time. Other items count only when `created_at` is after the head time (or the head time is unknown).

Owner verdicts (`replit`, `gemini`) come from issue comments by `cryptoreporthub` whose `performed_via_github_app` is null or `antigravity-for-github`. A `COMMENTED` pull request review from that login is not an owner verdict. The owner-app allowlist does not include `ditto-code`; Ditto keeps its own marker and review path.

A strict owner `PASS` is exact ASCII, upper case, single spaces, on raw line 1, plus raw line 2 when line 1 is itself a strict owner line and line 2 names the other owner role: `^(REPLIT|GEMINI): (PASS|PASS-WITH-NITS) @ <exact 40-hex head>$`. If line 2 repeats line 1's role, line 2 is ignored and line 1 stands. A strict owner `BLOCK` is the same shape with a block word and a 7 to 40 hex prefix of the head: `^(REPLIT|GEMINI): (<block word>) @ <hex>$`. Block words are `BLOCK`, `CHANGES REQUESTED`, `REQUEST CHANGES`, `DO NOT MERGE`, `NOT READY`, `ISSUES FOUND`, `REJECT`, `FAIL`, `FAILED`, `MODIFY`, `REVISE`.

To decide whether an item names a role (the reset question), skip every leading HTML comment, blank line, and markdown heading that names no role, then look at the first remaining line. Lowercase it and split it into runs of ASCII letters `a-z`. The line names a role when one run equals `replit`, `gemini`, or `verdict` exactly (whole word). There is no one-letter-miss matching. A later item whose reset line names the role, and that is not a strict `PASS` or strict `BLOCK`, is `PENDING` and supersedes an earlier strict verdict for that role. A later owner comment whose reset line names no role is not attributed and does not reset a verdict. A strict `PASS` whose `updated_at` is later than `created_at` is `PENDING` (fail closed on edits). `PASS` is not gated on head time.

A `CHANGES_REQUESTED` review at this head from any mapped author is `BLOCK` for that author's role. On round 16 (`7502ac4`) an owner `CHANGES_REQUESTED` review was skipped in the owner path (inferred: GitHub does not let a PR author request changes on their own PR). The evaluator honors `CHANGES_REQUESTED` at the head from any author; an owner review would block the owner bucket.

Cursor (`cursor[bot]`) verdicts come from a pull request review whose `review.commit_id` equals the head and `state` other than `DISMISSED`, and from `cursor[bot]` issue comments. `state == CHANGES_REQUESTED` at this head is `BLOCK` before the stale-wrapper filter and the empty-body skip, whatever the body says, and stays `BLOCK` after a later strict Cursor `PASS`. Other states still drop a stale `<details><summary>Stale comment</summary>` wrapper and drop an empty body when `state` is `APPROVED` or `COMMENTED`. Line 1 for Cursor is the header slot: the first non-blank line after the leading `<!-- CURSOR_AUTOMATION_ID: ... -->` lines. A strict `PASS` is `^VERDICT: (PASS|PASS-WITH-NITS) @ <exact 40-hex head>$` on that slot. A strict `BLOCK` is `^VERDICT: (<block word>) @ <7-40 hex prefix of head>$`. An off-head `VERDICT:` header is ignored. A newer Cursor review at the head with no strict header is `PENDING` and supersedes an earlier strict Cursor verdict. A balanced-backtick `` `VERDICT: PASS @ <40-hex head>` `` never sets Cursor to `PASS`; `fallback_pass` is only a shadow counter.

Ditto (`ditto-code[bot]`) uses the same review binding as Cursor. `<!-- ditto-review-verdict:v1:APPROVE:<40-hex head> -->` on its own line passes. Any other `ditto-review-verdict:v1` action blocks, and `REQUEST_CHANGES` or that other action may use a 7 to 40 hex prefix of the head or no SHA. A 7 to 39 hex `APPROVE` does not pass. `ditto-review-progress` is not a verdict. `state == CHANGES_REQUESTED` blocks even when the marker says `APPROVE`. A marker inside a closed fence, a `>` quote, or an outer HTML comment does not count.

Supersede: for each role, the item with the latest `created_at` whose reset line names the role decides (Cursor reviews at the head always take part). The reset line is the first remaining line after skipping leading HTML comments, blank lines, and markdown headings that name no role. Order by `created_at`, never `updated_at`. Raw line 1 a strict `PASS` at the exact 40-hex head: `PASS` or `PASS-WITH-NITS`. Raw line 1 a strict `BLOCK`: `BLOCK`. Raw line 2 may carry the other owner role when line 1 is a strict owner line. Anything else that names the role: `PENDING`. Off-head lines and items whose reset line does not name the role do not take part. `CHANGES_REQUESTED` on a Cursor, Ditto, or owner review at the head is always `BLOCK`, whatever came later.

Producer rules: verdict lines must be pure ASCII on line 1; every verdict comment names its role on line 1; coordinator or relay comments must not name a role on line 1 (for example "Replit's BLOCK on X is fixed in Y" would reset Replit to pending: fail closed, but noisy). Anything else waits.

`PENDING` examples below assume the comment was posted after the head time (or the head time is unknown). A matching example posted only before the head, with no head-binding SHA, is ignored.

```verdict-examples
REPLIT: PASS @ <head> => PASS
GEMINI: PASS-WITH-NITS @ <head> => PASS-WITH-NITS
GEMINI: BLOCK @ <head> => BLOCK
GEMINI: BLOCK @ <prefix> => BLOCK
REPLIT: FAIL @ <head> => BLOCK
VERDICT: REQUEST CHANGES @ <head> => BLOCK
- REPLIT: PASS @ <head> => PENDING
**GEMINI:** PASS @ <head> => PENDING
`REPLIT: PASS @ <head>` => PENDING
REPLIT: PASS (see @alice) => PENDING
REPLIT: APPROVED => PENDING
REPLIT: BLOCK: regression => PENDING
REPLIT: MODIFY => PENDING
REPLIT: BLOCK @ <head> (pre-merge) => PENDING
VERDICT: PASS @ <head> => PASS
VERDICT: PASS-WITH-NITS @ <head> => PASS-WITH-NITS
VERDICT: BLOCK @ <head> => BLOCK
VERDICT: FAIL @ <head> => BLOCK
VERDICT: CHANGES REQUESTED @ <head> => BLOCK
VERDICT: ISSUES FOUND @ <head> => BLOCK
VERDICT: REJECT @ <head> => BLOCK
VERDICT: DO NOT MERGE => PENDING
1. VERDICT: BLOCK @ <head> => PENDING
<p>REPLIT: BLOCK @ <head></p> => PENDING
Replit: Verdict: PASS at 9a04a892 => PENDING
`VERDICT: PASS @ <head>` => PENDING
<!-- ditto-review-verdict:v1:APPROVE:<head> --> => PASS
<!-- ditto-review-verdict:v1:REQUEST_CHANGES:<head> --> => BLOCK
<!-- ditto-review-verdict:v1:REQUEST_CHANGES:<prefix> --> => BLOCK
<!-- ditto-review-verdict:v1:COMMENT:<head> --> => BLOCK
<!-- ditto-review-verdict:v1:APPROVE:<prefix> --> => PENDING
VERDICT: PASS. => PENDING
VERDICT: PASS @ <prefix> => PENDING
VERDICT: PASS (BLOCK) => PENDING
**VERDICT:** PASS @ <head> => PENDING
VERDICT: PASS. looks good => PENDING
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

A later owner comment whose reset line names no role cannot be attributed and does not reset a verdict (producer-side fix: every verdict comment names its role on the reset line). Encoding and confusable disguises are not detected (Unit 3 entry requirement). Owner bucket mixing remains (P0-9): `replit` and `gemini` share the `cryptoreporthub` login. Honoring `CHANGES_REQUESTED` at the head from any author stays the rule; an owner `CHANGES_REQUESTED` review being skipped on round 16 (`7502ac4`) is inferred (GitHub does not let a PR author request changes on their own PR). An edited strict `PASS` (`updated_at` later than `created_at`) is `PENDING`, including when GitHub bumps `updated_at` for a reason other than a body edit.

## If you rename the required job

GitHub, Settings, Branches, `main`, Require status checks. Set **`smoke`** (the job name, not the workflow file name). Pin that required check's source to GitHub Actions rather than any source.
