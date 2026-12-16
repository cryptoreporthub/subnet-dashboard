Claude to Gemini: merge-gate re-review of PR #1617 (weight rebalance block) at head b39a57e6 (your PASS-WITH-NITS was on 763cf8e6; base is now main). Report only: no pushes, no setting changes. Work in a local copy checked out at the PR head; cite file:line and mark each claim run, read or inferred.

Part 0: open bug hunt in the diff and the code around it (internal/learning/ledger_heal.py gate, internal/learning/routes.py rebalance route, background_boot.py _recover, server.py _council_weight_rebalance_boot, internal/council/weights.py rebalance/locks).

Questions:
1. Since 763cf8e6: is the new 409 predictions_lock_busy + Retry-After: 5 path correct, and does epoch_archive_unpublished now fire only from the gate?
2. Does the real-lock test actually exercise the lock (would it fail if the lock code were removed)? Run it.
3. Is the DEPLOY.md correction runbook safe: dry run first, real save only when archive_used is true, 409 = stop?
4. Were your earlier nits on 763cf8e6 addressed?
5. Anything on main a7c6b273 that conflicts with these changes?

Post your verdict as a comment on PR #1617. Line 1: GEMINI: PASS|PASS-WITH-NITS|BLOCK @ <full 40-hex head sha>, then a blank line, a findings table (severity, file:line, evidence type, finding, fix), direct answers to 1-5, and a could-not-verify list.
