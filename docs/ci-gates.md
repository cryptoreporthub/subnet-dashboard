# CI gates (consolidated)

## Required check on `main`

Branch protection requires **`smoke`** from [`.github/workflows/ci-smoke.yml`](../.github/workflows/ci-smoke.yml).

That single job runs (see the workflow for the live list — do not restate pytest modules here):

1. Static foundation guards (FastAPI/uvicorn, Procfile, no second server)
2. `py_compile server.py`
3. Restless OpenAPI sync check
4. The pinned pytest module list in `ci-smoke.yml` (or `scripts/ci_smoke_pytest.sh` once that owns the list) with `DISABLE_BACKGROUND_SCANS=1`
5. Homepage hydration smoke
6. `bandit` (high severity)
7. Lint report (black/flake8, **non-blocking**)

## Removed (2026-07-24)

| Old workflow | Why removed |
|--------------|-------------|
| `ci-check.yml` | Duplicated contract tests under a second workflow name |
| `phase-k.yml` | Eight gates with overlap (duplicate health/subnets), non-blocking lint theater, GATE 7/8 no-ops |

## `main` deploy path

[`.github/workflows/fly.yml`](../.github/workflows/fly.yml) deploys only via **`workflow_dispatch`**. Push-to-main deploy and the `fly-deploy` label path are retired (post 2026-08-19 incident; label path retired 2026-10-18). Deploy Guard (static guards + contract) runs as part of that dispatch workflow — not on every push. Enforced by `tests/test_fly_telegram_worker_config.py::test_fly_yml_dispatch_only_not_push`.

## If you rename the required job

GitHub → Settings → Branches → `main` → Require status checks → set **`smoke`** (job name, not workflow file name).
