"""Agents must boot from the live Ditto STATUS post, not the stale Cursor board.

The board artifact f93f7202 could not be fetched, so it cannot carry live status.
These checks pin the boot read order to the Ditto STATUS post and keep every
listed doc from re-claiming that board.md is live.
"""

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]

LIVE_STATUS_ID = "623f533f-066d-4bb3-91f8-d4ff084c3dd5"
DEAD_BOARD_ID = "f93f7202"

BANNER = (
    "> **Snapshot, not live.** Table as of 2026-08-03 (main 7b07b64). "
    f"Live STATUS is the Ditto STATUS post {LIVE_STATUS_ID}. "
    "Do not add live STATUS to this file."
)

DOC_PATHS = (
    "AGENTS.md",
    "cursor-agents-communication/README.md",
    "cursor-agents-communication/board.md",
    "docs/master-plan-merged.md",
    "docs/cursor-implementation-guide.md",
    "docs/CURSOR_PROMPTS.md",
    "docs/CURSOR_PROMPTS_K3.md",
    "docs/cursor-agents-communication.md",
)

BOARD = "cursor-agents-communication/board.md"
AGENTS = "AGENTS.md"


def _text(path):
    return (ROOT / path).read_text(encoding="utf-8")


def _lines(path):
    return _text(path).splitlines()


def _boot_order_lines():
    """The AGENTS.md boot-order line(s): the one that names the read order."""
    return [line for line in _lines(AGENTS) if "boot order" in line.lower()]


def test_the_banner_appears_in_board_md_exactly_once():
    assert _lines(BOARD).count(BANNER) == 1


def test_board_md_no_longer_claims_to_hold_live_status():
    assert "maintained in this file" not in _text(BOARD)


def test_agents_names_the_live_status_post():
    assert LIVE_STATUS_ID in _text(AGENTS)


def test_no_listed_doc_cites_the_dead_board_id():
    for path in DOC_PATHS:
        assert DEAD_BOARD_ID not in _text(path), path


def test_the_boot_order_line_does_not_name_board_md():
    boot = _boot_order_lines()
    assert boot, "no boot-order line found in AGENTS.md"
    for line in boot:
        assert "board.md" not in line, line


def test_no_doc_but_board_calls_board_md_live_status():
    for path in DOC_PATHS:
        if path == BOARD:
            continue
        for line in _lines(path):
            assert not ("Live STATUS" in line and "board.md" in line), (path, line)
