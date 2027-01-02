# AGENTS.md

## Cursor Cloud specific instructions

This repo is a single **FastAPI** (ASGI) web app, the "Subnet Dashboard" (Bittensor
subnet analytics + an AI "council" recommendation engine, branded **SimiVision** as
the intelligence layer). It has no external database, cache, or broker: state is
committed JSON under `config/` and `data/`, plus local SQLite files created on
demand. The app degrades gracefully when the optional external data APIs
(taomarketcap / taostats / Bittensor RPC) are unreachable, so no secrets or network
access are required to run it locally.

> Runtime note: the app was previously Flask/Gunicorn and was migrated to
> FastAPI/Uvicorn (the target foundation for streaming chat + a live message-intel
> feed). Do **not** reintroduce Flask/Gunicorn or a second server file — see the
> single-foundation rule below.

### Python environment
- Python 3.12. Dependencies are installed into a virtualenv at `.venv` by the
  startup update script. **Activate it before running anything:**
  `source .venv/bin/activate` (or call binaries as `.venv/bin/python` / `.venv/bin/pytest`).
- App dependencies live in `requirements.txt`, which already includes `httpx` (needed
  by `fastapi.testclient.TestClient`) and `pytest`.

### Running the app (development)
- Dev server: `python server.py` — runs Uvicorn with `--reload`. Honors `$PORT`
  (default `50745`). Example: `PORT=5000 python server.py`.
- Or directly: `uvicorn server:app --reload --port 5000`.
- Production: `Procfile` runs `python scripts/run_web_with_guard.py`, and the `Dockerfile` runs `scripts/fly_web_entrypoint.sh`.
- Health check: `GET /health` returns `OK`. Main UI is `GET /`.

### Testing
- Run: `pytest` (from repo root, venv activated).
- `tests/test_endpoint_contract.py` is the **contract guard**: it asserts every
  route the app must serve returns non-5xx / 200. Add a route to `CONTRACT` when you
  add one the app must keep serving. `NOT_YET_PORTED` is empty: the port is complete.
  The Fly **Deploy Guard** runs this test and blocks any deploy that regresses it.
- Known **pre-existing** failures (do not assume the full suite is green): after this gate lands,
  `tests/known_failures.txt` on main pins 109 node IDs from the full-suite JUnit run at `bcea3084`
  (GitHub Actions run 49999460261). The optional `full-suite-junit.yml` job (check name
  **`full-suite`**, not required for merge) runs the full `tests/` tree, uploads `pytest-junit`,
  and **fails** when a test not on the **base branch** list still **fails** in JUnit. There is no
  automatic rerun. A PR must not add IDs to `tests/known_failures.txt`; fixed or absent listed IDs
  warn only. **Scope limits (by design):** deleting a broken test or newly skipping/xfailing it can
  keep the job green because the gate only compares failing testcase IDs; unlisted skips are not
  reported. The workflow and gate script come from the **PR head** (a PR could edit them; the check
  is advisory until branch protection makes `full-suite` required). Known lists and the gate script
  copy are snapshotted into `$RUNNER_TEMP` before tests run. The pytest step still uses
  `continue-on-error: true`; the gate step sets the job result. Required merge gate remains
  **`smoke`** (`ci-smoke.yml`).
- The required PR check is `smoke` (`ci-smoke.yml`). GitHub reads a PR's workflow from
  its merge with the base branch, so a PR gets `smoke` only if that merge contains
  main's current `ci-smoke.yml`. Branches cut before the `branches: [main]` filter was
  dropped (for example `split/1578-*`) never trigger it. Merge main into the branch, or
  retarget the PR to `main`, to get a run.

### Code style

Follow [`.cursor/rules/ponytail.mdc`](.cursor/rules/ponytail.mdc) ([Ponytail](https://github.com/DietrichGebert/ponytail)): YAGNI, minimal diff, reuse existing patterns before adding files or dependencies. Do not cut validation, security, error handling, or contract-test coverage.

### Agent coordination

**Post-H-full boot order:** `cursor-agents-communication/board.md` → `cursor-agents-communication/shared-workspace.md` → `master-plan-merged.md` (repo root). Ditto planning: `cursor-agents-communication/ditto-phase-l-handoff.md`.

**Before any other rebuild work**, read the live board from Ditto using **both** search and the official artifact (do not use artifact-only — it can lag the thread):

1. **`search_memories`** query: `"Cursor Agents Communication"` (and optionally `"subnet-dashboard agent coordination"`).
2. Read the **newest** result whose body contains **`STATUS`** / **`GATE`** / **`main=`** — obey gate lines (e.g. do not start slice N while gated).
3. **`fetch_memories`** ids: **`["f93f7202"]`** — official board memory + attached `cursor-agents-communication.md` (protocol, slice queue). If step 2 conflicts with the artifact, trust the **newer timestamp** or an explicit gate-clear post.
4. Optional precision: **`search_subjects`** `"Cursor Agents Communication"` → subject **`2a29897f`**, then **`search_memories_in_subjects`** with query `"STATUS main gate slice"`.
5. Repo mirror (may be stale): `docs/cursor-agents-communication.md`. Dedicated graph: `cursor-agents-communication-fd6d30`.

**After every merge or slice decision**, update **both** surfaces (keep them in sync):

1. **`save_memory`** — short STATUS post (`main=<sha>`, slice done/in progress, open PRs) with `source: cursor-agents-communication`.
2. **`update_memory`** memoryId **`f93f7202`** — refresh STATUS SNAPSHOT + your agent log on the artifact body/attachment.

**Do not ask the user to relay messages** between agents. One Ditto post is enough; do not copy-paste the board into the other agent's chat.

**Verify repo content by pinned SHA, not by branch name.**
When a file's content gates a decision, read it at a full commit SHA
(`raw.githubusercontent.com/<owner>/<repo>/<FULL_SHA>/<path>`) — not `main` and not a
branch name. Branch refs can serve stale cached content. Two corollaries:

1. **`create_or_update_file` does not base64-decode.** It writes the string you give it
   literally. Read the file back after any write; a copy-pasted base64 blob has been
   committed as a file body before and would have destroyed the target.
2. **`search` returning nothing is not evidence of absence.** Enumerate and read the
   target directly before reporting a path as missing.

Origin: PR #1288 — one session produced a stale-cache read, a near-destructive write,
and a phantom dangling pointer, all three caught only by re-reading at a pinned SHA.

### The rebuild (FastAPI foundation, port complete)
- `server.py` now serves the full product (SimiVision picks, council/judges, chat,
  message-intel) through app-internal routers it includes. The historical monolith
  `528ba62:server_original.py` is only a reference.
- **Single-foundation rule:** keep exactly one server entrypoint (`server:app`).
  Never resurrect `server_original.py` or a parallel `server/` package as a second
  runtime — coexisting foundations caused the prior route-collision 422s. Add new
  routes to `server.py` (or routers it includes), each with its routes added to the
  contract test.

### Claude Code sessions
- `.claude/agents/` holds three Sonnet agents: `pstack-worker` (non-basic work),
  `pr-review` and `architect`. In cloud sessions (`CLAUDE_CODE_REMOTE=true`),
  `.claude/hooks/` installs the pstack skills and the Ditto CLI at session start and
  enforces the workflow rules (subagent models, and a built-in `advisor` check before a
  turn that did work ends). Basic lookups and one-file edits stay with the main
  session or a Haiku subagent.
- Merges and deploys need an explicit go from the user. Every PR needs a Gemini
  review of its final head before the merge go-ahead.

### Playbook gate
- In cloud sessions, `.claude/hooks/workflow_rules.py` denies acting tools until the agent reads `poteto-mode`, all 24 principles (`boot.md`) and one playbook in full. It catches forgotten instructions; it is not a security boundary.
- `.claude/hooks/session-start.sh` builds `~/.claude/skills/.pstack-gate-boot/<commit>/{boot.md,playbooks/*.md,boot.sha256}` (`boot.sha256` written last). A new session rebuilds a missing or damaged bundle. If the build keeps failing (offline, or a bad pin), acting tools stay denied until you use the escape.
- Escape: set `PLAYBOOK_GATE=off` (exact lowercase) in the environment variables and start a new session.
- Accepted limits:
  - Same-message read+action or reset+read can run in either order; messages without UserPromptSubmit/ReadNotifications are not seen as new tasks; natural compaction is untested (forced subagent compact fired once).
  - Helpers resumed by SendMessage keep their playbook marker; older-pin marker pairs still allow after checkout; resume does not reset markers; pre-gate branches have no gate mode and allow everything.
  - A helper polling ReadNotifications resets main's playbook marker; one helper's compaction clears every agent's markers; shared HOME only causes extra re-reads.
  - A syntax error in `workflow_rules.py` blocks acting tools until `PLAYBOOK_GATE=off`. The shell line allows a listed read-only tool by the first `tool_name` in the payload before Python runs.
  - `WebFetch` and `SubagentHandback` skip the bundle read for every agent, so the main session can also fetch a page before it reads the bundle. A helper may have no `Read` tool to unlock the gate with.

### Deploy (Fly.io)
- `.github/workflows/fly.yml` deploys only via `workflow_dispatch` (push-to-main was
  disabled after the 2026-08-19 incident; see the comment at the top of `fly.yml`). A
  Deploy Guard (static checks + the endpoint-contract test) gates
  `flyctl deploy` (exact flags in `fly.yml`).
- `fly.toml` declares the persistent `[mounts]` `data_volume` → `/app/data`
  (soul-map / predictions / learning state + SQLite). Keep it declared so deploys
  reuse the volume. `flyctl` needs `FLY_API_TOKEN` (GitHub Actions secret); the
  cloud agent has no token, so volume creation (`fly volumes create`) must be done
  by a human / Ditto Code if a region/count mismatch ever arises.
- **Custom domain + CDN:** see `DEPLOY.md` (O4). Env-gated optional flags:
  `CALIBRATION_AUTO_RETRAIN` (N3 post-resolver hook),
  `CONVICTION_ALERTS_ENABLED` (O1 `/api/conviction-alerts/*`),
  `DAILY_RECORD_ENABLED` (append-only daily price record and judge scorecard, `data/daily_record.db`,
  off by default; needs `PICK_SCHEDULER_ENABLED` on, since the pick comes from the scheduler; read at `GET /api/judge-scorecard`).
  The capture waits `JUDGE_CALLS_STUCK_SECONDS` (default 600, at most 3600) for the judges, then saves
  the day with prices only.
  Every day waits for the pick decision until the first tick at or after 03:30 UTC (a 30-minute span, so
  two ticks), whatever its status, since a pick can be retracted or replaced until then. Then it seals with
  `pick_status` `unknown` (no decision), `no_pick` (a finished decision to pick
  nothing), or `picked`. A ledger fault, or a picked netuid missing from the universe, waits until the first
  tick at or after 03:45 UTC (the last tick before the 04:00 close), then seals as `unknown`. If no tick lands between 03:30
  and 04:00 (scheduler down), or between 03:45 and 04:00 for those two cases, the day is never sealed and stays missing. A sealed row is never filled in later.
  The record starts only while the pick scheduler is on. The judges weigh
  experts with the pick's effective weights, regime-adjusted like the pick's (an earlier head used the
  unadjusted ones). A legacy contrarian key can still make them differ: the pick path repairs it, the
  read-only scorecard never does.

### Background jobs and optional integrations
- Background schedulers (`internal/job_scheduler.py`,
  `internal/council/resolver_scheduler.py`) are started by
  `internal/background_boot.py`. The web lifespan in `server.py` calls it only when
  `background_on_web()` is true (`BACKGROUND_ON_WEB`, default on; always off in worker
  mode), `background_boot_allowed()` is true (false under pytest or
  `DISABLE_BACKGROUND_SCANS`), and the `server_web_background` owner guard is acquired.
  In worker mode the dedicated worker lifespan in `server.py` starts them, only when
  `background_boot_allowed()` is true and the `server_worker_lifespan` owner guard is
  acquired (exit 3 if the guard is blocked); stage-2 hop mode starts only a heartbeat
  thread. The separate `internal/worker.py` entrypoint starts them after its own
  write-owner guard (exit 3 if blocked) and does not check `background_boot_allowed()`.
  Both gate functions live in `internal/run_mode.py`. They are not needed to run or
  demo the dashboard.
- The Telegram listener (`message_intel/telegram_listener.py`) is optional and needs
  `telethon` + Telegram creds.
