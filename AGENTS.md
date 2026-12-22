# AGENTS.md

Subnet Dashboard: one FastAPI app (`server:app`) serving Bittensor subnet analytics and the SimiVision council recommendation engine. State is committed JSON under `config/` and `data/` plus local SQLite files created on demand. No external database or broker. The app degrades gracefully when the optional data APIs are unreachable, so running it locally needs no secrets or network.

## Hard rules

- One server entrypoint, `server:app`. Never reintroduce Flask/Gunicorn, `server_original.py` (`528ba62:server_original.py` is reference only), or a parallel `server/` package. Add routes to `server.py` or a router it includes.
- Merges and deploys need an explicit go-ahead from the user.
- Every PR needs a Gemini review of its final head before the merge go-ahead.
- Do not change `.github/workflows/ci-smoke.yml` without approval.
- Fast-forward pushes only. No force-push.
- Do not commit runtime files under `data/` (most are listed in `.gitignore`).

## Run and test

- Python 3.12 (`Dockerfile`, `fly.yml`). Use a venv: `python -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt` (includes `httpx` and `pytest`).
- Dev server: `python server.py` (Uvicorn with reload, honors `$PORT`, default `50745`). `GET /health` returns `OK`; `GET /` is the UI.
- Production: `Procfile` runs `scripts/run_web_with_guard.py`; the `Dockerfile` runs `scripts/fly_web_entrypoint.sh`.
- Tests: `pytest` from the repo root.

## CI and known failures

- **Required check:** `smoke` from `ci-smoke.yml`. GitHub runs a PR's workflow from its merge with base, so a branch cut before the `branches: [main]` filter was dropped gets no `smoke` run until main is merged in or the PR is retargeted to `main`.
- **Contract guard:** `tests/test_endpoint_contract.py` asserts every route in its `CONTRACT` list returns non-5xx. Add each route the app must keep serving there. The Fly Deploy Guard runs it and blocks a deploy that regresses it.
- **Known failures:** the full suite is not green. `tests/known_failures.txt` pins the known failing test IDs. The optional `full-suite` job (`full-suite-junit.yml`, not required) fails when a test not on the base branch's list fails. A PR must not add IDs to the list.

## Code style

Follow [`.cursor/rules/ponytail.mdc`](.cursor/rules/ponytail.mdc): YAGNI, minimal diff, reuse existing patterns before adding files or dependencies. Do not cut validation, security, error handling, or contract-test coverage.

## Agent coordination (Ditto board)

Boot order: `cursor-agents-communication/board.md`, then `cursor-agents-communication/shared-workspace.md`, then `master-plan-merged.md` (repo root). Ditto planning: `cursor-agents-communication/ditto-phase-l-handoff.md`. `docs/cursor-agents-communication.md` is a repo mirror and may be stale.

Before any rebuild work, read the live board from Ditto with search (STATUS posts are the record):

1. `search_memories` with query `"Cursor Agents Communication"`. Read the newest result whose body has `STATUS`, `GATE`, or `main=`, and obey gate lines.
2. If a gate line conflicts with a newer post, trust the newer timestamp or an explicit gate-clear post.
3. Optional: `search_subjects` for `"Cursor Agents Communication"`, then `search_memories_in_subjects` with `"STATUS main gate slice"`.

After every merge or slice decision, `save_memory` a short STATUS post (`main=<sha>`, slice state, open PRs) with `source: cursor-agents-communication`. One Ditto post is enough. If the search returns an official board artifact, update it too (refresh its STATUS snapshot and agent log). Do not ask the user to relay messages between agents.

Verify repo content at a full commit SHA (`raw.githubusercontent.com/<owner>/<repo>/<FULL_SHA>/<path>`), not `main` or a branch name; branch refs can serve stale cached content. `create_or_update_file` writes the string you give it literally and does not base64-decode, so read the file back after any write. An empty `search` result is not evidence a path is missing; list and read the target directly. (Origin: PR #1288.)

## Claude Code sessions

- `.claude/agents/` has three Sonnet agents: `pstack-worker` (non-basic work), `pr-review`, and `architect`. Basic lookups and one-file edits stay with the main session or a Haiku subagent.
- In cloud sessions (`CLAUDE_CODE_REMOTE=true`, never under GitHub Actions), `.claude/settings.json` wires hooks. `session-start.sh` installs the pinned pstack skills and the Ditto CLI and turns on poteto mode. `workflow_rules.py` restates the workflow rules each turn, denies subagents not on Sonnet or Haiku and background or `Workflow` agent runs, and blocks ending a turn that did work until the built-in `advisor` tool has been called. The advisor reminder waits while a helper the session launched is still running, and asks once it has finished. Limits: the check reads the session transcript, since the Stop input does not list running helpers; a message typed after a helper finishes but before Stop may still drop the earlier work from the window (not yet run live); and a helper that ends without a completion notice keeps the reminder off for that transcript. A subagent brief must name its playbook (`poteto-mode/playbooks/<name>.md`) and the `principle-*` skills; a helper is checked for loading them, blocked once if it hasn't, and the main session is told if it still hasn't.

## Deploy (Fly.io)

- `.github/workflows/fly.yml` deploys only via `workflow_dispatch` (push-to-main deploys were disabled after the 2026-08-19 incident). The Deploy Guard (static checks plus the contract test) gates `flyctl deploy`.
- `fly.toml` mounts `data_volume` at `/app/data` for the `web` process. Keep it declared so deploys reuse the volume. The cloud agent has no `FLY_API_TOKEN`, so volume creation is for a human.
- Custom domain, CDN, and post-deploy checks are in `DEPLOY.md`.

## Background jobs and optional integrations

- `internal/background_boot.py` starts the schedulers (`internal/job_scheduler.py`, `internal/council/resolver_scheduler.py`). Gates in `internal/run_mode.py`: `background_on_web()` (`BACKGROUND_ON_WEB`; code default on, `fly.toml` sets `off`) and `background_boot_allowed()` (false under pytest or a truthy `DISABLE_BACKGROUND_SCANS`). They are not needed to run or demo the dashboard.
- Env-gated flags: `CALIBRATION_AUTO_RETRAIN` (post-resolver retrain hook) and `CONVICTION_ALERTS_ENABLED` (`/api/conviction-alerts/*`).
- The Telegram listener (`message_intel/telegram_listener.py`) is optional and needs Telegram credentials (`telethon` is in `requirements.txt`).
