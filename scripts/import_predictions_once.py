"""Boot step: load predictions.json into predictions.db when older code wrote the file (#1538)."""

import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from internal.learning.predictions_db import import_if_changed  # noqa: E402
from internal.learning.predictions_store import PREDICTIONS_PATH  # noqa: E402

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    import_if_changed(PREDICTIONS_PATH)
