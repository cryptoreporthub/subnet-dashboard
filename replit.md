# Subnet Dashboard

A Bittensor subnet intelligence dashboard built with FastAPI. Tracks whale movements, watchlists, portfolios, council judge verdicts, and subnet analytics.

## Stack

- **Backend:** Python 3.12, FastAPI, Uvicorn
- **Templates:** Jinja2
- **Scheduler:** APScheduler (background data refresh)
- **Rate limiting:** SlowAPI
- **Monitoring:** Sentry, Prometheus

## Running on Replit

The **Start application** workflow runs:

```
uvicorn server:app --host 0.0.0.0 --port 5000
```

All external API keys are **optional** — the app degrades gracefully without them. To unlock premium features, set secrets in the Replit Secrets tab:

| Secret | Purpose |
|---|---|
| `DESEARCH_API_KEY` | SN22 DeSearch — social/web evidence |
| `SYNTH_API_KEY` | SN50 Synth — BTC/ETH macro forecasts |
| `CHUTES_API_KEY` | SN64 Chutes — LLM for council chat |
| `CHUTES_BASE_URL` | Chutes API base URL |
| `CHUTES_MODEL` | Chutes model name |

## Key Files

- `server.py` — main FastAPI app and route registration
- `internal/` — feature modules (whales, watchlist, portfolio, council, etc.)
- `templates/` — Jinja2 HTML templates
- `static/` — frontend assets
- `requirements.txt` — Python dependencies

## Notes

- Originally deployed on Fly.io (`fly.toml`); deployment config is preserved but not used on Replit
- A circular import warning on startup (`MindmapBridge`) is non-fatal — the app starts fine

## User preferences

- **Mobile-first design**: this is a mobile-first site. Build and verify UI against narrow/phone viewports first, then scale up to desktop — not the reverse. When changing layout/visuals, confirm nothing breaks or clips at phone width.

## PR review verdict format

Line 1 of every Replit PR review comment is exactly `REPLIT: PASS|PASS-WITH-NITS|BLOCK @ <40-char head sha>`. No bold, no backticks, and no prefix text. Then a blank line. A comment that starts with a blank line has no leading verdict. A second role, if you have one, is line 2, with no blank line between, in that same shape.

`<VERDICT>` is `PASS`, `PASS-WITH-NITS`, or `BLOCK`. Use the 40-character head SHA you actually reviewed, not an older commit and not the merge commit. A `BLOCK` may use a 7 to 40 hex prefix of that head.

Every `REPLIT:` or `GEMINI:` line whose `@` slot names this head, or that has no slot SHA and was posted after that head, is read. Any that is not a strict `PASS` or `PASS-WITH-NITS` on that leading line counts as `BLOCK`. A line whose `@` slot names a different commit is ignored. Never start a non-verdict line with `REPLIT:` or `GEMINI:` in any letter case.
