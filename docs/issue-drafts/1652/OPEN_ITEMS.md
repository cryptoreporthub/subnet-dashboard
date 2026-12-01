## OPEN_ITEMS
Held (nothing filed):
- This draft set (v6) and the Gemini prompt above. Waiting on the user's go to (1) post the prompt as a `Claude to Gemini:` comment on #1652, (2) file the issues. The venue for the set review (comment on #1652 per the standing rule, or the draft PR per the other session's plan) is the user's choice.
- Suggested filing order: A, C1, C2, B, E, then C, then E-cache, then D. E can ship alone. C after C1 and C2.

Needs decisions or checks:
- E-cache item 5 (GET /) reachability: my static check says unreachable, Gemini says reachable. Settle with an instrumented run (Gemini prompt Q4).
- E-cache scope on subnets.db and desearch_spend.json (accept as cache-miss behavior or remove).
- E-cache item 1 design: flag threaded from web callers versus blanket allow_hydration=False (Gemini prompt Q3).
- Worker cost of adding score_universe to the hour job at a 60 minute cadence: not measured.

Backlog (parked by the user, unchanged):
- Browser watchlist, threshold and alert writes send no auth token and would get 401 with WRITE_API_TOKEN set (PUT /api/watchlist, PUT /api/watchlist/thresholds, POST /api/conviction-alerts/notify; also unchecked: chat_stream.js:183). The main watchlist save swallows the error (message_intel_feed.js:249-258). Not tested live. Whether public visitors should save is an auth and public-write design question for Gemini first. No issue drafted.
- WRITE_API_TOKEN not rotated since 2025-07-30 (per Cursor; relayed). Rotation needs a plan for everything that sends the token.
- Hook-text PR offer (rule 4 "ready-to-paste" wording).
- Fly token fix (user's). Fly checks go through Replit or Grok (memory note; this session's Fly credential returns 401).
- Handoff file out of date.
- Unknown whether the edited-out `@Gemini` mention on #1652 notified anyone.

## Could not verify (read this before filing)
- Prod env: Fly secrets, live env values (WRITE_API_TOKEN set or not, DESEARCH_API_KEY, any HOUR_PICK_REFRESH_MINUTES or PICK_SCHEDULER_ENABLED override set outside fly.toml), and the live worker /jobs output. Only committed fly.toml at 303a132 was read.
- Nothing was run. No test, no app run, no write-instrumented request. Every "write" claim is by code reading here, or Gemini's local RAN result, which I did not reproduce. This includes the cold-cache price_cache.json write, message_intel.db DDL on read, and the 15-17 soul_map writes per GET.
- Not re-read this pass (carried from v5 or Gemini): routes.py:1668-1713 line numbers for A, scenario_memory.py and scenario_outcomes.py lines for B, resolver_scheduler.py and background_boot.py lines, readiness_cache.py:313-326, internal/health/routes.py:100-105, tests/test_audit_remediation.py ranges, fly.yml, .restless/openapi.json, ci-smoke.yml lines, D1/D2 details, state_vector.py:2122-2126, internal/liveness.py staleness behavior, the full soul_map write list.
- Not read: static JS and templates (watchlist note), score_cache.py cost, whether anything else (docs, bots, dashboards) depends on hour near-miss shadow counts.
- Unchanged-by-me Gemini items (E-01, E-03 write lists, Q3 worker trace) were only spot-checked at the lines cited above.
- Python version: prod runs 3.12; Gemini ran 3.11.2.
