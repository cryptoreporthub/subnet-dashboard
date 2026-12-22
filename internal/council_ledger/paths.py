"""Council ledger DB path and feature switch (PR-C1)."""

from __future__ import annotations

import os
from pathlib import Path


def council_db_path() -> str:
    base = os.environ.get("DATA_DIR", "data")
    return str(Path(base) / "council.db")


def council_ledger_enabled() -> bool:
    """Default on in worker mode; off restores pre-C1 legacy tick path."""
    raw = os.environ.get("COUNCIL_LEDGER_ENABLED")
    if raw is not None:
        return raw.strip().lower() not in ("0", "false", "no", "off")
    try:
        from internal.run_mode import is_worker_mode

        return is_worker_mode()
    except Exception:
        return False