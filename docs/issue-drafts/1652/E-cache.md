## Issue E-cache: No writes at all from GET routes (price cache hydration, DB init, cache fallbacks, rotation writer)
Model: composer-2.5 (slow). Review pair: Gemini (design; this is a read-path design change) and GPT-4.6 Luna high. Depends on nothing; E can ship first.
Scope: after E, these GET paths still write non-learning state.
Items:
1. price_cache.json (+ .lock, .tmp) from `score_subnet_for_hour` [RE code, hydration claim VERIFIED by reading at :129, :1695, :1701 vs day scorer :1826, :1832; the cold-cache write itself GEM RAN]. Fix shape: a read-only mode threaded from web callers, not a blanket `allow_hydration=False`, because the worker hour job calls the same scorer and should keep hydrating. Gemini proposed the blanket form (matching the day scorer) or a flag; the choice is a design call for the review. Also check state_vector.py:2122-2126 (not read).
2. message_intel DB init on read: score_universe -> enrich_scoring_market_context (scoring_context.py:21) -> message_intel/models.py:30, 52 (`Database.__init__` -> `_init_schema`/`_migrate_schema`; WAL pragma) [GEM RAN, not re-read]. Fix: open read-only or skip schema init when the DB exists.
3. data/subnets.db fallback: subnets/feed.py:138-143 -> fetchers/taomarketcap.py:23-60 on an empty universe snapshot [GEM READ].
4. data/desearch_spend.json: `_market_context_with_weights` (server.py:2696) -> `_safe_macro_overlay` (:2704) -> ... -> desearch_spend.py:90-92, only with DESEARCH_API_KEY set and a macro cache miss [GEM READ]. Whether the key is set in prod is unknown.
5. GET / via internal/learning/dashboard_context.py:370 (`_pick_sections` -> `_ordered_hour_picks`). Reachability UNCONFIRMED: see Verified item 3. After E there are no learning writes on that path, but the price/DB writes in items 1-4 would still apply if it is reachable. First step: run GET / with writes instrumented and record the result in the issue.
6. GET /api/cockpit/sections (internal/cockpit/routes.py:190, mounted at server.py:515) -> `_build_rotation` (sections.py:437-441) -> `build_rotation_tokens_response` -> `_mirror_rotation_snapshot_to_soul_map` (rotation_tokens.py:129, :73-105 for the writer) [RE for sections.py:437-441 and rotation_tokens.py:129; rest GEM]. Same writer as D3; fixing it once in `build_rotation_tokens_response` covers this route and /api/rotation-tokens. Tracked in D3; list here for the combined acceptance.
Acceptance:
- With the response cache reset and data/ in an empty temp dir, each of GET /api/top-pick/hour, GET /api/rotation-tokens, GET /api/cockpit/sections and GET / leaves data/ unchanged (file list, bytes, and no new .lock/.tmp/.db). Run once per route.
- Worker jobs still populate price_cache.json and the other caches (existing worker tests pass).
Not decided here: how much of items 3 and 4 is accepted as cache-miss behavior versus removed. Gemini's table allowed "track explicitly if accepted".

