"""Behavior tests for .claude/hooks/workflow_rules.py (the session workflow hooks)."""

import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / ".claude" / "hooks" / "workflow_rules.py"
BASE = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_CODE_REMOTE", "GITHUB_ACTIONS")}
CLOUD = {**BASE, "CLAUDE_CODE_REMOTE": "true"}
NOT_CLOUD = BASE
STATE_DIR = tempfile.mkdtemp(prefix="workflow-hooks-test-")


def run_hook(mode, event, env=CLOUD):
    env = {**env, "TMPDIR": STATE_DIR}  # keep the Stop counter out of the real tmp
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), mode],
        input=json.dumps(event),
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout) if proc.stdout.strip() else None


def agent_call(**tool_input):
    return {"tool_name": "Agent", "tool_input": {"prompt": "x", **tool_input}}


def denied(out):
    return bool(out) and out["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_prompt_mode_restates_rules():
    out = run_hook("prompt", {"prompt": "hi"})
    context = out["hookSpecificOutput"]["additionalContext"]
    assert "poteto-mode" in context
    assert "pstack-worker" in context
    assert "built-in `advisor` tool" in context
    assert "Do not start the `opus-advisor` agent" in context


def _gemini_items():
    spec = importlib.util.spec_from_file_location("workflow_rules", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.GEMINI_ITEMS


def test_prompt_mode_says_when_to_bring_in_gemini():
    """Every prompt carries the Gemini step with the shared item list and its hand-over phrase."""
    context = run_hook("prompt", {"prompt": "hi"})["hookSpecificOutput"]["additionalContext"]
    assert _gemini_items() in context
    assert "Time for Gemini" in context


def test_prompt_mode_requires_gemini_before_every_merge():
    """Every PR needs a Gemini review of its final head before merge, however small."""
    context = run_hook("prompt", {"prompt": "hi"})["hookSpecificOutput"]["additionalContext"]
    assert "final head before any merge" in context


@pytest.mark.parametrize("agent", ["pstack-worker"])
def test_agents_quote_the_same_gemini_items(agent):
    """The worker carries the hook's own list, so the two copies can't drift."""
    text = (SCRIPT.parent.parent / "agents" / f"{agent}.md").read_text()
    assert _gemini_items() in text


def test_worker_goes_ahead_once_gemini_is_settled():
    """The worker can't see the Gemini status, so the brief settles it and approved work goes on."""
    text = (SCRIPT.parent.parent / "agents" / "pstack-worker.md").read_text()
    assert "that the brief doesn't settle, don't decide it" in text
    assert "Gemini reviewed it or the user skipped it, go ahead" in text


def test_sonnet_subagents_are_allowed():
    assert run_hook("subagent", agent_call(subagent_type="pstack-worker")) is None
    assert run_hook("subagent", agent_call(subagent_type="architect")) is None
    assert run_hook("subagent", agent_call(subagent_type="Explore", model="sonnet")) is None
    assert (
        run_hook("subagent", agent_call(subagent_type="general-purpose", model="claude-sonnet-5-5"))
        is None
    )


@pytest.mark.parametrize(
    "model", [None, "opus", "opus[1m]", "claude-opus-5-5", "haiku", "sonnet", "inherit"]
)
def test_opus_advisor_agent_is_denied_on_any_model(model):
    # The built-in advisor tool is the review. The agent never is, whatever its model.
    assert denied(run_hook("subagent", agent_call(subagent_type="opus-advisor", model=model)))


@pytest.mark.parametrize("model", ["sonnet[1m]", "claude-sonnet-5-5[1m]"])
def test_sonnet_1m_variant_is_allowed(model):
    assert run_hook("subagent", agent_call(subagent_type="pstack-worker", model=model)) is None
    assert run_hook("subagent", agent_call(subagent_type="Explore", model=model)) is None


@pytest.mark.parametrize(
    "tool_input",
    [
        {"subagent_type": "pstack-worker"},
        {"subagent_type": "Explore", "model": "sonnet"},
        {"subagent_type": "general-purpose", "model": "claude-sonnet-5-5"},
    ],
)
@pytest.mark.parametrize("background", [False, True])
def test_only_foreground_subagents_may_launch(tool_input, background):
    call = agent_call(**tool_input, **({"run_in_background": True} if background else {}))
    assert denied(run_hook("subagent", call)) == background


@pytest.mark.parametrize("odd", [5, ["opus-advisor"], {}, "whole input"])
def test_non_text_agent_name_is_no_review(tmp_path, odd):
    # A malformed call must leave the turn blocked, not crash the gate open.
    call = tool_use("Agent", subagent_type=odd, prompt="check")
    if odd == "whole input":
        call["input"] = "opus-advisor"
    path = write_transcript(
        tmp_path,
        [user("fix it"), assistant(tool_use("Bash", command="ls")), tool_result(),
         assistant(call), tool_result()],
    )
    out = run_hook("stop", {"transcript_path": path, "stop_hook_active": False})
    assert out["decision"] == "block"


@pytest.mark.parametrize("odd", [5, ["sonnet"], {}])
def test_non_text_fields_are_denied_not_crashed(odd):
    assert denied(run_hook("subagent", agent_call(subagent_type=odd)))
    assert denied(run_hook("subagent", agent_call(subagent_type="Explore", model=odd)))
    assert denied(run_hook("subagent", agent_call(subagent_type="pstack-worker", model=odd)))
    assert denied(run_hook("subagent", agent_call(subagent_type="opus-advisor", model=odd)))
    assert denied(run_hook("subagent", {"tool_name": "Agent", "tool_input": odd}))


@pytest.mark.parametrize("odd", [5, ["opus"], {}])
def test_advisor_with_non_text_model_is_no_review(tmp_path, odd):
    call = tool_use("Agent", subagent_type="opus-advisor", model=odd, prompt="check")
    path = write_transcript(
        tmp_path,
        [user("fix it"), assistant(tool_use("Bash", command="ls")), tool_result(),
         assistant(call), tool_result()],
    )
    out = run_hook("stop", {"transcript_path": path, "stop_hook_active": False})
    assert out["decision"] == "block"


def test_null_model_reads_as_omitted():
    # null is how JSON tools often send an unset optional field, so it reads as
    # omitted: the worker keeps its pinned Sonnet, and an unpinned agent is denied.
    assert run_hook("subagent", agent_call(subagent_type="pstack-worker", model=None)) is None
    assert denied(run_hook("subagent", agent_call(subagent_type="Explore", model=None)))
    assert denied(run_hook("subagent", agent_call(subagent_type="opus-advisor", model=None)))


@pytest.mark.parametrize("kind", [["human"], {"k": "human"}])
def test_odd_origin_kind_cannot_end_the_turn_unchecked(tmp_path, kind):
    typed = {**user("fix it"), "origin": {"kind": kind}}
    path = write_transcript(
        tmp_path, [user("start"), typed, assistant(tool_use("Bash", command="ls")), tool_result()]
    )
    out = run_hook("stop", {"transcript_path": path, "stop_hook_active": False})
    assert out["decision"] == "block"


def test_odd_message_id_does_not_block_a_read_only_turn(tmp_path):
    read = {"type": "assistant", "message": {"id": ["odd"], "content": [tool_use("Read", file_path="x")]}}
    path = write_transcript(tmp_path, [user("what's in x?"), read, tool_result()])
    assert run_hook("stop", {"transcript_path": path, "stop_hook_active": False}) is None


@pytest.mark.parametrize(
    "bad_line",
    [b"\xff\xfe{\"type\": \"user\"}", b"[" * 100_000 + b"]" * 100_000],
    ids=["invalid-utf8", "deeply-nested"],
)
def test_unparseable_line_after_work_still_blocks(tmp_path, bad_line):
    # A line cut mid-character or nested too deep is skipped like any non-JSON
    # line; the work before it still needs the advisor.
    path = write_transcript(
        tmp_path, [user("fix it"), assistant(tool_use("Bash", command="ls")), tool_result()]
    )
    with open(path, "ab") as fh:
        fh.write(bad_line + b"\n")
    out = run_hook("stop", {"transcript_path": path, "stop_hook_active": False})
    assert out["decision"] == "block"


def test_unreadable_turn_blocks_instead_of_ending_unchecked(tmp_path):
    # A list as an errored result's tool_use_id can't go in the failed set; the
    # summary raises, and the gate must treat that as work without a review.
    odd = {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": ["x"], "is_error": True, "content": "no"}]}}
    path = write_transcript(
        tmp_path,
        [user("fix it"), assistant(tool_use("Agent", subagent_type="opus-advisor", prompt="c")),
         odd],
    )
    out = run_hook("stop", {"transcript_path": path, "stop_hook_active": False})
    assert out["decision"] == "block"


@pytest.mark.parametrize("odd", [["not", "an", "entry"], 7, "text"])
def test_odd_transcript_lines_still_block(tmp_path, odd):
    # Odd lines are skipped and an odd message reads as empty: the turn's
    # work still needs the advisor, so the gate can't crash open.
    odd_message = {"type": "assistant", "message": odd}
    path = write_transcript(
        tmp_path,
        [user("fix it"), odd, assistant(tool_use("Bash", command="ls")), odd_message,
         tool_result()],
    )
    out = run_hook("stop", {"transcript_path": path, "stop_hook_active": False})
    assert out["decision"] == "block"


def test_padded_opus_advisor_agent_is_not_a_review(tmp_path):
    call = tool_use("Agent", subagent_type=" opus-advisor ", prompt="check")
    path = write_transcript(
        tmp_path,
        [user("fix it"), assistant(tool_use("Bash", command="ls")), tool_result(),
         assistant(call), tool_result()],
    )
    out = run_hook("stop", {"transcript_path": path, "stop_hook_active": False})
    assert out["decision"] == "block"


def test_background_advisor_call_does_not_count(tmp_path):
    call = tool_use("Agent", subagent_type="opus-advisor", run_in_background=True, prompt="check")
    path = write_transcript(
        tmp_path,
        [user("fix it"), assistant(tool_use("Bash", command="ls")), tool_result(),
         assistant(call), tool_result()],
    )
    out = run_hook("stop", {"transcript_path": path, "stop_hook_active": False})
    assert out["decision"] == "block"


def test_opus_advisor_agent_is_denied():
    assert denied(run_hook("subagent", agent_call(subagent_type="opus-advisor")))


@pytest.mark.parametrize("model", ["haiku", "haiku[1m]", "claude-haiku-5-5"])
def test_haiku_subagents_are_allowed_for_basic_work(model):
    assert run_hook("subagent", agent_call(subagent_type="Explore", model=model)) is None
    assert run_hook("subagent", agent_call(subagent_type="general-purpose", model=model)) is None
    assert denied(run_hook("subagent", agent_call(subagent_type="fork", model=model)))


def test_non_sonnet_subagents_are_denied():
    assert denied(run_hook("subagent", agent_call(subagent_type="Explore")))
    assert denied(run_hook("subagent", agent_call(subagent_type="general-purpose")))
    assert denied(run_hook("subagent", agent_call()))
    assert denied(run_hook("subagent", agent_call(subagent_type="fork", model="sonnet")))
    assert denied(run_hook("subagent", agent_call(subagent_type="pstack-worker", model="opus")))
    assert denied(run_hook("subagent", agent_call(subagent_type="pstack-worker", model="haiku")))
    assert denied(run_hook("subagent", agent_call(subagent_type="architect", model="haiku")))


def test_deny_routes_basic_work_to_haiku_not_the_sonnet_worker():
    # The retry hint must never send basic work to the Sonnet-pinned worker on Haiku.
    for tool_input in (agent_call(subagent_type="general-purpose", model="opus"),
                       agent_call(subagent_type="fork", model="sonnet")):
        reason = run_hook("subagent", tool_input)["hookSpecificOutput"]["permissionDecisionReason"]
        assert "general-purpose or Explore and model haiku" in reason
        assert "pstack-worker` and model haiku" not in reason


def test_fork_deny_does_not_suggest_a_model_override():
    # The Agent tool ignores a model override for a fork, so the hint must not offer one.
    out = run_hook("subagent", agent_call(subagent_type="fork", model="sonnet"))
    reason = out["hookSpecificOutput"]["permissionDecisionReason"]
    assert "pstack-worker" in reason and "model: sonnet" not in reason


def test_other_tools_pass_through():
    assert run_hook("subagent", {"tool_name": "Bash", "tool_input": {"command": "ls"}}) is None


def write_transcript(tmp_path, entries):
    path = tmp_path / "t.jsonl"
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n")
    return str(path)


def user(text):
    return {"type": "user", "uuid": uuid.uuid4().hex, "message": {"role": "user", "content": text}}


def tool_result():
    return {"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}}


def assistant(*blocks):
    return {"type": "assistant", "message": {"content": list(blocks)}}


def tool_use(name, **tool_input):
    return {"type": "tool_use", "name": name, "input": tool_input}


def test_stop_blocks_work_without_advisor(tmp_path):
    path = write_transcript(
        tmp_path, [user("fix it"), assistant(tool_use("Bash", command="ls")), tool_result()]
    )
    out = run_hook("stop", {"transcript_path": path, "stop_hook_active": False})
    assert out["decision"] == "block"


def test_stop_allows_after_builtin_advisor(tmp_path):
    path = write_transcript(
        tmp_path,
        [
            user("fix it"),
            assistant(tool_use("Bash", command="ls")),
            tool_result(),
            assistant(tool_use("advisor")),
            tool_result(),
        ],
    )
    assert run_hook("stop", {"transcript_path": path}) is None


def test_stop_blocks_when_the_advisor_call_errored(tmp_path):
    call = tool_use("Agent", subagent_type="opus-advisor", prompt="check")
    call["id"] = "toolu_advisor"
    failed = {"type": "tool_result", "tool_use_id": "toolu_advisor", "is_error": True,
              "content": "agent failed"}
    path = write_transcript(
        tmp_path,
        [
            user("fix it"),
            assistant(tool_use("Bash", command="ls")),
            tool_result(),
            assistant(call),
            {"type": "user", "message": {"content": [failed]}},
        ],
    )
    out = run_hook("stop", {"transcript_path": path, "stop_hook_active": False})
    assert out["decision"] == "block"


def test_non_opus_advisor_call_does_not_count(tmp_path):
    # Even if the denied call's result were written without is_error.
    call = tool_use("Agent", subagent_type="opus-advisor", model="haiku", prompt="check")
    path = write_transcript(
        tmp_path,
        [
            user("fix it"),
            assistant(tool_use("Bash", command="ls")),
            tool_result(),
            assistant(call),
            tool_result(),
        ],
    )
    out = run_hook("stop", {"transcript_path": path, "stop_hook_active": False})
    assert out["decision"] == "block"


def test_stop_allows_advisor_after_another_tool_failed(tmp_path):
    bash = tool_use("Bash", command="false")
    bash["id"] = "toolu_bash"
    call = tool_use("advisor")
    call["id"] = "toolu_advisor"
    bash_failed = {"type": "tool_result", "tool_use_id": "toolu_bash", "is_error": True,
                   "content": "Exit code 1"}
    advisor_ok = {"type": "tool_result", "tool_use_id": "toolu_advisor", "content": "READY"}
    path = write_transcript(
        tmp_path,
        [
            user("fix it"),
            assistant(bash),
            {"type": "user", "message": {"content": [bash_failed]}},
            assistant(call),
            {"type": "user", "message": {"content": [advisor_ok]}},
        ],
    )
    assert run_hook("stop", {"transcript_path": path}) is None


# Every result shape Claude Code's own classifier names for the built-in
# advisor, with the verdict the gate must reach after work.
BUILTIN_ADVISOR_RESULTS = [
    ({"type": "advisor_result", "text": "Looks fine.", "stop_reason": "end_turn"}, "allow"),
    ({"type": "advisor_redacted_result", "stop_reason": "end_turn"}, "allow"),
    ({"type": "advisor_tool_result_error", "error_code": "overloaded"}, "block"),
    ({"type": "advisor_result", "stop_reason": "refusal"}, "block"),
    ({"type": "advisor_result", "text": "I can't help.", "stop_reason": "refusal"}, "block"),
    ({"type": "advisor_redacted_result", "stop_reason": "refusal"}, "block"),
]


@pytest.mark.parametrize(("content", "verdict"), BUILTIN_ADVISOR_RESULTS)
def test_stop_gate_on_each_builtin_advisor_result(tmp_path, content, verdict):
    call = {"type": "server_tool_use", "id": "srvtoolu_1", "name": "advisor", "input": {}}
    result = {"type": "advisor_tool_result", "tool_use_id": "srvtoolu_1", "content": content}
    path = write_transcript(
        tmp_path,
        [
            user("fix it"),
            assistant(tool_use("Edit", file_path="a.py")),
            tool_result(),
            assistant(call, result),
        ],
    )
    out = run_hook("stop", {"transcript_path": path, "stop_hook_active": False})
    assert (out or {}).get("decision", "allow") == verdict


def test_compaction_summary_does_not_hide_earlier_work(tmp_path):
    summary = {"type": "user", "isCompactSummary": True, "isVisibleInTranscriptOnly": True,
               "uuid": uuid.uuid4().hex,
               "message": {"content": "This session is being continued from an earlier one"}}
    path = write_transcript(
        tmp_path,
        [
            user("fix it"),
            assistant(tool_use("Edit", file_path="a.py")),
            tool_result(),
            summary,
            assistant({"type": "text", "text": "done"}),
        ],
    )
    out = run_hook("stop", {"transcript_path": path, "stop_hook_active": False})
    assert out["decision"] == "block"


def test_subagent_prompt_does_not_hide_earlier_work(tmp_path):
    worker_prompt = {**user("read a.py and report"), "isSidechain": True}
    path = write_transcript(
        tmp_path,
        [
            user("fix it"),
            assistant(tool_use("Edit", file_path="a.py")),
            tool_result(),
            assistant(tool_use("Agent", subagent_type="pstack-worker", prompt="read a.py")),
            worker_prompt,
            {**assistant(tool_use("Read", file_path="a.py")), "isSidechain": True},
            assistant({"type": "text", "text": "done"}),
        ],
    )
    out = run_hook("stop", {"transcript_path": path, "stop_hook_active": False})
    assert out["decision"] == "block"


def test_background_notification_does_not_hide_earlier_work(tmp_path):
    notice = {**user("<task-notification>worker finished</task-notification>"),
              "origin": {"kind": "task-notification"}}
    path = write_transcript(
        tmp_path,
        [
            user("fix it"),
            assistant(tool_use("Edit", file_path="a.py")),
            tool_result(),
            notice,
            assistant({"type": "text", "text": "done"}),
        ],
    )
    out = run_hook("stop", {"transcript_path": path, "stop_hook_active": False})
    assert out["decision"] == "block"


def test_message_typed_by_a_person_starts_a_new_turn(tmp_path):
    typed = {**user("thanks, what's next?"), "origin": {"kind": "human"}}
    path = write_transcript(
        tmp_path,
        [
            user("fix it"),
            assistant(tool_use("Edit", file_path="a.py")),
            tool_result(),
            typed,
            assistant({"type": "text", "text": "the roadmap"}),
        ],
    )
    out = run_hook("stop", {"transcript_path": path, "stop_hook_active": False})
    assert (out or {}).get("decision", "allow") == "allow"


def test_subagents_own_steps_do_not_undo_the_advisor_call(tmp_path):
    path = write_transcript(
        tmp_path,
        [
            user("fix it"),
            assistant(tool_use("Edit", file_path="a.py")),
            tool_result(),
            assistant(tool_use("advisor")),
            {**assistant(tool_use("Bash", command="pytest")), "isSidechain": True},
            tool_result(),
            assistant({"type": "text", "text": "done"}),
        ],
    )
    out = run_hook("stop", {"transcript_path": path, "stop_hook_active": False})
    assert (out or {}).get("decision", "allow") == "allow"


def test_stop_allows_after_advisor_tool(tmp_path):
    path = write_transcript(
        tmp_path,
        [
            user("fix it"),
            assistant(tool_use("Edit", file_path="a.py")),
            tool_result(),
            assistant({"type": "server_tool_use", "name": "advisor", "input": {}}),
        ],
    )
    assert run_hook("stop", {"transcript_path": path}) is None


def test_stop_blocks_work_done_after_the_advisor(tmp_path):
    path = write_transcript(
        tmp_path,
        [
            user("fix it"),
            assistant(tool_use("Agent", subagent_type="opus-advisor", prompt="check")),
            tool_result(),
            assistant(tool_use("Bash", command="rm -rf build")),
            tool_result(),
        ],
    )
    assert run_hook("stop", {"transcript_path": path})["decision"] == "block"


def test_stop_allows_bookkeeping_after_the_advisor(tmp_path):
    path = write_transcript(
        tmp_path,
        [
            user("fix it"),
            assistant(tool_use("Edit", file_path="a.py")),
            tool_result(),
            assistant(tool_use("advisor")),
            tool_result(),
            assistant(tool_use("TodoWrite", todos=[])),
            tool_result(),
        ],
    )
    assert run_hook("stop", {"transcript_path": path}) is None


def test_stop_ignores_turns_without_tool_work(tmp_path):
    path = write_transcript(tmp_path, [user("thanks"), assistant({"type": "text", "text": "np"})])
    assert run_hook("stop", {"transcript_path": path}) is None


def test_stop_only_counts_the_current_turn(tmp_path):
    path = write_transcript(
        tmp_path,
        [
            user("first"),
            assistant(tool_use("Agent", subagent_type="opus-advisor", prompt="check")),
            tool_result(),
            user("second"),
            assistant(tool_use("Bash", command="ls")),
            tool_result(),
        ],
    )
    assert run_hook("stop", {"transcript_path": path})["decision"] == "block"


def test_stop_relayed_meta_message_does_not_hide_earlier_work(tmp_path):
    """A system-written (isMeta) entry never starts a turn, so work before it still counts."""
    relayed = {**user("<relay>do the next thing</relay>"), "isMeta": True}
    path = write_transcript(
        tmp_path,
        [
            user("first"),
            assistant(tool_use("Edit", file_path="a.py")),
            tool_result(),
            relayed,
            assistant({"type": "text", "text": "done"}),
        ],
    )
    assert run_hook("stop", {"transcript_path": path})["decision"] == "block"


def test_stop_mid_turn_reminder_does_not_hide_work(tmp_path):
    reminder = {**user("<system-reminder>note</system-reminder>"), "isMeta": True}
    path = write_transcript(
        tmp_path,
        [user("fix it"), assistant(tool_use("Edit", file_path="a.py")), tool_result(), reminder,
         assistant({"type": "text", "text": "done"})],
    )
    assert run_hook("stop", {"transcript_path": path})["decision"] == "block"


def test_stop_read_only_turn_needs_no_advisor(tmp_path):
    path = write_transcript(
        tmp_path,
        [user("what does main.py do?"), assistant(tool_use("Read", file_path="main.py")),
         tool_result(), assistant(tool_use("Grep", pattern="def ")), tool_result(),
         assistant({"type": "text", "text": "It starts the app."})],
    )
    assert run_hook("stop", {"transcript_path": path}) is None


def test_stop_turn_that_only_asks_needs_no_advisor(tmp_path):
    path = write_transcript(
        tmp_path,
        [user("set it up"), assistant(tool_use("AskUserQuestion", questions=[])), tool_result()],
    )
    assert run_hook("stop", {"transcript_path": path}) is None


def test_stop_loaded_skill_text_does_not_split_the_turn(tmp_path):
    skill_text = {**user("skill body"), "isMeta": True, "sourceToolUseID": "toolu_1"}
    path = write_transcript(
        tmp_path,
        [
            user("go"),
            assistant(tool_use("advisor")),
            tool_result(),
            assistant(tool_use("Skill", skill="tdd")),
            skill_text,
            assistant({"type": "text", "text": "done"}),
        ],
    )
    assert run_hook("stop", {"transcript_path": path}) is None


def stop(path, active=False, session=None):
    event = {"transcript_path": path, "stop_hook_active": active}
    event["session_id"] = session or uuid.uuid4().hex
    return run_hook("stop", event)


def advisor():
    return assistant(tool_use("advisor"))


def block_feedback(reason, shape):
    """The Stop hook's block reason as Claude Code writes it back to the transcript."""
    if shape == "attachment":
        return {
            "type": "attachment",
            "attachment": {
                "type": "hook_blocking_error",
                "hookName": "Stop",
                "blockingError": {"blockingError": reason, "command": "workflow_rules.py stop"},
            },
        }
    if shape == "user-unprefixed":
        return user(reason)
    entry = user(f"Stop hook feedback:\n{reason}")
    return {**entry, "isMeta": True} if shape == "user" else entry


# The gate must not depend on how Claude Code writes the reason back, so every
# shape, including one that reads exactly like a typed prompt, is covered.
SHAPES = pytest.mark.parametrize("shape", ["attachment", "user", "user-plain", "user-unprefixed"])


@SHAPES
def test_stop_rechecks_work_done_after_a_fix_first(tmp_path, shape):
    """Work on the advisor's FIX FIRST is reviewed again, even on Claude Code's second Stop."""
    session = uuid.uuid4().hex
    turn = [user("go"), assistant(tool_use("Bash", command="ls")), tool_result()]
    out = stop(write_transcript(tmp_path, turn), session=session)
    assert out["decision"] == "block"
    turn += [block_feedback(out["reason"], shape), advisor(), tool_result()]
    turn += [assistant(tool_use("Edit", file_path="a.py")), tool_result()]
    out = stop(write_transcript(tmp_path, turn), active=True, session=session)
    assert out["decision"] == "block"
    turn += [block_feedback(out["reason"], shape), advisor(), tool_result()]
    assert stop(write_transcript(tmp_path, turn), active=True, session=session) is None


@SHAPES
def test_stop_ignoring_the_block_does_not_end_the_turn(tmp_path, shape):
    """Answering the block with no advisor call is still blocked: the reason doesn't start a turn."""
    session = uuid.uuid4().hex
    turn = [user("go"), assistant(tool_use("Bash", command="ls")), tool_result()]
    out = stop(write_transcript(tmp_path, turn), session=session)
    turn += [block_feedback(out["reason"], shape), assistant({"type": "text", "text": "done"})]
    assert stop(write_transcript(tmp_path, turn), active=True, session=session)["decision"] == "block"


@SHAPES
def test_stop_blocks_at_most_three_times_per_turn(tmp_path, shape):
    session = uuid.uuid4().hex
    turn = [user("go")]
    outs = []
    for _ in range(4):
        turn += [assistant(tool_use("Bash", command="ls")), tool_result()]
        out = stop(write_transcript(tmp_path, turn), active=bool(outs), session=session)
        outs.append(out)
        if out:
            turn.append(block_feedback(out["reason"], shape))
        turn += [advisor(), tool_result()]
    assert [o and o["decision"] for o in outs] == ["block", "block", "block", None]


def test_prompt_opening_like_block_reason_is_an_ordinary_prompt(tmp_path):
    """A typed prompt that happens to open like the block reason starts a turn like any other."""
    path = write_transcript(
        tmp_path,
        [
            user("first"),
            assistant(tool_use("Bash", command="ls")),
            tool_result(),
            user("Stop hook feedback: what does this mean?"),
            assistant({"type": "text", "text": "It means..."}),
        ],
    )
    assert stop(path) is None


def test_stop_rewritten_transcript_falls_back_to_the_whole_transcript(tmp_path):
    """If the stored turn start is gone (as after compaction), the re-check widens, never narrows."""
    session = uuid.uuid4().hex
    turn = [user("earlier"), assistant({"type": "text", "text": "hi"}), user("go")]
    turn += [assistant(tool_use("Edit", file_path="a.py")), tool_result()]
    out = stop(write_transcript(tmp_path, turn), session=session)
    assert out["decision"] == "block"
    rewritten = [user("summary of earlier work"), assistant(tool_use("Edit", file_path="a.py"))]
    rewritten += [tool_result(), block_feedback(out["reason"], "user-unprefixed")]
    rewritten += [assistant({"type": "text", "text": "done"})]
    out = stop(write_transcript(tmp_path, rewritten), active=True, session=session)
    assert out["decision"] == "block"


def test_stop_cap_resets_on_a_new_turn(tmp_path):
    session = uuid.uuid4().hex
    turn = [user("first")]
    for n in range(3):
        turn += [assistant(tool_use("Bash", command="ls")), tool_result()]
        stop(write_transcript(tmp_path, turn), active=n > 0, session=session)
    turn += [user("second"), assistant(tool_use("Bash", command="ls")), tool_result()]
    assert stop(write_transcript(tmp_path, turn), session=session)["decision"] == "block"


def test_stop_advisor_beside_work_in_one_message_does_not_count(tmp_path):
    path = write_transcript(
        tmp_path,
        [
            user("go"),
            assistant(
                tool_use("Bash", command="make"),
                tool_use("Agent", subagent_type="opus-advisor", prompt="check"),
            ),
            tool_result(),
            tool_result(),
        ],
    )
    assert stop(path)["decision"] == "block"


def test_stop_reads_one_message_split_across_entries(tmp_path):
    """Claude Code writes each parallel tool call of one message as its own entry."""
    msg = {"id": "msg_1"}
    work = {"type": "assistant", "message": {**msg, "content": [tool_use("Bash", command="make")]}}
    adv = {
        "type": "assistant",
        "message": {
            **msg,
            "content": [tool_use("Agent", subagent_type="opus-advisor", prompt="check")],
        },
    }
    path = write_transcript(tmp_path, [user("go"), work, adv, tool_result(), tool_result()])
    assert stop(path)["decision"] == "block"


def test_stop_without_counter_falls_back_to_one_block(tmp_path):
    """If the counter can't be stored, Claude Code's own one-shot guard still prevents a loop."""
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    (tmp / f"claude-workflow-hooks-{os.getuid()}").write_text("a file where the counter dir should be")
    path = write_transcript(tmp_path, [user("go"), assistant(tool_use("Bash", command="ls"))])
    env = {**CLOUD, "TMPDIR": str(tmp)}
    for active, expect in ((False, "block"), (True, None)):
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "stop"],
            input=json.dumps({"transcript_path": path, "stop_hook_active": active, "session_id": "s"}),
            capture_output=True,
            text=True,
            env=env,
        )
        out = json.loads(proc.stdout) if proc.stdout.strip() else None
        assert (out and out["decision"]) == expect


def test_stop_refuses_a_shared_or_linked_state_dir(tmp_path):
    """Another user's or a world-writable counter dir is not trusted: fall back to one block."""
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    target = tmp_path / "elsewhere"
    target.mkdir()
    (tmp / f"claude-workflow-hooks-{os.getuid()}").symlink_to(target)
    path = write_transcript(tmp_path, [user("go"), assistant(tool_use("Bash", command="ls"))])
    env = {**CLOUD, "TMPDIR": str(tmp)}
    for active, expect in ((False, "block"), (True, None)):
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "stop"],
            input=json.dumps({"transcript_path": path, "stop_hook_active": active, "session_id": "s"}),
            capture_output=True,
            text=True,
            env=env,
        )
        out = json.loads(proc.stdout) if proc.stdout.strip() else None
        assert (out and out["decision"]) == expect
    assert list(target.iterdir()) == []  # nothing written through the link


def test_hooks_do_nothing_outside_cloud_sessions(tmp_path):
    """The GitHub Actions review jobs run Claude Code in this repo; they must be untouched."""
    path = write_transcript(tmp_path, [user("go"), assistant(tool_use("Bash", command="ls"))])
    assert run_hook("prompt", {"prompt": "hi"}, env=NOT_CLOUD) is None
    assert run_hook("subagent", agent_call(subagent_type="Explore"), env=NOT_CLOUD) is None
    assert run_hook("stop", {"transcript_path": path}, env=NOT_CLOUD) is None
    in_actions = {**CLOUD, "GITHUB_ACTIONS": "true"}
    assert run_hook("prompt", {"prompt": "hi"}, env=in_actions) is None
    assert run_hook("stop", {"transcript_path": path}, env=in_actions) is None


def test_bad_input_allows():
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "stop"],
        input="not json",
        capture_output=True,
        text=True,
        env=CLOUD,
    )
    assert proc.returncode == 0
    assert proc.stdout == ""


def test_agents_trusted_as_sonnet_pin_sonnet():
    """Every agent the guard lets through without a model must pin Sonnet in its file."""
    sys.path.insert(0, str(SCRIPT.parent))
    try:
        import workflow_rules
    finally:
        sys.path.pop(0)
    agents_dir = SCRIPT.parent.parent / "agents"
    for name in workflow_rules.SONNET_AGENTS:
        text = (agents_dir / f"{name}.md").read_text()
        front = text.split("---")[1]
        assert "\nmodel: sonnet\n" in front, f"{name}.md does not pin model: sonnet"


def test_workflow_tool_is_denied_and_matched():
    # A Workflow script starts its own agents, which this gate never sees, so
    # it would get round the Sonnet-only rule. It is denied, and the settings
    # route it to the gate.
    assert denied(run_hook("subagent", {"tool_name": "Workflow", "tool_input": {"script": "x"}}))
    assert run_hook("subagent", {"tool_name": "Bash", "tool_input": {"command": "ls"}}) is None
    settings_path = Path(__file__).resolve().parent.parent / ".claude" / "settings.json"
    settings = json.loads(settings_path.read_text())
    matchers = [m["matcher"] for m in settings["hooks"]["PreToolUse"]]
    assert any(re.fullmatch(m, "Workflow") for m in matchers)
    assert any(re.fullmatch(m, "Agent") for m in matchers)


# ---- Playbook gate (design v18, sections 2 to 5). The gate, marker and reset
# lines run from .claude/settings.json as written, as ["sh", "-c", line].

REPO = SCRIPT.parents[2]
SETTINGS = REPO / ".claude" / "settings.json"
PLAYBOOK_LINE_START = '[ "${CLAUDE_CODE_REMOTE:-}" != true ]'
def _gate_line():
    """The real PreToolUse gate line from settings.json, so the shell tests run what ships."""
    for group in json.loads(SETTINGS.read_text())["hooks"]["PreToolUse"]:
        for hook in group.get("hooks", []):
            if group.get("matcher") == ".*" and hook.get("command", "").startswith(PLAYBOOK_LINE_START):
                return hook["command"]
    raise AssertionError("settings.json has no playbook gate line")


GATE_LINE = _gate_line()
RESET_PLAYBOOK = 'rm -f "$HOME"/.claude/pstack-gate/playbook-*-main-*'
RESET_ALL = 'rm -f "$HOME"/.claude/pstack-gate/*'
ALLOWED = [
    "Read", "Grep", "Glob", "LS", "Skill", "ToolSearch", "TodoWrite", "TaskCreate",
    "TaskUpdate", "TaskList", "TaskGet", "ReadNotifications", "AskUserQuestion",
    "ExitPlanMode", "advisor",
]
ACTING = ["Bash", "Edit", "Write", "Agent", "WebFetch", "ScheduleWakeup", "mcp__github__create_issue"]
COMMIT = "c" * 40
SESSION = "sess-1"
PLAYBOOK = b"# playbook\nstep one\nstep two\n"


def playbook_hooks():
    """(event, matcher, command) for each hook line the playbook gate adds to settings.json."""
    settings = json.loads(SETTINGS.read_text())
    found = []
    for event, groups in settings["hooks"].items():
        for group in groups:
            for hook in group.get("hooks", []):
                command = hook.get("command", "")
                if command.startswith(PLAYBOOK_LINE_START):
                    found.append((event, group.get("matcher"), command))
    return found


def command_for(event, matcher):
    matches = [cmd for ev, m, cmd in playbook_hooks() if ev == event and m == matcher]
    assert len(matches) == 1, f"settings.json needs one {event} hook for matcher {matcher!r}"
    return matches[0]


def checkout_pin():
    text = (REPO / ".claude" / "hooks" / "session-start.sh").read_text()
    return re.search(r'^bundle_sha="([0-9a-f]{40})"$', text, re.M).group(1)


def playbook_env(home, **extra):
    env = {**CLOUD, "HOME": str(home), "CLAUDE_PROJECT_DIR": str(REPO), "TMPDIR": STATE_DIR}
    env.pop("PLAYBOOK_GATE", None)
    return {**env, **extra}


def make_bundle(home, commit, boot=b"# boot\n"):
    bundle = home / ".claude" / "skills" / ".pstack-gate-boot" / commit
    (bundle / "playbooks").mkdir(parents=True)
    (bundle / "boot.md").write_bytes(boot)
    (bundle / "boot.sha256").write_text(hashlib.sha256(boot).hexdigest())
    (bundle / "playbooks" / "investigation.md").write_bytes(PLAYBOOK)
    return bundle


def read_event(path, session=SESSION, agent=None):
    """A PostToolUse(Read) payload for a full read of path, shaped as the probe captured it."""
    text = Path(path).read_text()
    count = len(text.splitlines())
    event = {
        "hook_event_name": "PostToolUse",
        "tool_name": "Read",
        "session_id": session,
        "tool_input": {"file_path": str(path)},
        "tool_response": {
            "type": "text",
            "file": {"filePath": str(path), "content": text, "numLines": count,
                     "startLine": 1, "totalLines": count},
        },
    }
    if agent is not None:
        event["agent_id"] = agent
    return event


def bash_event(session=SESSION, agent=None):
    event = {"tool_name": "Bash", "tool_input": {"command": "ls"}, "session_id": session}
    if agent is not None:
        event["agent_id"] = agent
    return event


def run_raw(argv, stdin=b"", env=None):
    """Run argv with bytes stdin; stdout and stderr come back as text."""
    proc = subprocess.run(argv, input=stdin, capture_output=True, timeout=60, env=env)
    proc.stdout = proc.stdout.decode(errors="replace")
    proc.stderr = proc.stderr.decode(errors="replace")
    return proc


def run_shell(line, env, stdin=b""):
    return run_raw(["sh", "-c", line], stdin=stdin, env=env)


def record_read(home, event, **extra):
    proc = run_raw(
        [sys.executable, str(SCRIPT), "marker"],
        json.dumps(event).encode(),
        playbook_env(home, **extra),
    )
    assert proc.returncode == 0, proc.stderr
    return proc


def gate(home, event, **extra):
    proc = run_raw(
        [sys.executable, str(SCRIPT), "gate"],
        json.dumps(event).encode(),
        playbook_env(home, **extra),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout) if proc.stdout.strip() else None


def gate_reason(out):
    return out["hookSpecificOutput"]["permissionDecisionReason"]


def read_boot(home, bundle, **kw):
    return record_read(home, read_event(bundle / "boot.md", **kw))


def read_playbook(home, bundle, **kw):
    return record_read(home, read_event(bundle / "playbooks" / "investigation.md", **kw))


def marker_files(home):
    folder = home / ".claude" / "pstack-gate"
    return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []


@pytest.mark.parametrize("tool", ALLOWED)
def test_gate_lets_allowlisted_tools_run_before_any_read(tmp_path, tool):
    assert gate(tmp_path, {"tool_name": tool, "tool_input": {}, "session_id": SESSION}) is None


@pytest.mark.parametrize("tool", ACTING)
def test_gate_denies_acting_tools_before_any_read(tmp_path, tool):
    assert denied(gate(tmp_path, {"tool_name": tool, "tool_input": {}, "session_id": SESSION}))


def test_gate_denies_with_only_the_boot_read(tmp_path):
    bundle = make_bundle(tmp_path, COMMIT)
    read_boot(tmp_path, bundle)
    assert denied(gate(tmp_path, bash_event()))


def test_gate_denies_with_only_the_playbook_read(tmp_path):
    bundle = make_bundle(tmp_path, COMMIT)
    read_playbook(tmp_path, bundle)
    assert denied(gate(tmp_path, bash_event()))


def test_gate_allows_once_boot_and_playbook_are_read(tmp_path):
    bundle = make_bundle(tmp_path, COMMIT)
    assert denied(gate(tmp_path, bash_event()))
    read_boot(tmp_path, bundle)
    read_playbook(tmp_path, bundle)
    assert gate(tmp_path, bash_event()) is None


def test_markers_are_per_agent(tmp_path):
    bundle = make_bundle(tmp_path, COMMIT)
    read_boot(tmp_path, bundle, agent="helper-1")
    read_playbook(tmp_path, bundle, agent="helper-1")
    assert gate(tmp_path, bash_event(agent="helper-1")) is None
    assert denied(gate(tmp_path, bash_event(agent="helper-2")))
    assert denied(gate(tmp_path, bash_event()))


def test_markers_are_per_session(tmp_path):
    bundle = make_bundle(tmp_path, COMMIT)
    read_boot(tmp_path, bundle, session="sess-a")
    read_playbook(tmp_path, bundle, session="sess-a")
    assert gate(tmp_path, bash_event(session="sess-a")) is None
    assert denied(gate(tmp_path, bash_event(session="sess-b")))


def test_boot_and_playbook_from_different_pins_do_not_allow(tmp_path):
    old = make_bundle(tmp_path, "1" * 40)
    new = make_bundle(tmp_path, "2" * 40)
    read_boot(tmp_path, old)
    read_playbook(tmp_path, new)
    assert denied(gate(tmp_path, bash_event()))
    read_playbook(tmp_path, old)
    assert gate(tmp_path, bash_event()) is None


@pytest.mark.parametrize("session", [None, "", "   ", 7, ["sess-1"], "absent"])
def test_missing_session_id_denies_acting_tools(tmp_path, session):
    event = {"tool_name": "Bash", "tool_input": {"command": "ls"}}
    if session != "absent":
        event["session_id"] = session
    assert denied(gate(tmp_path, event))


def test_missing_session_id_still_lets_reads_run(tmp_path):
    assert gate(tmp_path, {"tool_name": "Read", "tool_input": {"file_path": "x"}}) is None


def test_gate_deny_names_the_checkout_bundle_files(tmp_path):
    bundle = make_bundle(tmp_path, checkout_pin())
    reason = gate_reason(gate(tmp_path, bash_event()))
    assert str(bundle / "boot.md") in reason
    assert str(bundle / "playbooks") in reason
    assert "stop retrying" in reason


def test_gate_deny_names_each_playbook_file_by_absolute_path(tmp_path):
    bundle = make_bundle(tmp_path, checkout_pin())
    (bundle / "playbooks" / "feature.md").write_bytes(PLAYBOOK)
    reason = gate_reason(gate(tmp_path, bash_event()))
    assert str(bundle / "playbooks" / "feature.md") in reason
    assert str(bundle / "playbooks" / "investigation.md") in reason


def test_gate_deny_names_only_the_playbook_when_this_pins_boot_is_read(tmp_path):
    bundle = make_bundle(tmp_path, checkout_pin())
    read_boot(tmp_path, bundle)
    reason = gate_reason(gate(tmp_path, bash_event()))
    assert str(bundle / "playbooks" / "investigation.md") in reason
    assert str(bundle / "boot.md") not in reason


def test_gate_deny_names_boot_when_only_another_pins_boot_is_read(tmp_path):
    bundle = make_bundle(tmp_path, checkout_pin())
    other = make_bundle(tmp_path, "5" * 40)
    read_boot(tmp_path, other)
    reason = gate_reason(gate(tmp_path, bash_event()))
    assert str(bundle / "boot.md") in reason
    assert str(bundle / "playbooks" / "investigation.md") in reason


def test_rules_say_boot_is_read_once_per_session_and_playbook_per_message():
    context = run_hook("prompt", {"prompt": "hi"})["hookSpecificOutput"]["additionalContext"]
    assert "once per session" in context
    assert "after each new user message" in context
    assert "boot.md" in context
    assert "playbook" in context
    assert "compaction or clear" in context


def test_gate_deny_without_a_bundle_says_new_session_or_escape(tmp_path):
    reason = gate_reason(gate(tmp_path, bash_event()))
    assert "start a new session" in reason
    assert "PLAYBOOK_GATE=off" in reason


def test_gate_deny_names_the_newest_bundle_when_the_checkout_pin_is_not_built(tmp_path):
    older = make_bundle(tmp_path, "3" * 40)
    newer = make_bundle(tmp_path, "4" * 40)
    os.utime(older / "boot.sha256", (1000, 1000))
    os.utime(newer / "boot.sha256", (2000, 2000))
    reason = gate_reason(gate(tmp_path, bash_event()))
    assert str(newer / "boot.md") in reason
    assert str(older) not in reason


def _offset_boot(home, bundle):
    event = read_event(bundle / "boot.md")
    file = event["tool_response"]["file"]
    file["startLine"], file["numLines"], file["totalLines"] = 5, 7, 7  # only the start line is wrong
    event["tool_input"].update(offset=5, limit=3)
    return event


def _token_capped_playbook(home, bundle):
    event = read_event(bundle / "playbooks" / "investigation.md")
    file = event["tool_response"]["file"]
    file["truncatedByTokenCap"] = True  # only the token cap is wrong
    return event


def _partial_playbook(home, bundle):
    event = read_event(bundle / "playbooks" / "investigation.md")
    file = event["tool_response"]["file"]
    file["numLines"] = file["totalLines"] - 1  # only the shown count is wrong
    return event


def _non_int_boot(home, bundle):
    event = read_event(bundle / "boot.md")
    file = event["tool_response"]["file"]
    file["totalLines"] = float(file["totalLines"])  # equal in value: only the type is wrong
    return event


def _empty_playbook(home, bundle):
    path = bundle / "playbooks" / "empty.md"
    path.write_bytes(b"")
    return read_event(path)


def _hash_mismatch_boot(home, bundle):
    (bundle / "boot.md").write_bytes(b"# edited\n")
    return read_event(bundle / "boot.md")


def _outside_bundle(home, bundle):
    loose = home / "loose"
    loose.mkdir()
    (loose / "boot.md").write_bytes(b"# boot\n")
    (loose / "boot.sha256").write_text(hashlib.sha256(b"# boot\n").hexdigest())
    return read_event(loose / "boot.md")


def _symlink_out_of_playbooks(home, bundle):
    outside = home / "outside.md"
    outside.write_bytes(PLAYBOOK)
    link = bundle / "playbooks" / "linked.md"
    link.symlink_to(outside)
    return read_event(link)


def _non_commit_folder(home, bundle):
    other = home / ".claude" / "skills" / ".pstack-gate-boot" / "notes" / "playbooks"
    other.mkdir(parents=True)
    (other / "x.md").write_bytes(PLAYBOOK)
    return read_event(other / "x.md")


def _text_file_in_playbooks(home, bundle):
    path = bundle / "playbooks" / "notes.txt"
    path.write_bytes(PLAYBOOK)
    return read_event(path)


def _errored_boot(home, bundle):
    event = read_event(bundle / "boot.md")
    event["tool_response"] = "File does not exist."
    return event


UNCOUNTED_READS = {
    "offset": _offset_boot,
    "token_cap": _token_capped_playbook,
    "partial": _partial_playbook,
    "non_int": _non_int_boot,
    "empty": _empty_playbook,
    "hash_mismatch": _hash_mismatch_boot,
    "outside": _outside_bundle,
    "symlink_out": _symlink_out_of_playbooks,
    "other_folder": _non_commit_folder,
    "not_markdown": _text_file_in_playbooks,
    "error": _errored_boot,
}


@pytest.mark.parametrize("case", sorted(UNCOUNTED_READS))
def test_reads_that_do_not_count_write_no_marker(tmp_path, case):
    bundle = make_bundle(tmp_path, COMMIT)
    record_read(tmp_path, UNCOUNTED_READS[case](tmp_path, bundle))
    assert marker_files(tmp_path) == []
    assert denied(gate(tmp_path, bash_event()))


@pytest.mark.parametrize(
    "case", ["offset", "token_cap", "partial", "non_int", "empty", "hash_mismatch", "error"]
)
def test_uncounted_boot_or_playbook_read_says_why_on_one_stderr_line(tmp_path, case):
    bundle = make_bundle(tmp_path, COMMIT)
    proc = record_read(tmp_path, UNCOUNTED_READS[case](tmp_path, bundle))
    lines = proc.stderr.strip().splitlines()
    assert len(lines) == 1 and "not counted" in lines[0], proc.stderr


def test_marker_takes_the_path_from_tool_input_not_the_response_file_path(tmp_path):
    """The probe showed tool_response.file.filePath can keep a literal ~ while tool_input is expanded."""
    bundle = make_bundle(tmp_path, COMMIT)
    boot = read_event(bundle / "boot.md")
    boot["tool_response"]["file"]["filePath"] = f"~/.claude/skills/.pstack-gate-boot/{COMMIT}/boot.md"
    playbook = read_event(bundle / "playbooks" / "investigation.md")
    playbook["tool_response"]["file"]["filePath"] = (
        f"~/.claude/skills/.pstack-gate-boot/{COMMIT}/playbooks/investigation.md"
    )
    record_read(tmp_path, boot)
    record_read(tmp_path, playbook)
    assert any(name.startswith("boot-") for name in marker_files(tmp_path))
    assert any(name.startswith("playbook-") for name in marker_files(tmp_path))
    assert gate(tmp_path, bash_event()) is None


def test_marker_expands_a_literal_tilde_in_tool_input(tmp_path):
    bundle = make_bundle(tmp_path, COMMIT)
    event = read_event(bundle / "boot.md")
    event["tool_input"]["file_path"] = f"~/.claude/skills/.pstack-gate-boot/{COMMIT}/boot.md"
    record_read(tmp_path, event)
    assert any(name.startswith("boot-") for name in marker_files(tmp_path))


def test_only_a_read_call_records_a_marker(tmp_path):
    bundle = make_bundle(tmp_path, COMMIT)
    event = {**read_event(bundle / "boot.md"), "tool_name": "Grep"}
    record_read(tmp_path, event)
    assert marker_files(tmp_path) == []


def test_full_reads_of_other_files_are_silent(tmp_path):
    other = tmp_path / "notes.md"
    other.write_text("hi\n")
    proc = record_read(tmp_path, read_event(other))
    assert proc.stderr == ""
    assert marker_files(tmp_path) == []


def test_marker_without_session_id_writes_nothing_and_says_so(tmp_path):
    bundle = make_bundle(tmp_path, COMMIT)
    event = read_event(bundle / "boot.md")
    del event["session_id"]
    proc = record_read(tmp_path, event)
    assert marker_files(tmp_path) == []
    assert "session_id" in proc.stderr


def test_marker_write_failure_says_why_and_exits_zero(tmp_path):
    bundle = make_bundle(tmp_path, COMMIT)
    (tmp_path / ".claude" / "pstack-gate").write_text("not a folder")
    proc = record_read(tmp_path, read_event(bundle / "boot.md"))
    assert "could not record" in proc.stderr


def test_marker_mode_exits_zero_on_bad_input(tmp_path):
    proc = run_raw([sys.executable, str(SCRIPT), "marker"], b"not json", playbook_env(tmp_path))
    assert proc.returncode == 0


@pytest.mark.parametrize("stdin", [b"not json", b"[]", b"\xff\xfe"])
def test_gate_shell_line_exits_2_with_the_message_on_bad_input(tmp_path, stdin):
    proc = run_shell(GATE_LINE, playbook_env(tmp_path), stdin=stdin)
    assert proc.returncode == 2
    assert "playbook gate failed; set PLAYBOOK_GATE=off" in proc.stderr


def _no_python_env(tmp_path):
    """A shell, cat and grep only: no python3 and no timeout, as on a container without them."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("sh", "cat", "grep"):
        os.symlink(shutil.which(name), bin_dir / name)
    return playbook_env(tmp_path, PATH=str(bin_dir))


def test_read_only_tool_is_allowed_when_python_and_timeout_are_missing(tmp_path):
    read = {"tool_name": "Read", "tool_input": {"file_path": "x"}, "session_id": SESSION}
    proc = run_shell(command_for("PreToolUse", ".*"), _no_python_env(tmp_path),
                     stdin=json.dumps(read).encode())
    assert proc.returncode == 0, proc.stderr
    assert "playbook gate failed" not in proc.stderr


def test_acting_tool_is_denied_when_python_and_timeout_are_missing(tmp_path):
    proc = run_shell(command_for("PreToolUse", ".*"), _no_python_env(tmp_path),
                     stdin=json.dumps(bash_event()).encode())
    assert proc.returncode == 2
    assert "playbook gate failed; set PLAYBOOK_GATE=off" in proc.stderr


def test_gate_shell_line_exits_2_when_the_gate_hangs(tmp_path):
    fake = tmp_path / "fakebin"
    fake.mkdir()
    (fake / "python3").write_text("#!/bin/sh\nexec sleep 60\n")
    (fake / "python3").chmod(0o755)
    env = {**playbook_env(tmp_path), "PATH": f"{fake}{os.pathsep}{os.environ['PATH']}"}
    proc = run_shell(GATE_LINE, env, stdin=b"{}")
    assert proc.returncode == 2
    assert "playbook gate failed" in proc.stderr


def test_gate_shell_line_passes_a_deny_through_with_exit_zero(tmp_path):
    proc = run_shell(GATE_LINE, playbook_env(tmp_path), stdin=json.dumps(bash_event()).encode())
    assert proc.returncode == 0
    assert denied(json.loads(proc.stdout))


def _gate_allowlist():
    spec = importlib.util.spec_from_file_location("workflow_rules_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return sorted(module.GATE_ALLOWED_TOOLS)


def _fake_python(tmp_path, body):
    """An env whose python3 is a shell script, and the file it touches when run."""
    fake = tmp_path / "fakebin"
    fake.mkdir()
    ran = tmp_path / "python-ran"
    (fake / "python3").write_text(f"#!/bin/sh\n: > '{ran}'\n{body}\n")
    (fake / "python3").chmod(0o755)
    return {**playbook_env(tmp_path), "PATH": f"{fake}{os.pathsep}{os.environ['PATH']}"}, ran


def call(tool):
    return json.dumps({"tool_name": tool, "tool_input": {}, "session_id": SESSION}).encode()


@pytest.mark.parametrize("tool", _gate_allowlist())
def test_gate_shell_line_allows_read_only_tools_without_running_python(tmp_path, tool):
    env, ran = _fake_python(tmp_path, "exit 1")
    proc = run_shell(GATE_LINE, env, stdin=call(tool))
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == "" and proc.stderr == ""
    assert not ran.exists()


NOT_ALLOWED = [
    "Bash", "Edit", "Write", "NotebookEdit", "Agent", "Task", "Workflow", "SendMessage",
    "WebFetch", "WebSearch", "NotebookRead", "ScheduleWakeup", "mcp__github__create_issue",
    "ReadX", "XRead", "read", "",
]
TRICKY = {
    "nested_read_after_bash": b'{"tool_name":"Bash","session_id":"s","tool_input":{"tool_name":"Read"}}',
    "no_tool_name": b'{"session_id":"s","tool_input":{}}',
    "quoted_in_a_string": b'{"session_id":"s","tool_input":{"command":"\\"tool_name\\":\\"Read\\""},"tool_name":"Bash"}',
}


@pytest.mark.parametrize(
    "stdin", [call(t) for t in NOT_ALLOWED] + list(TRICKY.values()),
    ids=[t or "blank" for t in NOT_ALLOWED] + list(TRICKY),
)
def test_gate_shell_line_sends_every_other_call_to_the_gate(tmp_path, stdin):
    proc = run_shell(GATE_LINE, playbook_env(tmp_path), stdin=stdin)
    assert proc.returncode == 0, proc.stderr
    assert denied(json.loads(proc.stdout))


def test_gate_shell_line_allows_a_read_while_python_would_hang(tmp_path):
    env, ran = _fake_python(tmp_path, "exec sleep 60")
    start = time.monotonic()
    proc = run_shell(GATE_LINE, env, stdin=call("Read"))
    assert proc.returncode == 0, proc.stderr
    assert time.monotonic() - start < 5
    assert not ran.exists()


def hook_commands():
    settings = json.loads(SETTINGS.read_text())
    return [
        hook["command"]
        for groups in settings["hooks"].values()
        for group in groups
        for hook in group["hooks"]
    ]


def sh_syntax_ok(command):
    return subprocess.run(["sh", "-n", "-c", command], capture_output=True).returncode == 0


@pytest.mark.parametrize("command", hook_commands())
def test_every_hook_command_parses_under_sh(command):
    assert sh_syntax_ok(command)


def test_the_syntax_check_rejects_a_broken_command():
    assert not sh_syntax_ok('case "$x" in Read) exit 0; esac }')


def seed_markers(home):
    folder = home / ".claude" / "pstack-gate"
    folder.mkdir(parents=True)
    names = [
        f"{kind}-{'5' * 32}-{agent}-{COMMIT}"
        for kind in ("boot", "playbook")
        for agent in ("main", "a" * 32)
    ]
    for name in names:
        (folder / name).touch()
    return names


@pytest.mark.parametrize("hook", [("UserPromptSubmit", None), ("PostToolUse", "ReadNotifications")])
def test_new_task_and_read_notice_clear_only_the_main_playbook_markers(tmp_path, hook):
    names = seed_markers(tmp_path)
    proc = run_shell(command_for(*hook), playbook_env(tmp_path))
    assert proc.returncode == 0, proc.stderr
    main_playbook = f"playbook-{'5' * 32}-main-{COMMIT}"
    assert marker_files(tmp_path) == sorted(n for n in names if n != main_playbook)


def test_compact_or_clear_clears_every_marker(tmp_path):
    seed_markers(tmp_path)
    proc = run_shell(command_for("SessionStart", "compact|clear"), playbook_env(tmp_path))
    assert proc.returncode == 0, proc.stderr
    assert marker_files(tmp_path) == []


def test_escape_conditions_exit_zero_without_python(tmp_path):
    hooks = playbook_hooks()
    assert len(hooks) == 5, "settings.json needs the gate, the marker and three reset lines"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    os.symlink(shutil.which("sh"), bin_dir / "sh")
    escapes = {
        "not cloud": {**NOT_CLOUD, "HOME": str(tmp_path), "PATH": str(bin_dir)},
        "github actions": {**CLOUD, "HOME": str(tmp_path), "PATH": str(bin_dir),
                           "GITHUB_ACTIONS": "true"},
        "playbook gate off": {**CLOUD, "HOME": str(tmp_path), "PATH": str(bin_dir),
                              "PLAYBOOK_GATE": "off"},
    }
    for label, env in escapes.items():
        for event, matcher, command in hooks:
            proc = run_shell(command, env, stdin=b"{}")
            assert proc.returncode == 0, (label, event, matcher, proc.stderr)


def test_playbook_gate_off_must_match_exactly_in_the_shell_line(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    os.symlink(shutil.which("sh"), bin_dir / "sh")
    env = {**CLOUD, "HOME": str(tmp_path), "PATH": str(bin_dir), "PLAYBOOK_GATE": "OFF"}
    proc = run_shell(GATE_LINE, env, stdin=b"{}")
    assert proc.returncode == 2
    assert "playbook gate failed" in proc.stderr


@pytest.mark.parametrize("value", ["OFF", "Off", " off", "off "])
def test_playbook_gate_off_is_matched_exactly(tmp_path, value):
    assert denied(gate(tmp_path, bash_event(), PLAYBOOK_GATE=value))


def test_playbook_gate_off_turns_off_only_the_playbook_modes(tmp_path):
    bundle = make_bundle(tmp_path, COMMIT)
    assert gate(tmp_path, bash_event(), PLAYBOOK_GATE="off") is None
    record_read(tmp_path, read_event(bundle / "boot.md"), PLAYBOOK_GATE="off")
    assert marker_files(tmp_path) == []
    out = run_hook(
        "subagent",
        {"tool_name": "Workflow", "tool_input": {"script": "x"}},
        env={**CLOUD, "PLAYBOOK_GATE": "off"},
    )
    assert denied(out)


def test_settings_wire_the_gate_marker_and_reset_lines():
    assert command_for("PostToolUse", "Read").endswith(
        "/.claude/hooks/workflow_rules.py marker || true"
    )
    assert command_for("PostToolUse", "ReadNotifications").endswith(RESET_PLAYBOOK)
    assert command_for("UserPromptSubmit", None).endswith(RESET_PLAYBOOK)
    assert command_for("SessionStart", "compact|clear").endswith(RESET_ALL)


@pytest.mark.parametrize("tool", ["ReadNotifications", "WebFetch", "WebSearch", "NotebookRead",
                                  "ScheduleWakeup"])
def test_stop_gate_treats_these_tools_as_non_work(tmp_path, tool):
    path = write_transcript(
        tmp_path,
        [user("check"), assistant(tool_use(tool)), tool_result(),
         assistant({"type": "text", "text": "done"})],
    )
    assert run_hook("stop", {"transcript_path": path}) is None
