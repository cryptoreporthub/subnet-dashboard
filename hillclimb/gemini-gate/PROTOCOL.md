# Gemini gate hill-climb: the protocol, in one place

Written 2026-12-17 under the user's go for changes (a) to (d). No run was made to write it.
The decisions log (`decisions.tsv`) and `git log -- hillclimb/gemini-gate` hold the history;
this file holds the rules a next run follows.

## Rules in force
- **Models:** every runner, grader and helper is Haiku (`claude-haiku-5-5`). No Anthropic API calls. The advisor is the built-in advisor tool (Opus), not a helper.
- **Go before runs:** ask the user before every run, with the agent-call count. A run is rows x 2 calls (review + grade). The state file says 62 calls per 31-row run.
- **Split:** 70/30 train/test, in `cases.tsv` and `_state.json`. Test rows print counts only. Their grades are written to a gitignored sidecar (`traces/<case>_rep<k>_grade.json`), and the record keeps only hit, match flags, label and category counts, and bloat flags (`seal_grade` in `run_case.py`).
- **Frozen texts:** `REVIEWER_PROMPT.sha256` pins the runner prompt, template and brief. `GRADER_LAUNCH.sha256` pins `grader_launch.txt` and `grader_prompt.md`. `RUBRIC.sha256` pins the rubric. `dry_run.sh` checks all of them.
- **Grader launch text:** the pre-change wording, restored on 2026-12-17. The version with "Use only Read and Bash" and "Your final reply is your hand-back" is retired (`14e58348` added it; it is not used).
- **Hand-back:** runners and graders are told to reply with exactly `done`. A longer hand-back is counted and flagged (`handback_ok` / `grader_handback_ok` false, length only), not voided. Sealing, forbidden tools, messaging calls and missing artifacts still void the row. The harness cannot stop a subagent's final reply from reaching the launching session.
- **Tripwire:** stop a batch when two or more of its five case-reps void on forbidden tools, forbidden paths or missing artifacts. Hand-back text does not count.
- **Order of operations:** runner-only ingest first (it moves REVIEW.md into the grader dir and checks sealing); then `render_grader.py`, which reads REVIEW.md from the grader dir when the export no longer holds it (fixed in the follow-up commit; before that the render failed and batch 1 used a manual copy-back); then launch the grader. Write the decisions row before any launch.
- **Reporting:** `report.py` prints COUNTED and STRICT side by side. P1 is the headline. P2 sits beside it, never summed into it.

## Changes made during run 1 (commit, what changed)
- `8a378063`, `f9d85edd`, `8e0c79e9`: scanner rules (Bash path rule, `..` components, newlines end a command).
- `1a69f417`: first-five stop (baseline paused) and command-position scanner rule for gh/curl/wget.
- `1ad17ac6`: infra rows only on an API-error ending; attempts; `--pending`.
- `82a780bf`: grader root moved outside the exports' parent.
- `3fb3e979`: runner brief wording on HEAD and HEAD~1; reviewer prompt re-pinned.
- `82ab736c`: grader may read back its own GRADE.json.
- `543ec83c`: grader leak check no longer blocks on the repo name.
- `14e58348`: per-batch tripwire row and a changed grader launch text (since restored, see above).
- `e84adf27`: batch-2 stop.
- `a77106f3`: hand-back counted and flagged, not voided; strict and counted totals.
- `db83a151`: grader launch text restored; test grades sealed at ingest (fail-closed: anything but `train`); split-aware selftest; `GRADER_LAUNCH.sha256` pin; `PROTOCOL.md`.
- `d2062d22`: follow-up after review: fail-closed seal, corrected protocol, run 1 report saved as `report_run1.txt`.
- Follow-up commit (after `d2062d22`): `**/traces/` ignore pattern (the old `*/traces/` missed nested run folders); `render_grader.py` reads REVIEW.md from the grader dir.

Run 1 changes were made mid-run, so run 1 is not a clean protocol. The next run starts from this list.

## Known gaps (not fixed)
- `python3 -c` network use is not caught by the scanner.
- `https://` is checked only in plain-text transcripts.
- Interpreter checks cover only the REVIEW heredoc call.
- Test-row finding text reached the launching session in run 1 through three channels: subagent hand-backs (IM1678's expected finding; IM1671's one-line defect description), the `results.jsonl` dump (review findings and hit flags for RM1602 and IM1678), and the coordinator's own listing (RM1602's verdict line). Sealing covers storage from this point on, not these channels.
- Sealed grades live only in `traces/` sidecars inside the container. They are lost with it, so the test rows cannot be re-audited later from the repo.
- Sealing is forward-only. Run 1's pushed history still holds full grades for test rows in `baseline/results.jsonl`. They are not rewritten, since the file is append-only.
- `cases.tsv` on the branch holds expected text for test rows, so sealing stores less but the repo still holds that text. Moving it out of the repo is the user's decision.
- The launch text was checked once, by hand, against run 1's grader traces. The four pre-change traces (RM1602, RM1620, RM1679, RM1680) match `grader_launch.txt`. All six post-change traces (IM1601, IM1671, IM1672, IM1678, RM1600, RM1680b) differ from it. No harness check exists, so nothing stops a launch with different text.
- Hand-back counts from run 1's traces: before the change, 0 of 4 graders had a hand-back longer than `done`. After it, 5 of 6 did (IM1601, IM1671, IM1672, IM1678, RM1680b); RM1600 did not. The cases and batches differ, so no cause is claimed.

## Cost of one clean run (not approved; needs a new go)
31 scored case-reps x 2 calls = 62 calls. Estimated at about 217K tokens per case-rep, roughly 6.7M tokens. A clean run must be a fresh run, since run 1's rows came from changing rules.
