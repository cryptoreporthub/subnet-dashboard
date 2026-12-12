"""CI guard: standing deploy docs must not contradict live fly.yml.

Agents read docs/ci-gates.md, .cursor/rules/fly-mcp.mdc, DEPLOY.md,
DEPLOY_NOTES.md, and AGENTS.md as standing rules. Those used to say
Deploy Guard runs on every main push, while fly.yml has been
workflow_dispatch-only since the 2026-08-19 incident. This test fails
when that lie creeps back.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CI_GATES = ROOT / "docs" / "ci-gates.md"
FLY_MCP = ROOT / ".cursor" / "rules" / "fly-mcp.mdc"
FLY_YML = ROOT / ".github" / "workflows" / "fly.yml"
DEPLOY_MD = ROOT / "DEPLOY.md"
DEPLOY_NOTES = ROOT / "DEPLOY_NOTES.md"
AGENTS_MD = ROOT / "AGENTS.md"

# Standing docs this PR keeps honest about deploy triggers.
_STANDING_DOCS = (
    ("docs/ci-gates.md", CI_GATES),
    (".cursor/rules/fly-mcp.mdc", FLY_MCP),
    ("DEPLOY.md", DEPLOY_MD),
    ("DEPLOY_NOTES.md", DEPLOY_NOTES),
    ("AGENTS.md", AGENTS_MD),
)


def _norm(text: str) -> str:
    """Lowercase, drop backticks, treat hyphens as spaces, collapse whitespace."""
    flat = text.lower().replace("`", "").replace("-", " ")
    return " ".join(flat.split())


# Phrases that restate the retired push-triggered deploy/guard lie.
# Expand when a paraphrase greens the test.
_FORBIDDEN_PUSH_DEPLOY = (
    "every main push",
    "on every main push",
    "each main push",
    "each push of main",
    "each push to main",
    "on each push of main",
    "on each push to main",
    "every push to main",
    "every push of main",
    "on every push to main",
    "on every push of main",
    "all pushes to main",
    "whenever main is pushed",
    "push to main deploys",
    "a push to main deploys",
    "push of main deploys",
    "a push of main deploys",
    "runs on each push",
    "runs on every push",
    "on push to main",
)


def _forbidden_hits(flat: str) -> list[str]:
    return [p for p in _FORBIDDEN_PUSH_DEPLOY if p in flat]


def test_standing_docs_do_not_claim_push_triggered_deploy():
    failures = []
    for label, path in _STANDING_DOCS:
        flat = _norm(path.read_text(encoding="utf-8"))
        hits = _forbidden_hits(flat)
        if hits:
            failures.append(f"{label}: {hits}")
    assert not failures, (
        "Standing docs restate push-triggered deploy/guard:\n  "
        + "\n  ".join(failures)
    )


def test_ci_gates_doc_names_workflow_dispatch():
    flat = _norm(CI_GATES.read_text(encoding="utf-8"))
    assert "workflow_dispatch" in flat


def test_fly_mcp_rule_names_workflow_dispatch():
    flat = _norm(FLY_MCP.read_text(encoding="utf-8"))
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
    flat = _norm(CI_GATES.read_text(encoding="utf-8"))
    assert "pytest tests/test_endpoint_contract.py tests/test_server.py" not in flat


def test_deploy_md_does_not_claim_fly_deploy_label_path():
    flat = _norm(DEPLOY_MD.read_text(encoding="utf-8"))
    assert "applies the exact label fly-deploy" not in flat
    assert "workflow_dispatch" in flat


def test_deploy_notes_does_not_claim_push_triggers_deploy():
    flat = _norm(DEPLOY_NOTES.read_text(encoding="utf-8"))
    assert "push to main (or merge the pr) to trigger a deploy" not in flat
