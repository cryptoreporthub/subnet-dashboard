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


def load_claude_models() -> dict:
    data = json.loads(MODELS_PATH.read_text())
    assert "mention" in data and "review" in data, data
    return data


def _claude_args(workflow_path: Path, job: str) -> str:
    wf = yaml.safe_load(workflow_path.read_text())
    steps = [
        s
        for s in wf["jobs"][job]["steps"]
        if str(s.get("uses", "")).startswith("anthropics/claude-code-action")
    ]
    assert len(steps) == 1, f"expected one claude-code-action step in {job}"
    return steps[0]["with"]["claude_args"]


def resolved_workflow_model(workflow_path: Path, job: str, key: str) -> str:
    """Return the model the workflow will pass to --model for `key`.

    If claude_args uses ${{ env.CLAUDE_MODEL }}, the resolve step must load that
    key from .github/claude-models.json. A literal --model that disagrees with
    the JSON fails the caller’s assert.
    """
    text = workflow_path.read_text()
    match = _MODEL_ARG.search(_claude_args(workflow_path, job))
    assert match, f"no --model in {workflow_path.name} job {job}"
    raw = match.group(1)
    if _ENV_MODEL.match(raw):
        keys = _JSON_KEY.findall(text)
        assert key in keys, (
            f"{workflow_path.name} must resolve env.CLAUDE_MODEL from "
            f"claude-models.json[{key!r}]; found keys {keys}"
        )
        return load_claude_models()[key]
    return raw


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
