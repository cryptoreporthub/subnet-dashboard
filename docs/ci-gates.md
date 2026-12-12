# CI gates (consolidated)

## Required check on `main`

Branch protection requires **`smoke`** from [`.github/workflows/ci-smoke.yml`](../.github/workflows/ci-smoke.yml).

That single job’s steps live in the workflow (do not restate pytest modules here).
At a high level: static foundation guards, `py_compile`, OpenAPI sync, the pinned
pytest list, homepage hydration, bandit, non-blocking lint, and the remaining
runtime health curls — see `.github/workflows/ci-smoke.yml` for the live order.

## Removed (2026-07-24)

| Old workflow | Why removed |
|--------------|-------------|
| `ci-check.yml` | Duplicated contract tests under a second workflow name |
| `phase-k.yml` | Eight gates with overlap (duplicate health/subnets), non-blocking lint theater, GATE 7/8 no-ops |

## `main` deploy path

[`.github/workflows/fly.yml`](../.github/workflows/fly.yml) deploys only via **`workflow_dispatch`**. Push-to-main deploy and the `fly-deploy` label path are retired (post 2026-08-19 incident; label path retired 2026-10-18). Deploy Guard (static guards + contract) runs as part of that dispatch workflow — not on every push. Enforced in ci-smoke by `tests/test_ci_gates_doc_truth.py::test_fly_yml_is_still_dispatch_only`; the fuller Deploy Guard check is `tests/test_fly_telegram_worker_config.py::test_fly_yml_dispatch_only_not_push` (runs inside `fly.yml`).

## If you rename the required job

GitHub → Settings → Branches → `main` → Require status checks → set **`smoke`** (job name, not workflow file name).
