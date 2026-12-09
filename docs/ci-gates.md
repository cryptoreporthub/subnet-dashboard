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

The parser reads one internal result, `PASS`, `PASS-WITH-NITS`, or `BLOCK`. `PASS-WITH-NITS` counts as a pass, and the nit is named in the summary. A `PASS` is an exact ASCII header line. A `BLOCK` is a loose whole-word match after normalisation. Lines are split only on `\n`, `\r\n`, and `\r`. A blank line is empty after removing ASCII spaces and tabs. At most one leading BOM is removed from the start of the body. Each line then drops trailing ASCII spaces and tabs. `PASS` has no Unicode normalisation and no zero-width stripping.

Closed fences and lines matching `^ {0,3}>` are skipped for every role. A fence opener is `^ {0,3}(`{3,}|~{3,})(.*)$`, and a backtick fence whose info string contains a backtick is not a fence. The closer is `^ {0,3}` plus the same character repeated at least as many times as the opener, then only spaces or tabs. A fence with no closer stays open: its interior is scanned for `BLOCK` and is never a `PASS`. A `PASS` line between `<!--` and the next `-->` does not count, except a Ditto marker, which is an HTML comment by design.

Within one review, any `BLOCK` beats a `PASS` for that role. A `PASS` is dated `created_at` (or `submitted_at` for a review). A `BLOCK` or unparseable line is dated by the later of `created_at` and `updated_at`. Those stamps are parsed as instants (`Z` means `+00:00`) and compared in UTC, per role, so editing a comment does not move an existing `PASS` to the edit time. An equal or newer `BLOCK` beats a `PASS`. A newer `PASS`, or a new commit, clears a `BLOCK`. Head time is the earlier of the head commit's committer date and the earliest `created_at` of a check suite for that SHA on this repo, including suites on later paginated pages. If there is no check suite, the committer date alone. Using the earlier stamp only makes more comments count, so a future-dated committer date cannot hide a `BLOCK`. If GitHub never creates a check suite for that SHA, only the committer date is used.

The SHA slot on an owner line is the 7 to 40 hex right after `@` on that `REPLIT:` or `GEMINI:` line, whatever the word (`REPLIT: looks good @ <sha>` still has a slot). On a Cursor line it is the hex after `@` following the verdict word. If that slot names a commit other than the head (prefix match against the head SHA fails) and the line does not name the head elsewhere, the line is off-head and ignored, any time, whatever the word. If the slot binds the head, the line counts at any time. A line with no slot SHA counts only when the comment was posted or edited after the head time (or the head time is unknown), except that a head-matching 7 to 40 hex anywhere on that slotless line still binds it to the head.

Owner verdicts (`replit`, `gemini`) come only from issue comments by `cryptoreporthub` whose `performed_via_github_app` is null or `antigravity-for-github`. A pull request review from that login is not an owner verdict. A `PASS` or `PASS-WITH-NITS` is exact upper case on the raw line, only in the leading block, and only when `created_at` is after the head time (or the head time is unknown): `^(REPLIT|GEMINI): (PASS|PASS-WITH-NITS) @ <40-hex head>$`. The leading block starts at raw line 1. It is the opening run of those lines and of `^(REPLIT|GEMINI): BLOCK @ <7-40 hex>$`. A blank line 1 means there is no leading block. The block ends at the first blank line or the first line that is not one of those, so a `PASS` after a preamble, after a leading blank, or after prose is unparseable and counts as `BLOCK`. A `BLOCK` is loose. Outside a closed fence or a `^ {0,3}>` quote, there is no decoding. A line is odd when its raw text (after dropping complete single-backtick spans, unless the line has a backslash or a run of two or more backticks) contains an HTML character reference (`&` then `#` or a letter, then up to 32 more characters, then `;`), any non-ASCII character, an ASCII control other than tab, or a backslash. The skeleton is that text lowercased with every non `a-z` character dropped. If the line is odd and the skeleton contains `replit` or `gemini` (or that word with one letter missing, so a substituted look-alike still hits), that role is `BLOCK`. A Cursor review does the same with `verdict`. If the skeleton contains `donotmerge`, `dontmerge`, `notreadytomerge`, or `notreadyformerge` (or one letter missing), it is a veto and blocks the roles that have a `PASS` line in that same comment. A real review that names a role on the same line as an em dash, arrow, or other non-ASCII character therefore `BLOCK`s that role. Keep verdict lines, and lines that name a role, pure ASCII.

Plain ASCII lines (not odd) strip HTML comments and tags to nothing, strip emphasis, `~`, markdown links, and URLs, then match `REPLIT:` or `GEMINI:` and a whole word from `BLOCK`, `CHANGES REQUESTED`, `REQUEST CHANGES`, `DO NOT MERGE`, `ISSUES FOUND`, `NOT READY`, `REJECT`, `FAILED`, `MODIFY`, `REVISE`, or `FAIL`, in any case, including after leftover text such as `<b>note</b>REPLIT: BLOCK`. A `<` joins the next line only when it opens a real HTML tag (`<` then `[A-Za-z]`, `/`, or `!`) and the next line contains `>`. The BLOCK scan and the prose veto run over both the raw lines and the joined lines. Any other exact `REPLIT:` or `GEMINI:` line that is not a strict pass is unparseable and counts as `BLOCK` when the slot SHA binds this head, or when there is no slot SHA and the comment is after the head time. `REPLIT: APPROVED` and `REPLIT: PASS (see @alice)` are unparseable `BLOCK` only in those cases. A lower-case line with none of those block words, such as `Replit: Verdict: PASS at <sha>`, is not a verdict. The phrases `do not merge`, `don't merge`, `not ready to merge`, and `not ready for merge` are matched on the stripped ASCII text and block only the roles that have a `PASS` line in that same comment. Prose is not scanned for the word `BLOCK`.

Cursor (`cursor[bot]`) verdicts come only from a pull request review whose `review.commit_id` equals the head and `state` other than `DISMISSED`. `state == CHANGES_REQUESTED` at this head is `BLOCK` before the stale-wrapper filter and the empty-body skip, whatever the body says. Other states still drop a stale `<details><summary>Stale comment</summary>` wrapper and drop an empty body when `state` is `APPROVED` or `COMMENTED`. A strict `PASS` is exact upper case on the first non-blank line after the leading `<!-- CURSOR_AUTOMATION_ID: ... -->` lines, blank lines between them allowed: `^VERDICT: (PASS|PASS-WITH-NITS) @ <40-hex head>$`. `state == CHANGES_REQUESTED` blocks even when that line says `PASS`. Anywhere outside a closed fence or a `^ {0,3}>` quote, the same odd-line skeleton rule and the same stripped-ASCII loose block words as an owner line `BLOCK`. An off-head slot SHA is ignored. A balanced-backtick `` `VERDICT: PASS @ <40-hex head>` `` never sets Cursor to `PASS`; `fallback_pass` is only a shadow counter. Anything else, including bold, a parenthetical, a short SHA, indentation, or a strict line below prose or HTML, is not a verdict. The same veto phrases, matched on the stripped ASCII text or on an odd skeleton, block Cursor. A newer review at the same head with no verdict clears a `PASS` and keeps a `BLOCK`.

Ditto (`ditto-code[bot]`) uses the same review binding as Cursor. `<!-- ditto-review-verdict:v1:APPROVE:<40-hex head> -->` on its own line passes. Any other `ditto-review-verdict:v1` action blocks, and `REQUEST_CHANGES` or that other action may use a 7 to 40 hex prefix of the head or no SHA. A 7 to 39 hex `APPROVE` does not pass. `ditto-review-progress` is not a verdict. `state == CHANGES_REQUESTED` blocks even when the marker says `APPROVE`. A marker inside a closed fence, a `>` quote, or an outer HTML comment does not count.

Unparseable owner examples below assume the comment was posted after the head time (or the head time is unknown). A matching example posted only before the head, with no head-binding SHA, is ignored.

```verdict-examples
REPLIT: PASS @ <head> => PASS
GEMINI: PASS-WITH-NITS @ <head> => PASS-WITH-NITS
GEMINI: BLOCK @ <head> => BLOCK
GEMINI: BLOCK @ <prefix> => BLOCK
- REPLIT: PASS @ <head> => UNPARSEABLE
**GEMINI:** PASS @ <head> => UNPARSEABLE
`REPLIT: PASS @ <head>` => UNPARSEABLE
REPLIT: PASS (see @alice) => UNPARSEABLE
REPLIT: APPROVED => UNPARSEABLE
REPLIT: BLOCK: regression => UNPARSEABLE
REPLIT: MODIFY => UNPARSEABLE
VERDICT: PASS @ <head> => PASS
VERDICT: PASS-WITH-NITS @ <head> => PASS-WITH-NITS
VERDICT: BLOCK @ <head> => BLOCK
VERDICT: FAIL @ <head> => BLOCK
VERDICT: CHANGES REQUESTED @ <head> => BLOCK
VERDICT: ISSUES FOUND @ <head> => BLOCK
VERDICT: REJECT @ <head> => BLOCK
VERDICT: DO NOT MERGE => BLOCK
1. VERDICT: BLOCK @ <head> => BLOCK
<p>REPLIT: BLOCK @ <head></p> => BLOCK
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

## If you rename the required job

GitHub, Settings, Branches, `main`, Require status checks. Set **`smoke`** (the job name, not the workflow file name). Pin that required check's source to GitHub Actions rather than any source.
