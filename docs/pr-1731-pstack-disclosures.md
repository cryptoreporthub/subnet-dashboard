# PR #1731 pstack disclosures

Head this file was written against: `c0d83e42` plus this docs commit.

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
