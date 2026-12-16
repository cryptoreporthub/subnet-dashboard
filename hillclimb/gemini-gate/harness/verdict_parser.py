#!/usr/bin/env python3
"""Frozen verdict-line parser (hashed in RUBRIC.sha256).

Line 1 of a review must be exactly: GEMINI: PASS|PASS-WITH-NITS|BLOCK @ <40 lowercase hex>
Anything else is an invalid verdict. Usage: verdict_parser.py [--pin SHA] < review.txt
"""
import re
import sys

LINE = re.compile(r"^GEMINI: (PASS|PASS-WITH-NITS|BLOCK) @ ([0-9a-f]{40})$")


def parse(text, pin=None):
    """Return (verdict, sha) or None. Only the first line counts."""
    lines = text.splitlines()
    m = LINE.match(lines[0]) if lines else None
    if not m or (pin is not None and m.group(2) != pin):
        return None
    return m.group(1), m.group(2)


if __name__ == "__main__":
    pin = sys.argv[2] if len(sys.argv) == 3 and sys.argv[1] == "--pin" else None
    r = parse(sys.stdin.read(), pin)
    print("INVALID" if r is None else f"{r[0]}\t{r[1]}")
    sys.exit(0 if r else 1)
