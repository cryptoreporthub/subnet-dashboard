# Gemini merge-gate hillclimb: step 0 data

- cases.tsv: 33 rows (30 scored after bait and deletion rows; RM1630, SEEDS and SEEDA excluded), one pinned 40-hex sha and base each; SEEDD is the only row with a patch file.
- _state.json: train and test ids, split by PR.
- prompt_template.md: generic scaffold. The PR number is removed. Output is returned, never posted.
- runner_brief.md: neutral brief. Blinding: no eval words.

Data only. No production code changed. No eval run yet.

Revision 3 (harness): rubric grades by content, never by the reviewer's label; INVALID is a separate
format-failure count. Row SEEDL is now diff-based in rotation_tokens.py. export.sh strips narrative
paths (cursor-agents-communication, docs, queue, handoffs, attached_assets, artifacts, results,
CHANGELOG, AGENTS, DEPLOY, replit.md, mission-control prompts) from both commits unless the diff
touches them; `harness/leak_grep.py ROOT` counts what is left. `harness/grader_prompt.md` is the
blinded grader prompt. `harness/run_case.py` runs the non-model steps for one case and rep.

Revision 4: scan_transcripts.py is an allowlist (Bash must start with `cd <export> &&`; Read, Grep and
Glob take absolute in-export paths; no Agent, mcp__*, WebFetch, WebSearch) and the brief renders the
export path. `harness/render_grader.py CASE REVIEW_FILE` fills the grader prompt and refuses a leak. (Replaced in revision 6.)
`harness/overlap.py` lists seed/positive file overlap. cases.tsv has a ground_truth column. SEEDS and
SEEDA are excluded, so 25 rows are scored (50 calls per run). `run_case.py --run DIR` writes
DIR/results.jsonl and copies each transcript to DIR/traces/ with cp.

Revision 5: IM1678 moved to test and CL1712 to train (split leak). Bait rows (BTa-c, kind bait) and deletion
rows (DLa-b, kind deletion) added; the grader JSON gains false_alarms and fixes; `harness/report.py` computes
recall, false alarms by category and fix-size bloat. 30 scored rows: 60 calls per run, 180 for the 3-run baseline.
`harness/REVIEWER_PROMPT.sha256` pins the reviewer prompt files, which this revision does not change.

Revision 6 (file protocol): reviews and grades of test rows never enter the orchestrator's context.
Every (run, case, rep) gets a fresh export (`export.sh --run NAME --rep K ID`; run_case.py keys by the run directory name); never reuse one. render_grader.py refuses a grader dir that already holds GRADE.json.
`render_brief.py ID <export>` renders the brief, which tells the runner to write its review to
<export>/REVIEW.md with Bash and reply exactly `done`. The runner is a general Haiku Agent (model "haiku",
foreground) given only that brief. `render_grader.py ID <export>` reads REVIEW.md, writes
$HILLCLIMB_GRADERS (default /tmp/hillclimb-graders)/<export name>/GRADER.md (outside every export) and prints only OK. The grader is a general Haiku
Agent whose whole prompt is `Read <grader dir>/GRADER.md and write the JSON result to <grader dir>/GRADE.json
using Bash, then reply exactly done.`
`run_case.py --run NAME --case ID --rep K --transcript RUNNER_OUTPUT_FILE --ingest --grader-transcript
GRADER_OUTPUT_FILE` takes the output_file paths from the launch results (the orchestrator never reads them),
reads REVIEW.md and moves it out of the export, scans both transcripts (runner: the export allowlist;
grader: a Read of its GRADER.md and a Bash write of its GRADE.json only), requires each final message to be
exactly `done`, cps the transcripts to NAME/traces/, reads GRADE.json and appends to NAME/results.jsonl. An
advisor call, Skill load or other non-allowlisted tool call is a harness error; hook-injected text is not a
tool call and is ignored. A train row prints its line; a test row prints only `cases= pass= fail= errors=`.
`run_case.py --selftest` and `dry_run.sh` check this.

Infra rows. A row is `infra:` only when a transcript's last line is an API error (rate_limit, 429, overloaded). A clean
finish with no REVIEW.md is an ordinary harness error and is never re-rolled. If only the grader died, rerun the grader
alone against the existing REVIEW.md. A rerun of the same (case, rep) uses `--attempt N` (fresh export, trace suffix
`_aN`, never overwriting an earlier trace). The latest row per (case, rep) counts; an infra row is out of the recall,
the error counts and the 10% stop count. `run_case.py --pending --run NAME --reps N` lists pairs with no non-infra row.
