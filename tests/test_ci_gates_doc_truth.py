"""CI guard: docs/ci-gates.md must not contradict the live deploy/smoke truth.

Agents read docs/ci-gates.md and .cursor/rules/fly-mcp.mdc as standing
rules. Both used to say Deploy Guard runs on every main push, while
fly.yml has been workflow_dispatch-only since the 2026-08-19 incident.
This test fails when that lie creeps back.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CI_GATES = ROOT / "docs" / "ci-gates.md"
FLY_MCP = ROOT / ".cursor" / "rules" / "fly-mcp.mdc"
FLY_YML = ROOT / ".github" / "workflows" / "fly.yml"


def _norm(text: str) -> str:
    """Lowercase, drop markdown backticks, collapse whitespace."""
    return " ".join(text.lower().replace("`", "").split())


# Phrases that restate the retired "deploy/guard runs on main push" lie.
# Keep expanding when a paraphrase greens the test (Auto-Review #1707).
_FORBIDDEN_PUSH_DEPLOY = (
    "every main push",
    "on every main push",
    "each push of main",
    "each push to main",
    "on each push of main",
    "on each push to main",
    "every push to main",
    "every push of main",
    "on every push to main",
    "on every push of main",
    "runs on each push",
    "runs on every push",
)


def test_ci_gates_doc_says_dispatch_only_not_push_deploy():
    text = CI_GATES.read_text(encoding="utf-8")
    flat = _norm(text)
    assert "workflow_dispatch" in flat
    hits = [p for p in _FORBIDDEN_PUSH_DEPLOY if p in flat]
    assert not hits, f"docs/ci-gates.md restates push-to-main deploy: {hits}"


def test_fly_mcp_rule_does_not_claim_push_to_main_deploy():
    text = FLY_MCP.read_text(encoding="utf-8")
    flat = _norm(text)
    assert "on push to main" not in flat
    assert "workflow_dispatch" in flat


def test_fly_yml_is_still_dispatch_only():
    """Mirror of Deploy Guard's dispatch-only shape (also in fly.yml CI)."""
    yml = FLY_YML.read_text(encoding="utf-8")
    on_block = yml.split("jobs:", 1)[0]
    assert "workflow_dispatch:" in on_block
    assert "\n  push:" not in on_block
    assert "pull_request:" not in on_block
    assert "types: [labeled]" not in on_block


def test_ci_gates_doc_does_not_claim_smoke_is_only_two_pytest_files():
    """Old text listed only test_endpoint_contract + test_server; smoke is ~50+."""
    text = CI_GATES.read_text(encoding="utf-8")
    flat = _norm(text)
    assert "pytest tests/test_endpoint_contract.py tests/test_server.py" not in flat


def test_deploy_md_does_not_claim_fly_deploy_label_path():
    text = (ROOT / "DEPLOY.md").read_text(encoding="utf-8")
    flat = _norm(text)
    assert "applies the exact label fly-deploy" not in flat
    assert "workflow_dispatch" in flat


def test_deploy_notes_does_not_claim_push_triggers_deploy():
    text = (ROOT / "DEPLOY_NOTES.md").read_text(encoding="utf-8")
    flat = _norm(text)
    assert "push to main (or merge the pr) to trigger a deploy" not in flat
