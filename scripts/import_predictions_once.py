"""Boot step: load the old JSON ledgers into SQLite, in a process that then ends (#1538)."""

import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from internal.learning.predictions_db import import_if_changed  # noqa: E402
from internal.learning.predictions_store import PREDICTIONS_PATH  # noqa: E402
from internal.whales.service import get_whale_service  # noqa: E402

_logger = logging.getLogger(__name__)


def main() -> int:
    failed = False
    for name, step in (
        ("whale_intelligence", get_whale_service),
        ("predictions", lambda: import_if_changed(PREDICTIONS_PATH)),
    ):
        try:
            step()
        except Exception:
            _logger.exception("boot import failed for %s", name)
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    raise SystemExit(main())
