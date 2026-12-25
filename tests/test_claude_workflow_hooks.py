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


# ---- Playbook gate: runs settings.json lines verbatim as ["sh", "-c", line].

REPO = SCRIPT.parents[2]
SETTINGS = REPO / ".claude" / "settings.json"
PLAYBOOK_LINE_START = '[ "${CLAUDE_CODE_REMOTE:-}" != true ]'
ACTING = ["Bash", "Edit", "Write", "Agent", "WebSearch", "ScheduleWakeup", "mcp__github__create_issue"]
COMMIT = "c" * 40
SESSION = "sess-1"
PLAYBOOK = b"# playbook\nstep one\nstep two\n"


def _gate_allowlist():
    spec = importlib.util.spec_from_file_location("workflow_rules_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return sorted(module.GATE_ALLOWED_TOOLS)


ALLOWED = _gate_allowlist()


def playbook_hooks():
    settings = json.loads(SETTINGS.read_text())
    return [
        (event, group.get("matcher"), hook.get("command", ""))
        for event, groups in settings["hooks"].items()
        for group in groups
        for hook in group.get("hooks", [])
        if hook.get("command", "").startswith(PLAYBOOK_LINE_START)
    ]


def command_for(event, matcher):
    matches = [cmd for ev, m, cmd in playbook_hooks() if ev == event and m == matcher]
    assert len(matches) == 1, f"settings.json needs one {event} hook for matcher {matcher!r}"
    return matches[0]


def checkout_pin():
    return re.search(r'^bundle_sha="([0-9a-f]{40})"$', (REPO / ".claude" / "hooks" / "session-start.sh").read_text(), re.M).group(1)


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
    text = Path(path).read_text()
    count = len(text.splitlines())
    event = {
        "hook_event_name": "PostToolUse", "tool_name": "Read", "session_id": session,
        "tool_input": {"file_path": str(path)},
        "tool_response": {"type": "text", "file": {"filePath": str(path), "content": text, "numLines": count, "startLine": 1, "totalLines": count}},
    }
    if agent is not None:
        event["agent_id"] = agent
    return event


def tool_event(tool, session=SESSION, agent=None):
    event = {"tool_name": tool, "tool_input": {"command": "ls"} if tool == "Bash" else {}, "session_id": session}
    if agent is not None:
        event["agent_id"] = agent
    return event


def run_raw(argv, stdin=b"", env=None):
    proc = subprocess.run(argv, input=stdin, capture_output=True, timeout=60, env=env)
    proc.stdout, proc.stderr = proc.stdout.decode(errors="replace"), proc.stderr.decode(errors="replace")
    return proc


def run_gate_line(env, stdin=b""):
    return run_raw(["sh", "-c", command_for("PreToolUse", ".*")], stdin=stdin, env=env)


def _hook(home, mode, event, **extra):
    proc = run_raw([sys.executable, str(SCRIPT), mode], json.dumps(event).encode(), playbook_env(home, **extra))
    assert proc.returncode == 0, proc.stderr
    return proc


def gate(home, event, **extra):
    out = _hook(home, "gate", event, **extra).stdout
    return json.loads(out) if out.strip() else None


def gate_reason(out):
    return out["hookSpecificOutput"]["permissionDecisionReason"]


def marker_files(home):
    folder = home / ".claude" / "pstack-gate"
    return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []


def _bin_dir(tmp_path, names):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in names:
        os.symlink(shutil.which(name), bin_dir / name)
    return str(bin_dir)


def _fake_python(tmp_path, body):
    fake, ran = tmp_path / "fakebin", tmp_path / "python-ran"
    fake.mkdir()
    (fake / "python3").write_text(f"#!/bin/sh\n: > '{ran}'\n{body}\n")
    (fake / "python3").chmod(0o755)
    return {**playbook_env(tmp_path), "PATH": f"{fake}{os.pathsep}{os.environ['PATH']}"}, ran


@pytest.mark.parametrize("tool,expect_deny", [(t, False) for t in ALLOWED] + [(t, True) for t in ACTING])
def test_gate_tool_access_before_any_read(tmp_path, tool, expect_deny):
    out = gate(tmp_path, tool_event(tool))
    assert denied(out) if expect_deny else out is None


@pytest.mark.parametrize("reads", [("boot",), ("playbook",), ("boot", "playbook")])
def test_gate_requires_both_boot_and_playbook(tmp_path, reads):
    bundle = make_bundle(tmp_path, COMMIT)
    assert denied(gate(tmp_path, tool_event("Bash")))
    if "boot" in reads:
        _hook(tmp_path, "marker", read_event(bundle / "boot.md"))
    if "playbook" in reads:
        _hook(tmp_path, "marker", read_event(bundle / "playbooks" / "investigation.md"))
    out = gate(tmp_path, tool_event("Bash"))
    assert out is None if len(reads) == 2 else denied(out)


@pytest.mark.parametrize("field,good,bad", [("agent", "helper-1", ("helper-2", None)), ("session", "sess-a", ("sess-b",))])
def test_markers_are_scoped_per_agent_and_session(tmp_path, field, good, bad):
    bundle = make_bundle(tmp_path, COMMIT)
    kw = {field: good}
    _hook(tmp_path, "marker", read_event(bundle / "boot.md", **kw))
    _hook(tmp_path, "marker", read_event(bundle / "playbooks" / "investigation.md", **kw))
    assert gate(tmp_path, tool_event("Bash", **kw)) is None
    for other in bad:
        assert denied(gate(tmp_path, tool_event("Bash", **{field: other})))


def test_boot_and_playbook_from_different_pins_do_not_allow(tmp_path):
    old, new = make_bundle(tmp_path, "1" * 40), make_bundle(tmp_path, "2" * 40)
    _hook(tmp_path, "marker", read_event(old / "boot.md"))
    _hook(tmp_path, "marker", read_event(new / "playbooks" / "investigation.md"))
    assert denied(gate(tmp_path, tool_event("Bash")))
    _hook(tmp_path, "marker", read_event(old / "playbooks" / "investigation.md"))
    assert gate(tmp_path, tool_event("Bash")) is None


@pytest.mark.parametrize("session", [None, "", "   ", 7, ["sess-1"], "absent"])
def test_missing_session_id_denies_acting_tools_only(tmp_path, session):
    event = {"tool_name": "Bash", "tool_input": {"command": "ls"}}
    if session != "absent":
        event["session_id"] = session
    assert denied(gate(tmp_path, event))
    assert gate(tmp_path, {"tool_name": "Read", "tool_input": {"file_path": "x"}}) is None


def test_gate_deny_messages_match_bundle_state(tmp_path):
    assert "start a new session" in (msg := gate_reason(gate(tmp_path, tool_event("Bash")))) and "PLAYBOOK_GATE=off" in msg
    bundle = make_bundle(tmp_path, checkout_pin())
    (bundle / "playbooks" / "feature.md").write_bytes(PLAYBOOK)
    reason = gate_reason(gate(tmp_path, tool_event("Bash")))
    assert str(bundle / "boot.md") in reason and "stop retrying" in reason
    assert str(bundle / "playbooks" / "feature.md") in reason and str(bundle / "playbooks" / "investigation.md") in reason
    _hook(tmp_path, "marker", read_event(make_bundle(tmp_path, "5" * 40) / "boot.md"))
    assert str(bundle / "boot.md") in gate_reason(gate(tmp_path, tool_event("Bash")))
    _hook(tmp_path, "marker", read_event(bundle / "boot.md"))
    reason = gate_reason(gate(tmp_path, tool_event("Bash")))
    assert str(bundle / "playbooks" / "investigation.md") in reason and str(bundle / "boot.md") not in reason


def test_rules_say_boot_is_read_once_per_session_and_playbook_per_message():
    ctx = run_hook("prompt", {"prompt": "hi"})["hookSpecificOutput"]["additionalContext"]
    for phrase in ("once per session", "after each new user message", "boot.md", "playbook", "compaction or clear"):
        assert phrase in ctx


def test_gate_deny_names_the_newest_bundle_when_the_checkout_pin_is_not_built(tmp_path):
    older, newer = make_bundle(tmp_path, "3" * 40), make_bundle(tmp_path, "4" * 40)
    os.utime(older / "boot.sha256", (1000, 1000))
    os.utime(newer / "boot.sha256", (2000, 2000))
    reason = gate_reason(gate(tmp_path, tool_event("Bash")))
    assert str(newer / "boot.md") in reason and str(older) not in reason


def uncounted_event(case, home, bundle):
    boot, pb = bundle / "boot.md", bundle / "playbooks" / "investigation.md"
    if case in ("offset", "non_int", "error", "token_cap", "partial"):
        event = read_event(pb if case in ("token_cap", "partial") else boot)
        f = event["tool_response"]["file"]
        if case == "offset":
            f["startLine"], f["numLines"], f["totalLines"] = 5, 7, 7
            event["tool_input"].update(offset=5, limit=3)
        elif case == "non_int":
            f["totalLines"] = float(f["totalLines"])
        elif case == "token_cap":
            f["truncatedByTokenCap"] = True
        elif case == "partial":
            f["numLines"] = f["totalLines"] - 1
        else:
            event["tool_response"] = "File does not exist."
        return event
    if case == "symlink_out":
        outside = home / "outside.md"
        outside.write_bytes(PLAYBOOK)
        p = bundle / "playbooks" / "linked.md"
        p.symlink_to(outside)
        return read_event(p)
    targets = {
        "empty": (bundle / "playbooks" / "empty.md", b""),
        "hash_mismatch": (boot, b"# edited\n"),
        "outside": (home / "loose" / "boot.md", b"# boot\n"),
        "other_folder": (home / ".claude" / "skills" / ".pstack-gate-boot" / "notes" / "playbooks" / "x.md", PLAYBOOK),
        "not_markdown": (bundle / "playbooks" / "notes.txt", PLAYBOOK),
    }
    p, data = targets[case]
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    if case == "outside":
        (p.parent / "boot.sha256").write_text(hashlib.sha256(data).hexdigest())
    return read_event(p)


@pytest.mark.parametrize(
    "case,expect_stderr",
    [
        ("offset", True), ("token_cap", True), ("partial", True), ("non_int", True),
        ("empty", True), ("hash_mismatch", True), ("error", True),
        ("outside", False), ("symlink_out", False), ("other_folder", False), ("not_markdown", False),
    ],
)
def test_uncounted_reads_write_no_marker_and_report_bundle_faults(tmp_path, case, expect_stderr):
    proc = _hook(tmp_path, "marker", uncounted_event(case, tmp_path, make_bundle(tmp_path, COMMIT)))
    assert marker_files(tmp_path) == [] and denied(gate(tmp_path, tool_event("Bash")))
    if expect_stderr:
        lines = proc.stderr.strip().splitlines()
        assert len(lines) == 1 and "not counted" in lines[0], proc.stderr


def test_marker_expands_tilde_in_tool_input_and_ignores_response_file_path(tmp_path):
    bundle = make_bundle(tmp_path, COMMIT)
    boot, pb = read_event(bundle / "boot.md"), read_event(bundle / "playbooks" / "investigation.md")
    boot["tool_input"]["file_path"] = f"~/.claude/skills/.pstack-gate-boot/{COMMIT}/boot.md"
    pb["tool_response"]["file"]["filePath"] = f"~/.claude/skills/.pstack-gate-boot/{COMMIT}/playbooks/investigation.md"
    _hook(tmp_path, "marker", boot)
    _hook(tmp_path, "marker", pb)
    assert gate(tmp_path, tool_event("Bash")) is None


def test_marker_edge_cases(tmp_path):
    bundle = make_bundle(tmp_path, COMMIT)
    _hook(tmp_path, "marker", {**read_event(bundle / "boot.md"), "tool_name": "Grep"})
    other = tmp_path / "notes.md"
    other.write_text("hi\n")
    assert _hook(tmp_path, "marker", read_event(other)).stderr == ""
    no_sid = read_event(bundle / "boot.md")
    del no_sid["session_id"]
    assert "session_id" in _hook(tmp_path, "marker", no_sid).stderr
    assert marker_files(tmp_path) == []
    assert run_raw([sys.executable, str(SCRIPT), "marker"], b"not json", playbook_env(tmp_path)).returncode == 0
    (tmp_path / ".claude" / "pstack-gate").write_text("not a folder")
    assert "could not record" in _hook(tmp_path, "marker", read_event(bundle / "boot.md")).stderr


@pytest.mark.parametrize("stdin", [b"not json", b"[]", b"\xff\xfe"])
def test_gate_shell_line_exits_2_with_the_message_on_bad_input(tmp_path, stdin):
    proc = run_gate_line(playbook_env(tmp_path), stdin=stdin)
    assert proc.returncode == 2 and "playbook gate failed; set PLAYBOOK_GATE=off" in proc.stderr


def test_gate_shell_line_without_python_and_timeout(tmp_path):
    env = playbook_env(tmp_path, PATH=_bin_dir(tmp_path, ("sh", "cat", "grep")))
    read = run_gate_line(env, stdin=json.dumps({"tool_name": "Read", "tool_input": {}, "session_id": SESSION}).encode())
    assert read.returncode == 0 and "playbook gate failed" not in read.stderr
    bash = run_gate_line(env, stdin=json.dumps(tool_event("Bash")).encode())
    assert bash.returncode == 2 and "playbook gate failed; set PLAYBOOK_GATE=off" in bash.stderr


def test_gate_shell_line_exits_2_when_the_gate_hangs_and_allows_read(tmp_path):
    env, ran = _fake_python(tmp_path, "exec sleep 60")
    hung = run_gate_line(env, stdin=b"{}")
    assert hung.returncode == 2 and "playbook gate failed" in hung.stderr
    start = time.monotonic()
    ran.unlink()
    read = run_gate_line(env, stdin=json.dumps({"tool_name": "Read", "tool_input": {}, "session_id": SESSION}).encode())
    assert read.returncode == 0 and time.monotonic() - start < 5 and not ran.exists()


@pytest.mark.parametrize("tool", ALLOWED)
def test_gate_shell_line_allows_read_only_tools_without_running_python(tmp_path, tool):
    env, ran = _fake_python(tmp_path, "exit 1")
    proc = run_gate_line(env, stdin=json.dumps({"tool_name": tool, "tool_input": {}, "session_id": SESSION}).encode())
    assert proc.returncode == 0 and proc.stdout == "" and proc.stderr == "" and not ran.exists()


def test_shell_and_python_allowlists_name_the_same_tools():
    assert sorted(re.findall(r"""\*'"(\w+)"'""", command_for("PreToolUse", ".*"))) == ALLOWED


# Literal names: ALLOWED comes from the code, so it can't show that a tool is missing.
@pytest.mark.parametrize("tool", ["WebFetch", "SubagentHandback"])
def test_a_helper_that_cannot_read_the_bundle_can_still_fetch_and_report(tmp_path, tool):
    make_bundle(tmp_path, checkout_pin())
    event = tool_event(tool, agent="helper-1")
    proc = run_gate_line(playbook_env(tmp_path), stdin=json.dumps(event).encode())
    assert proc.returncode == 0 and proc.stdout == ""
    assert gate(tmp_path, event) is None


NOT_ALLOWED = [
    "Bash", "Edit", "Write", "NotebookEdit", "Agent", "Task", "Workflow", "SendMessage",
    "WebSearch", "NotebookRead", "ScheduleWakeup", "mcp__github__create_issue",
    "ReadX", "XRead", "read", "",
]
TRICKY = {
    "nested_read_after_bash": b'{"tool_name":"Bash","session_id":"s","tool_input":{"tool_name":"Read"}}',
    "no_tool_name": b'{"session_id":"s","tool_input":{}}',
    "quoted_in_a_string": b'{"session_id":"s","tool_input":{"command":"\\"tool_name\\":\\"Read\\""},"tool_name":"Bash"}',
}


@pytest.mark.parametrize(
    "stdin",
    [json.dumps({"tool_name": t, "tool_input": {}, "session_id": SESSION}).encode() for t in NOT_ALLOWED] + list(TRICKY.values()),
    ids=[t or "blank" for t in NOT_ALLOWED] + list(TRICKY),
)
def test_gate_shell_line_sends_every_other_call_to_the_gate(tmp_path, stdin):
    proc = run_gate_line(playbook_env(tmp_path), stdin=stdin)
    assert proc.returncode == 0 and denied(json.loads(proc.stdout))


def test_every_hook_command_parses_under_sh():
    for groups in json.loads(SETTINGS.read_text())["hooks"].values():
        for group in groups:
            for hook in group["hooks"]:
                assert subprocess.run(["sh", "-n", "-c", hook["command"]], capture_output=True).returncode == 0
    assert subprocess.run(["sh", "-n", "-c", 'case "$x" in Read) exit 0; esac }'], capture_output=True).returncode != 0


def seed_markers(home):
    folder = home / ".claude" / "pstack-gate"
    folder.mkdir(parents=True)
    names = [f"{kind}-{'5' * 32}-{agent}-{COMMIT}" for kind in ("boot", "playbook") for agent in ("main", "a" * 32)]
    for name in names:
        (folder / name).touch()
    return names


@pytest.mark.parametrize("hook", [("UserPromptSubmit", None), ("PostToolUse", "ReadNotifications"), ("SessionStart", "compact|clear")])
def test_reset_hooks_clear_the_right_markers(tmp_path, hook):
    names = seed_markers(tmp_path)
    assert run_raw(["sh", "-c", command_for(*hook)], env=playbook_env(tmp_path)).returncode == 0
    expected = [] if hook[0] == "SessionStart" else sorted(n for n in names if n != f"playbook-{'5' * 32}-main-{COMMIT}")
    assert marker_files(tmp_path) == expected


def test_escape_conditions_and_exact_off_match(tmp_path):
    hooks, sh_only = playbook_hooks(), _bin_dir(tmp_path, ("sh",))
    assert len(hooks) == 5
    for env in (
        {**NOT_CLOUD, "HOME": str(tmp_path), "PATH": sh_only},
        {**CLOUD, "HOME": str(tmp_path), "PATH": sh_only, "GITHUB_ACTIONS": "true"},
        {**CLOUD, "HOME": str(tmp_path), "PATH": sh_only, "PLAYBOOK_GATE": "off"},
    ):
        for _, _, cmd in hooks:
            assert run_raw(["sh", "-c", cmd], stdin=b"{}", env=env).returncode == 0
    bad = run_gate_line({**CLOUD, "HOME": str(tmp_path), "PATH": sh_only, "PLAYBOOK_GATE": "OFF"}, stdin=b"{}")
    assert bad.returncode == 2 and "playbook gate failed" in bad.stderr
    assert command_for("PostToolUse", "Read").endswith("/.claude/hooks/workflow_rules.py marker || true")


@pytest.mark.parametrize("value", ["OFF", "Off", " off", "off "])
def test_playbook_gate_off_is_matched_exactly(tmp_path, value):
    assert denied(gate(tmp_path, tool_event("Bash"), PLAYBOOK_GATE=value))


def test_playbook_gate_off_turns_off_only_the_playbook_modes(tmp_path):
    bundle = make_bundle(tmp_path, COMMIT)
    assert gate(tmp_path, tool_event("Bash"), PLAYBOOK_GATE="off") is None
    _hook(tmp_path, "marker", read_event(bundle / "boot.md"), PLAYBOOK_GATE="off")
    assert marker_files(tmp_path) == []
    assert denied(run_hook("subagent", {"tool_name": "Workflow", "tool_input": {"script": "x"}}, env={**CLOUD, "PLAYBOOK_GATE": "off"}))


@pytest.mark.parametrize("tool", ["ReadNotifications", "WebFetch", "WebSearch", "NotebookRead", "ScheduleWakeup"])
def test_stop_gate_treats_these_tools_as_non_work(tmp_path, tool):
    path = write_transcript(tmp_path, [user("check"), assistant(tool_use(tool)), tool_result(), assistant({"type": "text", "text": "done"})])
    assert run_hook("stop", {"transcript_path": path}) is None
