# Gemini merge-gate hillclimb: step 0 data

- cases.tsv: 28 rows (25 scored; RM1630, SEEDS and SEEDA excluded), one pinned 40-hex sha and base each; SEEDD is the only row with a patch file.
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
