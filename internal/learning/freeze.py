"""LEARNING_FREEZE: one fail-closed switch that stops soul_map weight learning (#1725)."""

from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)

_OFF_VALUES = frozenset({"off", "0", "false", "no"})


def learning_frozen() -> bool:
    """True unless LEARNING_FREEZE is explicitly off. Unset, empty and unknown values freeze."""
    return os.environ.get("LEARNING_FREEZE", "").strip().lower() not in _OFF_VALUES


def log_skip(writer: str, caller: object, path: object) -> None:
    logger.info("learning_frozen skip writer=%s caller=%s path=%s", writer, caller, path)
