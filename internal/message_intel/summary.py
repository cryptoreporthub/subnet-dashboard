

"""Plain-language summary for the message-intel panel (Phase C)."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from internal.message_intel.sources import source_status
from internal.message_intel.store import live_stats


def _sentences(parts: List[str]) -> Dict[str, Any]:
    text = " ".join(p.strip() for p in parts if p and p.strip())
    return {"text": text, "sentences": [p.strip() for p in parts if p and p.strip()]}


def summarize_message_intel(stats: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Return 3–4 sentences from live SQLite + Soul-Map message-intel state."""
    if stats is None:
        stats = live_stats()
    sources = source_status()
    parts: List[str] = []

    if not stats.get("ok"):
        parts.append(
            "Message-intel store is temporarily unavailable; ingest endpoints "
            "report upstream failure instead of faking chatter."
        )
        parts.append(
            "Configure TELEGRAM_API_ID/TELEGRAM_API_HASH or DISCORD_BOT_TOKEN to enable "
            "live social listeners; until then POST /api/message-intel/ingest accepts pushed messages."
        )
        return _sentences(parts)

    total = int(stats.get("total_messages") or 0)
    high = int(stats.get("high_conviction_count") or 0)
    channels = stats.get("channels") or []

    if total == 0:
        parts.append(
            "No social messages are persisted yet — the pipeline is wired but waiting for "
            "telegram/discord ingest or manual POST /api/message-intel/ingest payloads."
        )
    else:
        parts.append(
            f"Message-intel holds {total} analyzed messages with {high} high-conviction verdicts "
            f"stored in the SQLite pipeline."
        )
        if channels:
            top = channels[0]
            parts.append(
                f"The busiest source is {top.get('source')} ({top.get('count')} messages); "
                "NLP + jury scoring runs on every ingest and updates Soul-Map dispositions."
            )
        recent = stats.get("recent") or []
        if recent:
            row = recent[0]
            proof = {}
            try:
                from internal.message_intel.rollup import build_telegram_proof_band

                proof = build_telegram_proof_band()
            except Exception:
                pass
            proof_line = ""
            if proof:
                proof_line = (
                    f" Telegram proof: {proof.get('graded', 0)} resolved qualifying calls, "
                    f"{proof.get('hits', 0)} hits, {proof.get('misses', 0)} misses, "
                    f"{proof.get('neutral', 0)} neutral."
                )
            parts.append(
                f"Latest Telegram signal from {row.get('group_name') or row.get('source')}: "
                f"{row.get('verdict') or 'pending'} at {row.get('conviction') or 0:.0f}% conviction."
                + proof_line
            )
        else:
            try:
                from internal.message_intel.rollup import build_telegram_proof_band

                proof = build_telegram_proof_band()
                parts.append(
                    f"Telegram proof: {proof.get('graded', 0)} resolved qualifying calls, "
                    f"{proof.get('hits', 0)} hits, {proof.get('misses', 0)} misses, "
                    f"{proof.get('neutral', 0)} neutral."
                )
            except Exception:
                pass

    configured = []
    if sources["telegram"]["configured"]:
        configured.append("Telegram")
    if sources["discord"]["configured"]:
        configured.append("Discord")
    if configured:
        parts.append(f"Live listeners configured for {', '.join(configured)}.")
    else:
        parts.append(
            "No live listener credentials are set; social feeds degrade gracefully and "
            "only manual/API ingest populates the store."
        )

    try:
        from internal.message_intel.rollup import build_author_reliability_rows

        # Proof-gated: only calls resolved under the subnet-only proof contract
        # count as "graded". The legacy author_reliability ledger records
        # pre-contract message counts and must never be shown as graded calls.
        leaders = [
            row
            for row in build_author_reliability_rows(days=30, limit=50)
            if int(row.get("total_graded_calls") or 0) > 0
        ]
        if leaders:
            leaders.sort(
                key=lambda r: (
                    float(r.get("accuracy_pct") or 0.0),
                    int(r.get("total_graded_calls") or 0),
                    float(r.get("influence_score") or 0.0),
                ),
                reverse=True,
            )
            top = leaders[0]
            parts.append(
                f"Author trust (closed loop): {top.get('author_name') or top.get('author_id')} leads at "
                f"{float(top.get('accuracy_pct') or 0):.0f}% over "
                f"{int(top.get('total_graded_calls') or 0)} graded "
                f"{'call' if int(top.get('total_graded_calls') or 0) == 1 else 'calls'}."
            )
        elif stats.get("ok"):
            parts.append(
                "No graded callers yet — leaderboard fills as calls resolve."
            )
    except Exception:
        pass

    parts.append(
        "Subnet-linked calls use the named subnet or netuid for movement; "
        "TAO/USD is reserved for explicit TAO messages, and neutral calls stay "
        "outside hit-rate accuracy."
    )
    return _sentences(parts[:6])
