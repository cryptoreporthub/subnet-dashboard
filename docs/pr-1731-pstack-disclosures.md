# PR #1731 pstack disclosures

## Combined fix round 7 (revised — board on e9e8b0db)

**Shipped on branch after Joshua GO:** `generator.py` recap JSON `action=HOLD` when `published=False` (+ serve_paths tests). **`feed.py` registry-label one-liner reverted** — tracked in [#1737](https://github.com/cryptoreporthub/subnet-dashboard/issues/1737), not this PR.

Roadmap: cockpit 60s cache, Ditto timeout budget, snapshot feed-on-hit, leftover recap identity.

## Combined fix round 6 (board on 08b928d1)

Replit/Gemini/Ditto F3: `_summarize_pick` `published` requires dict `pick`, LONG/BUY action, and `_row_is_servable(row)`; daily recap markdown parenthetical is `hold/candidate` when not published. `api_daily_pick_weighed` reads `get_today_pick_readonly()` (pending → empty shortlist). Out of scope: `feed.py`, F1 hour HOLD shadow, F2 record-before-fill, F4 cache at rest.

Pre-push: pstack self-review `cursor-grok-4.6-medium` APPROVE (`internal/1731-fix-round-6-pstack-self-review.md`). OCR CLI not on VM (`which ocr` empty).

## Combined fix round 5 (board on 8622b6ee)

Replit/Gemini: `strip_nested_pick_unless_published_action` shared with readonly; applied in `worker_proxy._cached_payload_response` and `server._today_daily_pick_for_board`. Conviction scan skips any action ∉ {LONG,BUY}. Out of scope: `feed.py`, Ditto cockpit Mediums, letter nits.

Pre-push: pstack self-review `cursor-grok-4.6-medium` APPROVE (`internal/1731-fix-round-5-pstack-self-review.md`). OCR CLI not on VM (`ocr` missing).

## Combined fix round 4 (board on f5c79c2d)

Gemini/Replit/Auto: `get_today_pick_readonly` strips nested `pick` unless parent `action` is `LONG`/`BUY` (all non-published actions, not HOLD-only). JUnit NEW: `test_home_hero_and_pick_sections_do_not_call_engine` expects `day_picks == []` after HOLD strip.

Out of scope: `feed.py` degraded snapshot (roadmap). Other Ditto Mediums unchanged.

Pre-push: pstack self-review subagent `cursor-grok-4.6-medium` APPROVE (`internal/1731-fix-round-4-pstack-self-review.md`). OCR CLI unset.

## Combined fix round 3 (board on 48933b70)

Replit HIGH + related readers: `get_today_pick_readonly` strips nested `pick` on stored HOLD (file unchanged). Replit/Ditto MEDIUM: no-subnets HOLD writes `hold_kind: data`. Ditto hour-cache Medium: `_hour_pick_cache_get` matches fingerprint + TTL without live-feed-only gate. Ditto generator `:87`: `published` requires dict `pick` and LONG/BUY.

Deferred per GO: Ditto HIGH `feed.py` empty degraded snapshot; all other Ditto nits.

Pre-push: pstack self-review subagent `cursor-grok-4.6-medium` APPROVE (`internal/1731-fix-round-3-pstack-prepush.md`). OCR CLI unset (`OCR_LLM` unset).

## Combined fix round 2 (board on 579e7203)

Letter `available`/`held`/`published` keyed off row action LONG/BUY, not leftover pick presence. Hour cache stores one `entry` dict and swaps it once. `_today_daily_pick_for_board` still treats a local today row as authoritative (no revert of 1168); pin `test_board_keeps_local_unservable_today_long_over_worker_cache`. Rank-1 learning record runs before fill `score_universe`; fill scoring exceptions skip fill ranks and keep #1.

RED then GREEN. OCR CLI still missing (`ocr review`, `OCR_LLM` unset). Comment Sicko: no new sermons. Inline `_row_is_servable` import in generator moved to module top.

Skipped: Haiku nits, Ditto Medium 1 revert of 1168, unread-file carry-overs. No `@claude` from cursor[bot].

## Combined fix round 1 (thorough Ditto comment 7786962662)

HIGH asking answered as (a): keep fail-closed rewrite of a today LONG with no `feed_source`. Pin `test_legacy_long_without_feed_source_regens_to_data_hold_on_non_live_feed`. Do not restore the `f514c44` exemption.

MEDIUM: `_row_is_servable` is `not _published_pick_fails_gate(row)`. HOLD rows with a pick dict keep stored `hold_kind` and `reason`.

LOW nits from that comment were not in the merge-blocking bar. Automated Ditto run `1123c3b0` cache findings were not this thorough comment. Not fixed.

OCR CLI (`ocr review`) was not on this VM. `OCR_LLM` unset. Mechanical comment pass: Comment Sicko MUST KILL on the `_row_is_servable` sermon docstring. Dropped the sermon. Kept a one-line contract.

## This Cursor round (finish checks)

Principles read and applied are listed in the hand-off comment on #1731.

Skipped, with why:

- `tdd` / failing-first production change. No production bug was proven.
- `architect`, `swarm`, `arena`, `interrogate`. No new design and no application diff.
- `principle-experience-first`, `principle-exhaust-the-design-space`, `principle-redesign-from-first-principles`. Not in scope.
- `principle-type-system-discipline`, `principle-migrate-callers-then-delete-legacy-apis`, `principle-separate-before-serializing-shared-state`. No API or sharing change.
- `no-comments` / Comment Sicko. No application diff.
- `control-ui` / `control-cli`. No UI or CLI change.
- `/setup-pstack` role file `pstack-models.mdc` is missing in this environment. Rerun `/setup-pstack` locally.

Async launches this round: none. Tests ran in the main session with `.venv/bin/pytest` and `.venv/bin/python`.

## Earlier Claude rounds (from the c0d83e42 hand-off)

- Round commits after 19d74b48 carry `Co-Authored-By: Claude Sonnet 5.5` and a Claude session trailer.
- The first worker of that round did not read principle files and reported no test runs. Later RED/GREEN runs went through Haiku in fresh worktrees.
- Several Haiku runs launched asynchronously despite the foreground flag, then finished. Results were checked against logs.
- One-round Bash exception the owner allowed earlier is over.

## Check outcomes (no production change)

1. Overlap RED at `e4ef9d91` alone is `assert 'timeout' != 'timeout'`. Combined F10 `wait(timeout=2.0)` is the mindmap test, not this one.
2. Mindmap order dependence is `tests/test_endpoint_contract.py` filling `internal.mindmap.routes._cache` via `GET /api/mindmap/graph` (30s TTL). Pre-existing on main `05923db1`. Not caused by this PR.
3. Pin test goes red (`LONG` vs `HOLD`) for `registry` and `None` when `feed_not_live` is removed. Restored.
4. `tests/test_fail_closed_a_1729_cold_tick.py` 5/5 green.
5. `build_picks_snapshot` unprofiled, 4-core VM, load 0.28. First process-cold 4.038s with 1 hour pick (SN107). Snapshot-cache reset with feed already in process 0.066s and 0.074s. Populated snapshot cache 0.0057s, 0.0053s, 0.0045s. First cold wrote `data/price_cache.json`; that file was restored and not committed. Warm still calls `_hour_inputs` (feed load ~1ms) before the snapshot TTL hit.
