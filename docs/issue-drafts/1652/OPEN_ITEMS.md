## OPEN_ITEMS
Held (nothing filed):
- This draft set (v6) and the Gemini prompt above. Waiting on the user's go to file the issues. The prompt is posted on draft PR #1661 (comment 7302904761); Gemini's reply should be posted there too.
- Suggested filing order: A, C1, C2, B, E, then C, then E-cache, then D. E can ship alone. C after C1 and C2.

Needs decisions or checks:
- E-cache item 5 (GET /) reachability: my static check says unreachable, Gemini says reachable. Settle with an instrumented run (Gemini prompt Q4).
- E-cache scope on subnets.db and desearch_spend.json (accept as cache-miss behavior or remove).
- E-cache item 1 design: flag threaded from web callers versus blanket allow_hydration=False (Gemini prompt Q3).
- Worker cost of adding score_universe to the hour job at a 60 minute cadence: not measured.

Backlog (parked by the user, unchanged):
- Browser watchlist and alert writes: auth handling is an open question. Details are withheld from this public PR and raised with the owner. Not tested live.
- Hook-text PR offer (rule 4 "ready-to-paste" wording).
- Fly token fix (user's). Fly checks go through Replit or Grok (memory note; this session's Fly credential returns 401).
- Handoff file out of date.
- Unknown whether the edited-out `@Gemini` mention on #1652 notified anyone.

## Could not verify (read this before filing)
- Prod env: Fly secrets, live env values (auth token settings, DESEARCH_API_KEY, any HOUR_PICK_REFRESH_MINUTES or PICK_SCHEDULER_ENABLED override set outside fly.toml), and the live worker /jobs output. Only committed fly.toml at 303a132 was read.
- Nothing was run. No test, no app run, no write-instrumented request. Every "write" claim is by code reading here, or Gemini's local RAN result, which I did not reproduce. This includes the cold-cache price_cache.json write, message_intel.db DDL on read, and the 15-17 soul_map writes per GET.
- Not re-checked this pass: readiness_cache.py:313-326, internal/health/routes.py:100-105, tests/test_audit_remediation.py ranges, fly.yml, .restless/openapi.json, the D1/D2 details, internal/liveness.py staleness at a 60 minute cadence, and the full soul_map write list. A's internal/learning/routes.py lines were checked at 1668, 1674, 1684, 1688 and 1695 only. state_vector.py:2122-2126 (the third hydration call site) is still unchecked.
- Not read: static JS and templates (watchlist note), score_cache.py cost, whether anything else (docs, bots, dashboards) depends on hour near-miss shadow counts.
- Python version: prod runs 3.12; Gemini ran 3.11.2.
