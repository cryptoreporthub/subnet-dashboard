# Gemini merge-gate hillclimb: step 0 data

- cases.tsv: 21 rows across 20 PRs, one pinned 40-hex sha and base each.
- _state.json: train and test ids, split by PR.
- prompt_template.md: generic scaffold. The PR number is removed. Output is returned, never posted.
- runner_brief.md: neutral brief. Blinding: no eval words.

Data only. No production code changed. No eval run yet.
