# Gemini merge-gate hillclimb: step 0 data

- cases.tsv: 21 rows across 20 PRs, one pinned 40-hex sha and base each.
- _state.json: train and test ids, split by PR.
- prompt_template.md: the generic scaffold taken from the live gate prompt on PR 1617. The numbered questions and PR-specific file lists are removed.
- runner_brief.md: neutral brief. Blinding: no eval words.

Data only. No production code changed. No eval run yet.
