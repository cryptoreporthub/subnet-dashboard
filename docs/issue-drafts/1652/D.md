## Issue D: Tracked follow-ups from the #1652 review (tracking issue)
Model: composer-2.5 (slow). Final pass: GPT-4.6 Luna high.
- D1 (F-09, P2, live): /api/learning-metrics returns HTTP 500 on a cold fallback. `_COLD_FALLBACK` omits "recent", so `_compute_learning_metrics` raises KeyError [GEM, RAN per Gemini; not re-run]. Fix: populate missing keys and use `snap.get("recent", [])`. Acceptance: cold request returns 200. File first.
- D2 (F-08): resolver features omit netuid, so `scenario_outcome_adjustment` returns 0.0 instead of +2.0 [GEM; memory_scoring.py:91 RE v5]. Fix: add netuid to features (resolver.py:840-850).
- D3 (F-06 part 2): `build_rotation_tokens_response` (rotation_tokens.py:108-130) writes data/soul_map.json (rotation_tokens_snapshot + trail event) via `_mirror_rotation_snapshot_to_soul_map` (:129). Callers (E-06): GET /api/rotation-tokens (internal/learning/routes.py:1838-1844) AND GET /api/cockpit/sections (internal/cockpit/routes.py:190 -> sections.py:437-441 `_build_rotation`) [RE for sections.py:437-441 and rotation_tokens.py:129; routes lines GEM]. Fix inside `build_rotation_tokens_response` (remove the mirror from the read builder, move it to a worker job if still needed) so both routes stop writing. Acceptance: both GETs leave data/soul_map.json byte-identical. The /api/cockpit/sections check also counts toward E-cache item 6.
Each D item can be filed separately.

## Follow-up issue: wire hour near-miss shadows into the learning loop
LIKELY NOT NEEDED. E's end-to-end acceptance check settles it at implementation (Verified item 1 is the reading, not a run). Hour near-miss shadows are classified by accuracy_lift and learning evidence, which do not filter by horizon. The resolver counts them, and they are excluded from council weight nudges by design. Keeping them (Decision b) preserves those buckets. No separate draft unless the end-to-end flow check fails.

