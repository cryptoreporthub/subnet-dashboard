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
- **Order of operations:** runner-only ingest first; then render the grader; then launch the grader. Write the decisions row before any launch.
- **Reporting:** `report.py` prints COUNTED and STRICT side by side. P1 is the headline. P2 sits beside it, never summed into it.

## Changes made during run 1 (commit, what changed)
- `8a378063`, `f9d85edd`, `8e0c79e9`, `1a69f417`: scanner rules (Bash path rule, `..` components, command position for gh/curl/wget, newlines end a command).
- `1ad17ac6`: infra rows only on an API-error ending; attempts; `--pending`.
- `82a780bf`: grader root moved outside the exports' parent.
- `3fb3e979`: runner brief wording on HEAD and HEAD~1; reviewer prompt re-pinned.
- `82ab736c`: grader may read back its own GRADE.json.
- `543ec83c`: grader leak check no longer blocks on the repo name.
- `14e58348`: frozen grader launch text (since restored, see above); per-batch tripwire row.
- `e84adf27`: batch-2 stop.
- `a77106f3`: hand-back counted and flagged, not voided; strict and counted totals.
- `(this commit)`: grader launch text restored; test grades sealed at ingest; `GRADER_LAUNCH.sha256` pin; `PROTOCOL.md`.

Run 1 changes were made mid-run, so run 1 is not a clean protocol. The next run starts from this list.

## Known gaps (not fixed)
- `python3 -c` network use is not caught by the scanner.
- `https://` is checked only in plain-text transcripts.
- Interpreter checks cover only the REVIEW heredoc call.
- Test-row finding text reached the launching session in run 1 through hand-backs (IM1678, IM1671, RM1602). Sealing covers storage, not the hand-back channel.

## Cost of one clean run
31 scored case-reps x 2 calls = 62 calls. Estimated at about 217K tokens per case-rep, roughly 6.7M tokens. Not started; needs a new go.
