## OPEN_ITEMS
Held (nothing filed):
- This draft set and the Gemini prompt (GEMINI_REVIEW_PROMPT.md). Waiting on the user's go to file the issues. The prompt is posted on draft PR #1662 (comment 7303410921); Gemini's reply should be posted there too.
- Suggested filing order: A, C1, C2, B, E, then C, then E-cache, then D. E can ship alone. C after C1 and C2.

Needs decisions or checks:
- E-cache item 5 (GET /): closed as unreachable by a code reading at 303a132 (README Verified item 3). An instrumented run was not done. Gemini disagreed on the merits; the code does not support its claim.
- E-cache scope on subnets.db and desearch_spend.json (accept as cache-miss behavior or remove).
- E-cache item 1 design: settled to a flag defaulting True, passed False from web callers, threaded through `select_hourly_pick` into `score_subnet_for_hour` and `pick_reasons`. Not decided: which of the other default-hydrating sites (state_vector.py:637, :1260, :1266; convergence.py:68; root_context.py:92; pipeline.py:125, :130) a web GET reaches, and whether the `dpick_horizon` caller is GET-reachable.
- Worker cost of the near-miss step at a 75 minute cadence (no `score_universe`, shared hour-scored list, added tick timeout): not measured. Needs a small change in hourly_pick.py to expose the scored list; `select_hourly_pick` returns only the pick dict today.
- Shadow rows skipping scenario linking and judge positions (E step 1a): effect on tests and readers of `scenario_id` or `judge_scores_at_creation` on shadow rows not checked.

Backlog (parked by the user, unchanged):
- Browser watchlist and alert writes: auth handling is an open question. Details are withheld from this public PR and raised with the owner. Not tested live.
- Hook-text PR offer (rule 4 "ready-to-paste" wording).
- Fly token fix (user's).
- Handoff file out of date.
- Unknown whether the edited-out `@Gemini` mention on #1652 notified anyone.

## Could not verify (read this before filing)
- Prod env: Fly secrets, live env values (auth token settings, DESEARCH_API_KEY, any HOUR_PICK_REFRESH_MINUTES or PICK_SCHEDULER_ENABLED override set outside fly.toml), and the live worker /jobs output. Only committed fly.toml at 303a132 was read.
- Nothing was run. No test, no app run, no write-instrumented request. Every "write" claim is by code reading here, or Gemini's local RAN result, which I did not reproduce. This includes the cold-cache price_cache.json write, message_intel.db DDL on read, and the 15-17 soul_map writes per GET.
- Not re-checked this pass: readiness_cache.py:313-326, internal/health/routes.py:100-105, tests/test_audit_remediation.py ranges, fly.yml, .restless/openapi.json, the D1/D2 details, internal/liveness.py staleness at the 75 minute cadence, and the full soul_map write list. A's internal/learning/routes.py lines were checked at 1668, 1674, 1684, 1688 and 1695 only. readiness_cache.py:290-345 and fly.yml:222-258 were read in the Gemini revision round (C2); the guard was not run. state_vector.py:2118-2126 (the third hydration call site) is now read.
- Not read: static JS and templates (watchlist note), score_cache.py cost, whether anything else (docs, bots, dashboards) depends on hour near-miss shadow counts.
- Python version: prod runs 3.12; Gemini ran 3.11.2.
