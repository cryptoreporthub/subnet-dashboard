## Issue C: Remove public ?refresh=true from /api/ops/readiness (after C1 and C2)
Model: composer-2.5 (slow). Final pass: GPT-4.6 Luna high.
Steps:
1. Remove refresh from api_ops_readiness (internal/health/routes.py:100-105) [RE]. Keep get_readiness_report(force=True) internal.
2. Update tests/test_audit_remediation.py:156-176; keep :179-207 [RE].
3. Regenerate .restless/openapi.json; run python scripts/restless_openapi.py --check (.github/workflows/ci-smoke.yml:62) [GEM].
Acceptance: ?refresh=true returns the cached response with no forced build; openapi check passes.
Risk: removing a public parameter (no repo caller [RE, path-limited]; external callers unknown).

