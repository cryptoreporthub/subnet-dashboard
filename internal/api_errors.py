"""Sanitized API error payloads (audit phase 3)."""

from __future__ import annotations

from typing import Any, Dict


def public_error(code: str = "request_failed") -> Dict[str, Any]:
    """Return a client-safe error dict without logging (call sites log with logger.exception)."""
    return {"status": "error", "error": code}
