## Site fixes: cockpit rotation 24h key, and raw exception text in public cockpit panels (Refs #1652)
Model: not recorded here (repo rule: no model identifiers in repo artifacts).
Status: draft, not yet filed. Small and independent of A to E2. Surfaced by the confirm-pass review (comment 7307342989, findings F13 and F14) and checked at 303a132e by reading; nothing was run here.
1. Cockpit rotation panel always shows +0.00% 24h [RE].
   - `_build_rotation` (internal/cockpit/sections.py:437) sorts movers by `t.get("change_24h")` (:453) and formats `leader.get('change_24h')` (:458).
   - `build_rotation_tokens_response` (internal/council/rotation_tokens.py) emits `"price_change_24h"` (:124) and no `change_24h`.
   - So the sort key is 0 for every token and the printed change is always `+0.00%`; the "Top mover" is whichever token sorts first. The review reported `Top mover: SN1 (+0.00% 24h)` for `price_change_24h=12.5` [REV, ran].
   - Fix: read `price_change_24h` at :453 and :458 (change can be None in the emitter, :115-118, which the existing `or 0` already handles). Test: a token list with `price_change_24h=12.5` yields `+12.50%`.
2. Public cockpit panels return raw exception text [RE reading; not run].
   - `_build_council_picks` (sections.py:104-110) puts `{_exc}` into the panel summary: `f"{SECTION_TITLES['council_picks']} panel encountered an error: {_exc}"` (:108).
   - Same pattern one level up in `_safe_build` (sections.py:552-562): `f"... is temporarily unavailable ({exc}). ..."` (:559) for any section builder that raises.
   - Reach: GET /api/cockpit/sections (internal/cockpit/routes.py:190-193) -> `_build_sections_payload` -> `_build_sections_payload_sync` (:69-94) -> `get_cockpit_sections` (sections.py:580-583) -> `_safe_build` per section. `_empty_copy` (:60-68) stores the string in `summary`, and the route returns the payload unchanged. `cockpit_router` is `APIRouter(tags=["cockpit"])` with no dependency (routes.py:21). App-level auth middleware for this path was not checked, so "public" assumes none.
   - Fix: replace `{_exc}` and `{exc}` with a fixed message and keep the real exception in the existing `logger` calls (:105, :556). `internal/api_errors.py:11` `public_error` is the existing helper for dict payloads; a fixed string is enough for these panels. Test: patch a builder to raise `RuntimeError("secret-path")` and assert the response body does not contain it.
