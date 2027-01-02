## Issue A: Remove unused POST /api/scenario-memory (token-gated when WRITE_API_TOKEN is set); sanitize error text on GET and on top-pick/hour (cleanup and hardening)
Model: not recorded here (repo rule: no model identifiers in repo artifacts).
Refs #1652.
Evidence: POST internal/learning/routes.py:1688-1713 [RE]. GET internal/learning/routes.py:1668-1684 with `str(exc)` at :1684 [RE; leak GEM]. POST raw exc at :1695 and :1713 [GEM]; both lines are inside the POST handler that step 1 removes, so no separate sanitize step is needed for them. NEW: server.py:3454 `api_top_pick_hour` returns `str(exc)` [RE; GEM E-05].
Steps:
1. Remove the POST handler (internal/learning/routes.py:1688-1713).
2. Remove the POST entries in tests/test_endpoint_contract.py:158-162 and tests/test_phase2.py:294 (read the POST call around :293-296 first) [RE].
3. Regenerate .restless/openapi.json (the POST path is listed).
4. Replace `str(exc)` at internal/learning/routes.py:1684 with `public_error` (already imported in that module at internal/learning/routes.py:18).
5. Replace `str(exc)` at server.py:3454 with a fixed message or `public_error(exc, code=...)`; add the import from internal/api_errors.py.
Acceptance:
- Token unset: POST returns 405 (the path still has a GET).
- Token set, valid header: 405.
- Token set, no header: 401 from the write-auth middleware before routing.
- GET /api/scenario-memory error body and GET /api/top-pick/hour error body contain no exception text.
- tests/test_endpoint_contract.py and tests/test_phase2.py pass.
No fallback: the global unset-token default is not changed here [GEM].
Contract-test precedent: #1656 removed the GET resolve route and its contract entry in the same change [RE].

