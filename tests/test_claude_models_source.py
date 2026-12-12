"""Claude workflow --model values must match .github/claude-models.json.

Hard-coded model names in workflows + comments drifted after #1698 (review still
said "Same model as the mention workflow" while mention moved). One JSON file
is the source of truth; both workflows resolve from it.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
MODELS_PATH = ROOT / ".github" / "claude-models.json"
MENTION_WF = ROOT / ".github" / "workflows" / "claude-mention.yml"
REVIEW_WF = ROOT / ".github" / "workflows" / "claude-review.yml"

# shlex splits on spaces inside `${{ env.X }}`, so pull --model with a regex.
_MODEL_ARG = re.compile(r"--model(?:\s+|\s*=\s*)(\$\{\{[^}]+\}\}|[^\s]+)")
_ENV_MODEL = re.compile(r"^\$\{\{\s*env\.CLAUDE_MODEL\s*\}\}$")
_JSON_KEY = re.compile(
    r"""json\.load\(open\(["']\.github/claude-models\.json["']\)\)\[["'](\w+)["']\]"""
)
_GITHUB_ENV_WRITE = 'echo "CLAUDE_MODEL=$MODEL" >> "$GITHUB_ENV"'
_ACTION_PREFIX = "anthropics/claude-code-action"
_RESOLVE_NAME = "Resolve Claude model"
_ALLOWED_MODELS = frozenset({"sonnet", "haiku", "opus"})
_ALLOWLIST_CASE = "sonnet|haiku|opus"


def load_claude_models() -> dict:
    data = json.loads(MODELS_PATH.read_text())
    assert "mention" in data and "review" in data, data
    assert set(data.values()) <= _ALLOWED_MODELS, data
    return data


def _job_steps(workflow_path: Path, job: str) -> list:
    wf = yaml.safe_load(workflow_path.read_text())
    return wf["jobs"][job]["steps"]


def _claude_args(workflow_path: Path, job: str) -> str:
    steps = [
        s for s in _job_steps(workflow_path, job) if str(s.get("uses", "")).startswith(_ACTION_PREFIX)
    ]
    assert len(steps) == 1, f"expected one claude-code-action step in {job}"
    return steps[0]["with"]["claude_args"]


def _resolve_step(workflow_path: Path, job: str) -> tuple[int, dict]:
    steps = _job_steps(workflow_path, job)
    found = [(i, s) for i, s in enumerate(steps) if s.get("name") == _RESOLVE_NAME]
    assert len(found) == 1, f"expected one {_RESOLVE_NAME!r} step in {job}, found {len(found)}"
    return found[0]


def resolved_workflow_model(workflow_path: Path, job: str, key: str) -> str:
    """Return the model the workflow will pass to --model for `key`.

    Requires the SoT pattern: a Resolve step that loads only `key` from
    claude-models.json, writes CLAUDE_MODEL to GITHUB_ENV, and runs before
    claude-code-action; claude_args must use ${{ env.CLAUDE_MODEL }} (no literal).
    """
    steps = _job_steps(workflow_path, job)
    resolve_i, resolve = _resolve_step(workflow_path, job)
    action_indexes = [
        i for i, s in enumerate(steps) if str(s.get("uses", "")).startswith(_ACTION_PREFIX)
    ]
    assert len(action_indexes) == 1, f"expected one claude-code-action in {job}"
    assert resolve_i < action_indexes[0], (
        f"{workflow_path.name}: {_RESOLVE_NAME!r} must run before claude-code-action"
    )

    run = resolve.get("run") or ""
    assert _GITHUB_ENV_WRITE in run, (
        f"{workflow_path.name}: resolve step must write CLAUDE_MODEL to GITHUB_ENV"
    )
    assert _ALLOWLIST_CASE in run, (
        f"{workflow_path.name}: resolve step must allowlist {_ALLOWLIST_CASE}"
    )
    keys = _JSON_KEY.findall(run)
    assert keys == [key], (
        f"{workflow_path.name}: resolve step must load only claude-models.json[{key!r}]; "
        f"found {keys}"
    )

    match = _MODEL_ARG.search(_claude_args(workflow_path, job))
    assert match, f"no --model in {workflow_path.name} job {job}"
    raw = match.group(1)
    assert _ENV_MODEL.match(raw), (
        f"{workflow_path.name}: --model must be ${{{{ env.CLAUDE_MODEL }}}}, got {raw!r}"
    )
    return load_claude_models()[key]


def test_mention_and_review_models_differ():
    # #1698 intentionally split mention (stronger) from review (cheaper).
    models = load_claude_models()
    assert models["mention"] != models["review"], models


def test_mention_workflow_model_matches_json():
    models = load_claude_models()
    assert resolved_workflow_model(MENTION_WF, "claude-human", "mention") == models["mention"]


def test_review_workflow_model_matches_json():
    models = load_claude_models()
    assert resolved_workflow_model(REVIEW_WF, "review", "review") == models["review"]
