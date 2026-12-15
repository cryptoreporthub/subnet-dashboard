# Deployment Notes

## Fly.io (production)

App: `subnet-dashboard` · region: `sjc` (data_volume lives here) · machine: `shared-cpu-2x` / 1GB

### Deploy

Preferred: [Actions → Fly Deploy → Run workflow](https://github.com/cryptoreporthub/subnet-dashboard/actions/workflows/fly.yml) (`workflow_dispatch`; not push-to-main). Same-repo PRs can also deploy when the repo owner (`cryptoreporthub`) applies the exact label `fly-deploy` (GitHub MCP can label; it cannot `workflow_dispatch`). Other labels no-op. That workflow **must** scale `web=1 worker=0` after deploy and fail if a dedicated worker machine remains.

Manual v1 deploy — `worker=0` is **required**, not optional. Removing `worker` from `fly.toml` does not delete a leftover Fly worker process group:

```bash
if ! GIT_STATUS="$(git status --porcelain --untracked-files=all)"; then
  echo "ABORT: unable to inspect checkout status"
  exit 1
fi
if [ -n "$GIT_STATUS" ]; then
  echo "ABORT: checkout must be clean at the intended HEAD before building"
  exit 1
fi
if ! GIT_SHA="$(git rev-parse HEAD)"; then
  echo "ABORT: unable to resolve checkout HEAD"
  exit 1
fi
if ! git rev-parse --verify "${GIT_SHA}^{commit}" >/dev/null; then
  echo "ABORT: checkout HEAD is not a valid commit"
  exit 1
fi
if ! flyctl deploy --app subnet-dashboard --config fly.toml --remote-only --regions sjc --ha=false \
  --build-arg "GIT_SHA=${GIT_SHA}"; then
  echo "ABORT: Fly deploy failed; no scale mutation attempted"
  exit 1
fi
if ! flyctl scale count web=1 --app subnet-dashboard --yes; then
  echo "ABORT: web scale failed; worker scale not attempted"
  exit 1
fi
if ! flyctl scale count worker=0 --app subnet-dashboard --yes; then
  echo "ABORT: worker scale failed"
  exit 1
fi
flyctl machines list -a subnet-dashboard   # expect one started web machine, zero worker
curl -fsS https://subnet-dashboard.fly.dev/version | EXPECTED_SHA="$GIT_SHA" python3 -c '
import json, os, sys
payload = json.load(sys.stdin)
expected = os.environ["EXPECTED_SHA"]
assert payload["version"] == expected, (payload, expected)
print(f"version verified: {expected}")
'
```

If CI fails with `insufficient resources to create new machine with existing volume`, prod has **zero machines** (TLS error in browser). The deploy workflow only runs `fly_volume_recover.sh` after repeated deploy failures — not before every deploy.

Recovery (manual or re-run workflow):

The recovery script aborts if any machine exists or if duplicate unattached
`data_volume` copies are found. Set `FLY_VOLUME_RECOVER_CONFIRM=destroy` only
after reviewing the machine and volume lists; that explicit confirmation
authorizes both machine destruction and duplicate-volume deletion.

```bash
if ! GIT_STATUS="$(git status --porcelain --untracked-files=all)"; then
  echo "ABORT: unable to inspect checkout status"
  exit 1
fi
if [ -n "$GIT_STATUS" ]; then
  echo "ABORT: checkout must be clean at the intended HEAD before building"
  exit 1
fi
if ! GIT_SHA="$(git rev-parse HEAD)"; then
  echo "ABORT: unable to resolve checkout HEAD"
  exit 1
fi
if ! git rev-parse --verify "${GIT_SHA}^{commit}" >/dev/null; then
  echo "ABORT: checkout HEAD is not a valid commit"
  exit 1
fi
if ! MACHINE_JSON="$(flyctl machines list -a subnet-dashboard --json)"; then
  echo "ABORT: unable to inspect Fly machines; no recovery mutation attempted"
  exit 1
fi
if ! MACHINE_COUNT="$(printf '%s' "$MACHINE_JSON" | python3 -c '
import json, sys
machines = json.load(sys.stdin)
print(len(machines))
')"; then
  echo "ABORT: unable to parse Fly machine state; no recovery mutation attempted"
  exit 1
fi
if [ "$MACHINE_COUNT" -ne 0 ]; then
  echo "ABORT: expected zero Fly machines before volume recovery; no recovery mutation attempted"
  exit 1
fi
if ! flyctl volumes list -a subnet-dashboard; then
  echo "ABORT: unable to inspect Fly volumes; no recovery mutation attempted"
  exit 1
fi
if ! ./scripts/fly_volume_recover.sh; then
  echo "ABORT: volume recovery failed; deploy not attempted"
  exit 1
fi
if ! flyctl deploy --app subnet-dashboard --regions sjc --remote-only --ha=false \
  --build-arg "GIT_SHA=${GIT_SHA}"; then
  echo "ABORT: Fly recovery deploy failed"
  exit 1
fi
curl -fsS https://subnet-dashboard.fly.dev/health  # OK
curl -fsS https://subnet-dashboard.fly.dev/version | EXPECTED_SHA="$GIT_SHA" python3 -c '
import json, os, sys
payload = json.load(sys.stdin)
expected = os.environ["EXPECTED_SHA"]
assert payload["version"] == expected, (payload, expected)
print(f"version verified: {expected}")
'
```

Or: [Actions → Fly Deploy → Run workflow](https://github.com/cryptoreporthub/subnet-dashboard/actions/workflows/fly.yml) (after merging deploy-fix PR).

Deploys are manual (`workflow_dispatch`) or owner-gated via the `fly-deploy`
label; a `main` push does not deploy automatically.

**Council weight check after deploy.** Right after deploy, run `POST /api/learning/rebalance-weights?dry_run=true` on prod. The route runs only where the resolver runs (worker mode, or web with `BACKGROUND_ON_WEB` on). If `WRITE_API_TOKEN` is set on the host, send it as `Authorization: Bearer <token>` (or `X-Write-Api-Token`); never paste the value into a ticket. Run the same POST without `dry_run` only if `data.archive_used` is `true`. Branch on the response body `detail`, not the status code alone. A 409 `epoch_archive_unpublished` means an epoch receipt is still unpublished: stop and do not force the save. A 503 `predictions_lock_busy` means lock contention: wait for the `Retry-After` seconds and retry the same POST. A 503 `prediction resolver runs on background worker only (BACKGROUND_ON_WEB=off)` means you called a non-worker host.

### Image context and fresh volumes

The Docker build context intentionally excludes local-only inputs: `.env` and
`.env.*`, `*.db`/`*.db-*`, `*.session`, `config/registry.json`,
`config/watchlist.json`, and the entire `data/` runtime tree. The image contains
tracked application code and static `config/*.json` files only.

No excluded file is a required image seed:

- `data/` is the persistent Fly volume at `/app/data`; its JSON/SQLite state is
  created lazily by the application and workers.
- `config/registry.json` is an emergency local fallback; missing or empty
  registry data makes `/api/registry` and `/api/subnet/{id}` fall back to the
  live subnet feed.
- `config/watchlist.json` is a legacy ignored path; the active watchlist is
  `data/watchlist.json` and missing state normalizes to an empty watchlist.
- Database files and Telegram `.session` files are runtime state or secrets,
  supplied on the volume or through Fly secrets when those optional features are
  enabled.

The endpoint-contract test runs without these ignored files, providing the
fresh-volume startup check. Do not re-include local state to make an image
build pass; seed the Fly volume or configure the external feed/secret instead.

### Post-deploy verification

| Endpoint | Expected |
|----------|----------|
| `GET /health` | `OK` |
| `GET /version` | 200 JSON `{"version":"<full git sha>","sentry_release":"…","python":"…"}` — compare `version` to the full expected SHA from `git rev-parse HEAD` |
| `GET /api/subnet-integrations` | 200, four primary rows + `connected_count` |
| `GET /api/data-freshness` | 200, `stale` + `effective_source` fields |
| `GET /api/ops/readiness` | 200, `ready`, `issues`, resolver + feed probes |
| `GET /api/calibration/status` | 200, weights + thresholds (`weights` may be `null` on a concurrent load conflict) |
| `GET /api/conviction-alerts/status` | 200, `enabled: true` (after Phase P) |
| `GET /api/signal-hub/status` | 200 |

**Skipped postmortems:** a corrupt judge file is never overwritten, renamed, quarantined, or repaired in-process. Spot it via `ERROR ... postmortem skipped`, a `postmortem_skipped` learning-trail event, or the top-level `unavailable` key on `/api/postmortems*`. Repair `data/postmortems/<judge>.json` by hand on the volume. A `PostmortemLockTimeout` drops that judge's postmortem, logs ERROR, and emits `postmortem_skipped`. It is not retried once `predictions.json` is saved (`resolve_due_predictions` only processes pending rows). Only a crash before that save is recovered.

Id-less open judge positions are warned about at resolver start (`resolver._warn_idless_open_positions`) and deliberately left open under the Option I design; cleanup of those positions is a tracked follow-up.

### Persistent data

Runtime state lives on the Fly volume `data_volume` → `/app/data` (`soul_map.json`, predictions, SQLite). **Do not** create a second volume without human `flyctl` access.

**Single-writer step 1 (owner lock):** Fly attaches a volume to **one machine at a time**. Do not scale a dedicated `worker` process group above **one** machine with the same volume role — the second VM cannot share the lock safely. When `FLY_MACHINE_ID` is set (Fly Machines), the volume marker **must** include matching `exclusive_machine_id`; legacy markers without that field are **not valid** (fail-closed with `marker_mismatch:exclusive_machine_id_missing`) — there is **no auto-migration** that would let a second machine claim the volume.

**One-time operator step (legacy markers):** Before first owner-guard deploy on an existing volume, SSH to the machine that will own writes and stamp `.data_volume_marker.json` with `"exclusive_machine_id": "<FLY_MACHINE_ID>"` matching that machine (keep existing `volume_id`, `pinned_volume_id`, and `app_name`). New bootstraps stamp this field automatically when `FLY_MACHINE_ID` is present.

**Known limit (deferred):** `DATA_VOLUME_ID` proves env ↔ marker pin agreement only; it does **not** prove two Fly machines are not each attached to different physical copies of a volume with the same pin. Cross-VM attach mistakes remain an operator/process constraint (single writer machine, one volume attachment). Stronger identity would need a Fly API or out-of-band proof — not in step 1.

**Before enabling owner-guard deploy:** set Fly secret `DATA_VOLUME_ID` to the `vol_…` id from `flyctl volumes list -a subnet-dashboard` (read-only). The app refuses prod-like bootstrap without it (`volume_pin_missing`; worker logs `volume_pin_missing: set DATA_VOLUME_ID (see DEPLOY.md)` before exit code 3). Do **not** commit the id in `fly.toml` unless Joshua explicitly approves a pinned env line — secret-only is merge-safe.

---

### Automated check

```bash
./scripts/verify_prod.sh
# or: APP_BASE_URL=https://subnet-dashboard.fly.dev ./scripts/verify_prod.sh
```

### Production looks thin (troubleshooting)

Symptom: homepage feels empty, trust banner shows STALE, or daily pick is HOLD with no published LONG.

**This is often honest product state, not a deploy failure.** Check one endpoint:

```bash
curl -fsS https://subnet-dashboard.fly.dev/api/ops/readiness | python3 -m json.tool
```

| Signal | Healthy | Thin but honest | Ops action |
|--------|---------|-----------------|------------|
| `learning.graded` | > 0 | 0 | Volume missing — confirm Fly `data_volume` mount at `/app/data` |
| `resolver.running` | true | false | Resolver should boot in `server.py` lifespan; check `GET /api/predictions/resolver` |
| `subnet_feed.effective_source` | blockmachine or taomarketcap | registry | Wait for blockmachine sync (~5 min) or TMC cache; machine needs 1GB (`fly.toml`) |
| `daily_pick.action` | LONG + published | HOLD + candidate | Audit gate blocked pick — not a feed outage |
| `taostats.configured` | true | false | `flyctl secrets set TAOSTATS_API_KEY=...` (investigation + richer names) |

`/api/data-freshness` reports the **blockmachine cache file** (`data/live_subnets.json`). `/api/ops/readiness` also reports the **effective feed** (TMC SQLite cache + registry) so STALE badge + working subnets can coexist during warm-up.

If `GET /api/subnets` times out, the app falls back to registry after `SUBNETS_LOAD_TIMEOUT_SECONDS` (default 12). Boot also runs a background subnet-feed warmup thread (deferred `BOOT_DEFER_SECONDS`, default 45).

### Load separation (Phase A → B)

| Phase | What | Doc |
|-------|------|-----|
| **A** | One machine — fast shell, load shed, hydrate stagger (#332–#333) | troubleshooting above |
| **B v1 (now)** | One machine — **web** (HTTP only) + **inline worker** subprocess on same VM/volume | [`docs/fly-web-worker-split.md`](docs/fly-web-worker-split.md) |

`scripts/fly_web_entrypoint.sh` starts `python -m internal.worker` in the background (nice +10), then `exec uvicorn`. Web has `BACKGROUND_ON_WEB=off`; worker runs pump/resolver/whale warm (`WORKER_HEAVY=essential`).

**VM:** `1gb` on `shared-cpu-2x` — web + inline essential worker on one machine (2026-09-24 soak: ~330 MB RSS peak on `26e7dec2`; prior 4GB performance was leak-era over-provision).

**Do not** add a separate `worker` Fly process group to `fly.toml` or `fly scale count worker=1` without a volume strategy — a second machine steals HTTP with no shared volume. `fly.toml` v1 lists only `web`; dedicated worker lives in `fly.worker-v2.toml`. After every v1 deploy, `flyctl scale count worker=0` is required (GHA Fly Deploy does this, then fails the job if a worker machine remains).

Verify after deploy:

```bash
curl -s https://subnet-dashboard.fly.dev/api/ops/readiness | jq '{worker_mode, worker_peer, resolver}'
# expect: worker_mode "split", worker_peer.alive true, resolver.running true
```

### Worker split v2 (opt-in only — not default)

**Prod canon is v1** (`fly.toml`: one machine, volume + inline worker). split_v2 was enabled on prod and left volume APIs behind a broken web→worker private hop — hero, Telegram, mindmap, and learning degraded for extended periods. **Do not** set `FORCE_WORKER_SPLIT_V2` in CI.

**Rollback to v1 (preferred):**

```bash
chmod +x scripts/fly_disable_worker_v2.sh
./scripts/fly_disable_worker_v2.sh
# or: GitHub Actions → Disable Worker Split v2 (confirm=disable)
```

Unset the secret (`fly secrets unset WORKER_SPLIT_V2`) — setting `=off` is not enough; the guard keys off secret **presence**.

**v2 web proxy (only when intentionally enabled):** When the `WORKER_SPLIT_V2` secret exists, the web machine has no volume. Volume-backed APIs proxy to the worker via Fly private networking.

**One-command enable** (human, requires `flyctl auth`):

```bash
chmod +x scripts/fly_enable_worker_v2.sh
./scripts/fly_enable_worker_v2.sh
```

Manual steps (same as script):

```bash
# 1. Scale worker process group (after deploy with fly.worker-v2.toml, not fly.toml)
fly scale count web=1 worker=1 --app subnet-dashboard

# 2. Enable v2 (disables inline worker on web)
fly secrets set WORKER_SPLIT_V2=on --app subnet-dashboard

# Rollback: prefer scripts/fly_disable_worker_v2.sh
fly scale count worker=0 --app subnet-dashboard
fly secrets unset WORKER_SPLIT_V2 --app subnet-dashboard
```

See `cursor-agents-communication/fly-worker-split-v2-lock.md` and `split-v2-rollback-runbook.md`.

---

## API consumers & AI agents (Restless)

**Where documentation lives**

| Layer | Role |
|-------|------|
| **[Restless docs](https://project-4953800f.restlessdocs.com)** (primary for builders) | Public API reference for **Subnet Dashboard** (project `4953800f-2332-42a1-b76a-5f8011483cd6`, 187 endpoints). MCP, live logs, and workbench: [app.restless.ai](https://app.restless.ai) → same project. |
| **This repo** | Machine-readable contract: [`.restless/openapi.json`](.restless/openapi.json) (committed; also served at runtime from FastAPI `/openapi.json` on prod). Maintainer notes: [`.restless/README.md`](.restless/README.md). |

Do not duplicate the full API reference in `DEPLOY.md`; link Restless for humans and agents, and the OpenAPI file for codegen and CI.

**Production API base URL:** `https://subnet-dashboard.fly.dev` (same as Fly app `subnet-dashboard`). Custom domain, when live: `https://dashboard.cryptoreporthub.com` (see below).

**Request correlation:** Successful responses include `x-request-id: SDA-…`. Use that id in Restless logs when debugging a call.

**For Cursor / Claude / other MCP clients:** Connect Restless’s MCP server from the Restless project settings (not from this repo). Your agent can then search docs and inspect prod traffic without pasting HAR exports.

**Maintainers (deploy only):** `RESTLESS_KEY` must be set on Fly (`fly secrets set RESTLESS_KEY=… -a subnet-dashboard`). After adding or changing routes, refresh the spec (`npx restless update --refresh` or export from `/openapi.json`) and commit `.restless/` if it changes. Never commit `.env` or print keys in chat.

---

## Custom domain + CDN (O4 / P4)

**Recommended hostname:** `dashboard.cryptoreporthub.com` → `subnet-dashboard.fly.dev`

`ALLOWED_ORIGINS` is prewired in `fly.toml` for fly.dev + cryptoreporthub.com. After DNS propagates, run (requires `flyctl auth login`):

```bash
flyctl certs add dashboard.cryptoreporthub.com --app subnet-dashboard
```

Fly prints DNS records. At your registrar:

| Record | Target |
|--------|--------|
| `CNAME dashboard` | `subnet-dashboard.fly.dev` |

Wait until `flyctl certs show dashboard.cryptoreporthub.com` reports **Ready**, then verify:

```bash
curl -fsS https://dashboard.cryptoreporthub.com/health
curl -fsS https://dashboard.cryptoreporthub.com/version  # full-SHA deploy receipt vs expected SHA
```

Human steps — the agent cannot access your registrar or Fly account without credentials.

**Quick checklist:** `./scripts/f7-custom-domain.sh`

### CDN for static assets (recommended)

**Rate limits (before enabling Cloudflare proxy):** `ENABLE_RATE_LIMIT` keys on
`Fly-Client-IP` (`internal/rate_limit.client_ip`). Fly docs say Fly Proxy **adds** this
header on traffic through Fly
([request-headers](https://fly.io/docs/networking/request-headers/)) — treat client
forgery of ``Fly-Client-IP`` as an **assumption** until the pre-enable probe below passes.
With **Cloudflare orange-cloud (proxy) ON**, Fly still sets `Fly-Client-IP`, but to the
**proxy's** edge address — not the browser — so per-user buckets collapse unless you add
a trusted client-IP source (e.g. `CF-Connecting-IP`; follow-up only, not in #1633) or keep
an orange-cloud-off path to Fly. The app does **not** parse `X-Forwarded-For` for rate
limits (client-spoofable).

**Uvicorn launch:** production web boots via `scripts/fly_web_entrypoint.sh` →
`scripts/run_web_with_guard.py` → ``uvicorn.run(..., **UVICORN_WEB_KWARGS)`` with
``proxy_headers=False`` and ``forwarded_allow_ips=127.0.0.1`` from `internal/web_uvicorn.py`.
``proxy_headers`` must stay **off** so client ``X-Forwarded-For`` cannot rewrite the TCP
peer used by ``socket_peer_host`` (Replit #1636 P2). Do **not** set Fly env
``FORWARDED_ALLOW_IPS=*`` — the launcher pops it, but a manual override plus re-enabling
``proxy_headers`` would reopen XFF bucket splits.

**#1633 deliberate departure:** when ``Fly-Client-IP`` is missing on Fly, we do **not**
fall back to the last ``X-Forwarded-For`` hop (issue body suggestion). That hop is
client-spoofable on 6PN; we use the TCP socket peer instead (fail-closed bucket).

**Fly private network (6PN / `.internal`):** traffic between Fly apps can skip the public
edge proxy, so ``Fly-Client-IP`` may be absent and limits key on the TCP peer (see
``internal/rate_limit.client_ip``). Callers may also send a forged ``Fly-Client-IP`` on 6PN
until you run the post-deploy probe below — treat bucket integrity as **unverified** on
private callers until then. Revisit before opening 6PN access.

**Shield / limits off Fly:** when ``FLY_APP_NAME`` is unset, Shield and the rate limiter key
on the ASGI TCP peer (`socket_peer_host` / logged socket ``event["ip"]``) and **never** parse
``X-Forwarded-For``. A reverse proxy in front of the process therefore collapses clients to
that proxy's single peer address unless you set ``FLY_APP_NAME`` and terminate at Fly.

**Pre-enable probe (Fly-Client-IP overwrite):** After deploy, from **one** client host
send ~150 ``GET`` requests to a rate-limited read-only route (e.g. ``/api/registry``;
**not** exempt paths like ``/health`` or ``/version``) in a short window, each with a
**distinct forged** ``Fly-Client-IP`` header
and a fixed real identity otherwise. With default ``120/minute``, responses on the real
client key may stay **200** until the quota is exhausted; **at least one** response **after**
the configured limit (e.g. request 121+) **must** be **429** if the edge overwrites forged
``Fly-Client-IP`` to the real client. If **all** ~150 responses stay **200**, forged headers
are splitting the bucket — treat Fly header overwrite as **not** verified — roll back or
gate per [#1633](https://github.com/cryptoreporthub/subnet-dashboard/issues/1633).
Forged headers are out of scope in unit tests; this probe is production-only evidence.

Put **Cloudflare** (or similar) in front of the custom domain:

1. Add site → proxy orange-cloud ON.
2. **SSL/TLS** → Full (strict).
3. **Caching** → Cache Rules:
   - `/static/*` → Edge TTL 1 day, Browser TTL 1 hour
   - `/api/*` → Bypass cache
   - `/` → Bypass cache (HTML is dynamic)
4. **Page Rules** (legacy) or Cache Rules: never cache `POST` requests.

The app sets `Cache-Control: public, max-age=3600` on `/static/*` and 30s on `/api/registry`, `/api/summary`, `/api/stats`. CDN should **not** cache `POST` routes.

`ALLOWED_ORIGINS` is already in `fly.toml`; override only if you add more hostnames:

```bash
flyctl secrets set ALLOWED_ORIGINS="https://dashboard.cryptoreporthub.com,https://subnet-dashboard.fly.dev" --app subnet-dashboard
```

### Production flags (Phase P — on by default in fly.toml)

```bash
# N3 — auto-retrain after resolver when ≥30 new resolved rows since last retrain
flyctl secrets set CALIBRATION_AUTO_RETRAIN=on --app subnet-dashboard

# O1 — conviction-threshold alerts (uses existing AlertEngine store)
flyctl secrets set CONVICTION_ALERTS_ENABLED=on --app subnet-dashboard
```

Both default **on** in `fly.toml` after Phase P merge. Override via `flyctl secrets set` if needed.

### Conviction alert delivery (O1 / §18 A1)

Evaluation (`CONVICTION_ALERTS_ENABLED=on`) creates deduped alerts in the store. **External delivery is off by default** (`CONVICTION_ALERT_DELIVERY` unset → `off`) so CI and cold deploys stay safe.

| `CONVICTION_ALERT_DELIVERY` | Behavior |
|-----------------------------|----------|
| `off` (default) | Evaluate + persist only; no outbound calls |
| `dry_run` | Log would-be deliveries in API response (`delivery.dry_run`) |
| `webhook` | `POST` JSON to `CONVICTION_ALERT_WEBHOOK_URL` |
| `telegram` | `sendMessage` via Bot API |

Optional tuning:

| Variable | Default | Purpose |
|----------|---------|---------|
| `CONVICTION_ALERT_MIN` | `75` | Minimum confidence % to fire |
| `CONVICTION_ALERT_WEBHOOK_URL` | — | Webhook target when `delivery=webhook` |
| `TELEGRAM_BOT_TOKEN` | — | Bot token when `delivery=telegram` |
| `TELEGRAM_ALERT_CHAT_ID` | — | Chat/channel id when `delivery=telegram` |

**Human step — set Fly secrets** (replace placeholders; agent cannot guess tokens):

```bash
# Telegram
flyctl secrets set \
  CONVICTION_ALERT_DELIVERY=telegram \
  TELEGRAM_BOT_TOKEN='<your-bot-token>' \
  TELEGRAM_ALERT_CHAT_ID='<your-chat-id>' \
  --app subnet-dashboard

# Or webhook
flyctl secrets set \
  CONVICTION_ALERT_DELIVERY=webhook \
  CONVICTION_ALERT_WEBHOOK_URL='https://example.com/hooks/alerts' \
  --app subnet-dashboard
```

Redeploy is not required after `flyctl secrets set` — machines restart with new env.

#### TaoStats on-chain investigation (PR #306)

Required for `/api/investigate/*`, wallet tracing, and SimiVision on-chain chat. Free key: [taostats.io/pro/api-keys](https://taostats.io/pro/api-keys) (Google or GitHub sign-in both work).

```bash
flyctl secrets set TAOSTATS_API_KEY='<your-taostats-api-key>' --app subnet-dashboard
```

Subnet integrations (DeSearch / Chutes / Synth): see [`docs/SUBNET_INTEGRATIONS.md`](docs/SUBNET_INTEGRATIONS.md). Priority: `DESEARCH_API_KEY` (free credits), then `CHUTES_API_KEY` ($10/mo for chat). Skip `SYNTH_API_KEY` unless paying $49/mo.

```bash
flyctl secrets set DESEARCH_API_KEY='...' CHUTES_API_KEY='...' --app subnet-dashboard
```

Verify:

```bash
curl -fsS 'https://subnet-dashboard.fly.dev/api/investigate/subnet/82/sellers?limit=5' | python3 -m json.tool
# Expect "status": "success" (not "unavailable")
```

#### Dry-run test (§18 A2)

Safe prod smoke without sending messages:

```bash
flyctl secrets set CONVICTION_ALERT_DELIVERY=dry_run --app subnet-dashboard
curl -fsS -X POST https://subnet-dashboard.fly.dev/api/conviction-alerts/notify | python3 -m json.tool
# Expect delivery.mode=dry_run and delivery.dry_run[] when candidates exist
curl -fsS https://subnet-dashboard.fly.dev/api/conviction-alerts/status | python3 -m json.tool
# Expect delivery_mode: dry_run
```

Revert to live delivery with `telegram` or `webhook` secrets above, or `CONVICTION_ALERT_DELIVERY=off` to disable outbound only.

### Message-intel Telegram listener (§18 C1)

Live social ingest uses a **Telethon user session** (not the conviction-alert bot). `fly.toml` keeps `MESSAGE_INTEL_LISTENER=off` so CI/cold boots stay safe — enable **`auto`** only after a session file exists on the volume.

**Do not set `WORKER_HEAVY=full` on the current single-machine v1 topology** — it adds live-subnet sync and wedges HTTP. Telegram runs on the **essential** inline worker (deferred boot; see `internal/background_boot.py`).

| Variable | Required | Purpose |
|----------|----------|---------|
| `TELEGRAM_API_ID` | yes | my.telegram.org app id |
| `TELEGRAM_API_HASH` | yes | my.telegram.org app hash |
| `TELEGRAM_PHONE` | first login | E.164 phone (`+1...`) for one-time auth |
| `TELEGRAM_GROUP` | no | Group username to monitor (default `OfficialSubnetSummer`) |
| `TELEGRAM_SESSION_PATH` | no | Session base path (default `data/telegram_listener` → `/app/data` on Fly) |
| `TELEGRAM_SESSION_STRING` | **preferred** | Telethon `StringSession` from bootstrap — **no Fly SSH** (#541) |
| `MESSAGE_INTEL_LISTENER` | enable | `auto` or `on` after session exists on volume |
| `WORKER_HEAVY` | **essential** | Keep `essential` (default). **`full` is not required** for Telegram and wedges prod. |

**Not the conviction-alert bot:** outbound push uses `TELEGRAM_BOT_TOKEN` + `TELEGRAM_ALERT_CHAT_ID` (see above).

#### Fastest path: session string (no SSH) — paste whole line in one go

Use this when Fly SSH is awkward (phone-only, Windows without curl, iSH, etc.).

1. **On any machine with Python 3.12+** (laptop, Codespaces, friend’s Mac — not required to be Fly):

   ```bash
   cd subnet-dashboard
   source .venv/bin/activate   # or: pip install 'telethon>=1.33.0'
   export TELEGRAM_API_ID='<your-api-id>'
   export TELEGRAM_API_HASH='<your-api-hash>'
   export TELEGRAM_PHONE='+1...'   # E.164, same phone Telegram will text
   python scripts/bootstrap_telegram_session.py
   ```

2. **Telegram texts you a login code** — type it at the prompt (one code, one try; don’t spam retries).

3. **Copy the entire session string** — the script prints one long line between the `---` markers (starts with `1`, no spaces, no line breaks). Select and copy **the whole thing in one go**.

4. **Set Fly secret** — paste that entire string as the value (quotes are fine):

   ```bash
   flyctl secrets set \
     TELEGRAM_SESSION_STRING='PASTE_ENTIRE_LINE_HERE' \
     MESSAGE_INTEL_LISTENER=auto \
     WORKER_HEAVY=essential \
     --app subnet-dashboard
   ```

   Or use [fly.io/apps/subnet-dashboard/secrets](https://fly.io/apps/subnet-dashboard/secrets): name `TELEGRAM_SESSION_STRING`, value = paste the full line in the value field once.

5. **Wait ~2–3 minutes** after the machine restarts, then:

   ```bash
   ./scripts/check_telegram_ready.sh
   ```

   Want: `has_session=true`, `listener.live=true`, `listener.reason=running`.

**FloodWait / lockout:** If bootstrap fails with `FloodWait`, Telegram has rate-limited logins. **Stop** — do not re-run bootstrap or SSH login in a loop. Wait the full time shown (often hours). One OTP attempt per cooldown.

`TELEGRAM_API_ID`, `TELEGRAM_API_HASH`, and `TELEGRAM_PHONE` must already be Fly secrets (or set in the same `flyctl secrets set` command).

#### Fast path when API id/hash are already Fly secrets (SSH)

1. **Bootstrap session on the volume** (one interactive SSH; writes `/app/data/telegram_listener.session`):

   ```bash
   fly ssh console --app subnet-dashboard
   cd /app && python scripts/bootstrap_telegram_session.py
   # Enter the code Telegram sends to your phone. exit when you see OK — session saved.
   ```

2. **Enable listener** (if not already set):

   ```bash
   flyctl secrets set MESSAGE_INTEL_LISTENER=auto WORKER_HEAVY=essential --app subnet-dashboard
   ```

3. **Wait ~2–3 minutes** after machine restart (listener defers ~120s after worker boot).

4. **Verify:**

   ```bash
   ./scripts/check_telegram_ready.sh
   # or: curl -fsS https://subnet-dashboard.fly.dev/api/message-intel/status | python3 -m json.tool
   ```

   Want: `listener.reason=running`, `listener.live=true`, `has_session=true`.

#### Alternative: bootstrap locally, copy session

```bash
export TELEGRAM_API_ID='<your-api-id>'
export TELEGRAM_API_HASH='<your-api-hash>'
export TELEGRAM_PHONE='<your-phone-e164>'
python scripts/bootstrap_telegram_session.py
flyctl ssh sftp shell --app subnet-dashboard
# put data/telegram_listener.session /app/data/telegram_listener.session
```

Then set `MESSAGE_INTEL_LISTENER=auto` and `WORKER_HEAVY=essential` as above.

Optional group override: `TELEGRAM_GROUP='YourGroupUsername'`.

**Security:** never commit `*.session` files or API secrets. Rotate API hash at my.telegram.org if exposed.

#### Mobile-only (no laptop)

You do **not** need a desktop. Session file is created **on the Fly volume** in one SSH session; Telegram sends the login code to the same phone.

1. **Secrets** — [fly.io/apps/subnet-dashboard/secrets](https://fly.io/apps/subnet-dashboard/secrets): `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`, `TELEGRAM_PHONE` (if not already set).

2. **SSH from phone** — Termux / Blink / a-Shell:
   ```bash
   fly auth login
   fly ssh console --app subnet-dashboard
   cd /app && python scripts/bootstrap_telegram_session.py
   ```

3. **Enable listener** — add `MESSAGE_INTEL_LISTENER=auto` and keep `WORKER_HEAVY=essential` (not `full`).

4. Verify with `./scripts/check_telegram_ready.sh` after ~2–3 minutes.

**No SSH app?** Use `POST /api/message-intel/ingest` from an external forwarder (honest-empty until something ingests).

#### Single-VM stability (learning loop audit 2026-07-27)

On the current **one-machine v1** setup (web + inline essential worker), `MESSAGE_INTEL_LISTENER=auto` is safe only when:

- `WORKER_HEAVY=essential` (**never `full`** — #517/#520 wedge),
- Telegram session already exists on the volume,
- Pump / score-snapshot / resolver jobs are staggered (see `internal/heavy_job_gate.py`).
- Score snapshots default to **registry-only** subnet rows on the worker (`SCORE_SNAPSHOT_REGISTRY_ONLY=on`) so the first cycle completes without live-feed wedge; full-universe scoring runs **outside** the heavy-job mutex so resolver can grade while snapshot scores. Day-only scoring on worker (`SCORE_SNAPSHOT_SCORE_HOUR=off` default) halves CPU; resolver boot immediate on worker clears pending after deploy.

If prod flaps (TLS OK but `/health` 0 bytes), **disable Telegram first** (`MESSAGE_INTEL_LISTENER=off`) before scaling VM or splitting processes. Fly **secrets override** `fly.toml` — verify with `flyctl secrets set WRITE_API_TOKEN=…` when ready to lock down write APIs.

### Write API token + metrics (post-audit Phase A)

Optional hardening for mutating routes (`POST /api/message-intel/ingest`, scans, etc.). **Off by default** until the secret is set — CI and local dev unchanged.

```bash
chmod +x scripts/set_write_api_token.sh
./scripts/set_write_api_token.sh                    # generates + flyctl secrets set
# Or: ./scripts/set_write_api_token.sh 'your-token'
```

Clients must send: `Authorization: Bearer <WRITE_API_TOKEN>` on protected writes.

Prometheus metrics: `ENABLE_METRICS=1` in `fly.toml` (default on prod). Verify:

```bash
curl -fsS https://subnet-dashboard.fly.dev/metrics | head
./scripts/babysit_phase.sh a
```

---

## Environment reference

| Variable | Default | Purpose |
|----------|---------|---------|
| `WRITE_API_TOKEN` | unset | Bearer token for mutating API routes (optional) |
| `ENABLE_METRICS` | **1** (fly.toml) | Expose `GET /metrics` (Prometheus) |

| Variable | Default | Purpose |
|----------|---------|---------|
| `CALIBRATION_AUTO_RETRAIN` | **on** (fly.toml) | N3 post-resolver retrain hook |
| `CONVICTION_ALERTS_ENABLED` | **on** (fly.toml) | O1 notify evaluation |
| `CONVICTION_ALERT_DELIVERY` | **off** | Outbound delivery: off/dry_run/webhook/telegram |
| `MESSAGE_INTEL_LISTENER` | **off** (fly.toml) | Telegram ingest at boot (`auto` when session on volume) |
| `WORKER_HEAVY` | **essential** (fly.toml) | Inline worker: pump/resolver + deferred Telegram on `essential`; **`full` wedges HTTP on shared VM** |
| `ALLOWED_ORIGINS` | fly.dev + cryptoreporthub.com | CORS allowlist |
| `REFUSE_DERIVED_FOR_GRADING` | **off** | When on, resolver refuses TMC/Blockmachine derived `price_cache` candles for grading (native Gecko OHLCV only). Leave off until native OHLCV coverage is sufficient — committed cache is ~129 derived-sourced subnets today. |
| `CHAIN_PRICE_FORWARD_RECORD` | **off** | Worker-only forward sampler (#1395): every ~5m records finalized-head subnet reserves + spot cross-check into `CHAIN_PRICE_DB_PATH` (`data/chain_prices.db`). Primary RPC: `FINNEY_RPC_URL` when set, else Blockmachine. |
| `CHAIN_PRICE_DB_PATH` | `data/chain_prices.db` | SQLite WAL file for `chain_blocks` / `chain_price_samples` (separate from `data/store.db`). |

---

## Version history

### 3.4.0 (Phase N/O)
- N2 scenario outcome backfill on `/api/scenario-memory`
- N3 env-gated calibration auto-retrain post-resolver
- O1 `/api/conviction-alerts/*` (distinct from Phase L `/api/alerts`)
- O4 custom domain + CDN documentation

### 3.3.1
- Technical indicators on mindmap summary
- `/api/rotation-tokens`
- Learning loop feedback collection
