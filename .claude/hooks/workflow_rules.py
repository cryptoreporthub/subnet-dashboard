#!/usr/bin/env python3
"""Claude Code hooks that enforce this repo's session workflow.

One script, four modes, picked by the first argument:

  prompt    UserPromptSubmit: restate the workflow rules every turn.
  subagent  PreToolUse on Agent/Task: deny a subagent that would not run on
            Sonnet or Haiku. The opus-advisor agent is denied too: reviews use
            the built-in advisor tool. Also deny a brief that doesn't name a
            playbook file and the principle-* skills.
  helper    PreToolUse on SubagentHandback and SubagentStop: block a helper
            once if it hasn't loaded what its brief named. PostToolUse on
            Agent/Task: tell the main session what it still hadn't loaded.
  stop      Stop: block the end of a turn whose last tool work came after
            the last advisor call. Re-checks after each block (so work done on
            the advisor's FIX FIRST is reviewed too), up to MAX_STOP_BLOCKS
            blocks per turn. Waits while a background helper is still running.

Active only in Claude Code cloud sessions (CLAUDE_CODE_REMOTE=true) and never
under GitHub Actions (GITHUB_ACTIONS=true), so the Claude review and mention
workflows in this repo run without these rules.
Stdlib only. Any error in this script allows the action, so a broken hook
never wedges a session.
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import stat
import sys
import tempfile

ADVISOR_AGENT = "opus-advisor"
WORKER_AGENT = "pstack-worker"
# Agent files in .claude/agents that already pin model: sonnet. The gate trusts
# these names: an agent of the same name from a source that takes precedence
# would run on its own model. Fine for a workflow guard, not a security boundary.
SONNET_AGENTS = {WORKER_AGENT, "architect", "pr-review"}
AGENT_TOOLS = {"Agent", "Task"}
# Built-in helpers whose briefs the harness writes: no playbook applies.
EXEMPT_AGENTS = {"web-fetch", "claude-code-guide", "statusline-setup"}
HANDBACK_TOOL = "SubagentHandback"
# Workflow starts agents from a script, which this gate can't check: it is
# denied, so agents go through the Agent tool and its model check. (The other
# known route, a skill with context: fork, is in the ponytail below.)
SCRIPTED_AGENT_TOOLS = {"Workflow"}
# Tools that change nothing, so they don't count as work: bookkeeping, and
# read-only lookups, so a turn that only reads and answers needs no advisor.
# Bash always counts, since a command can change anything.
NON_WORK_TOOLS = {
    "TodoWrite", "TaskCreate", "TaskUpdate", "TaskList", "TaskGet", "ToolSearch", "Skill",
    "Read", "Grep", "Glob", "LS", "WebFetch", "WebSearch", "NotebookRead",
    # Asking the user or planning changes nothing either. SendMessage stays work:
    # it can resume a subagent that then changes things.
    "AskUserQuestion", "ExitPlanMode", "ScheduleWakeup",
}
# ponytail: Skill counts as non-work because the pstack skills are instructions
# loaded in place. A skill whose frontmatter sets context: fork (or an agent or
# model) runs in its own subagent that this gate never sees; no installed skill
# does today. If one ever does, move Skill out of this set and gate it.
# ponytail: names are matched exactly, so read-only MCP tools (for example
# mcp__github__pull_request_read) still count as work and ask for the advisor.
# That only over-blocks; guessing from verbs like "get" could let a write through.

# Blocks per Stop chain (one turn): the first plus two re-checks. The cap stops an endless
# advisor loop; past it the turn may end without another review.
MAX_STOP_BLOCKS = 3

STOP_REASON = (
    "Before you finish, consult the advisor on this turn's work since its last "
    "check: call the built-in `advisor` tool (no parameters; it sees the whole "
    "transcript). Do not start the `opus-advisor` agent. Then act on what it says "
    "and end the turn. If you change anything after it answers, it checks again."
)

# The one list of Gemini items. The pstack-worker agent file
# quote it word for word, and a test keeps that copy the same.
GEMINI_ITEMS = (
    "design decisions, important bug-fix designs, "
    "anything touching auth, public write endpoints, money or data integrity, "
    "and adversarial testing of a finished feature"
)

RULES = (
    "Workflow rules for this repo (hooks back up rules 2 and 3 when they run; "
    "follow all four yourself):\n"
    "1. Poteto mode is on: follow ~/.claude/skills/poteto-mode/SKILL.md and the "
    "pstack skills in ~/.claude/skills.\n"
    "2. Subagents: non-basic tasks (coding, design, debugging, tests, docs, "
    f"multi-file research) go to a Sonnet pstack subagent: the `{WORKER_AGENT}` "
    "agent (or another agent with model sonnet), in the foreground. Basic tasks "
    "(a lookup, a git read, a one-line or one-file edit) you do yourself, or "
    "with a haiku subagent (model: haiku). "
    "Background runs are denied. This overrides poteto mode's "
    "`run_in_background: true` default. Every subagent brief must name its "
    "playbook file (poteto-mode/playbooks/<name>.md) and the principle-* skills "
    "to load.\n"
    "3. Before you end a turn that did work, call the built-in `advisor` tool "
    "(no parameters; it sees the whole transcript). Do not start the "
    f"`{ADVISOR_AGENT}` agent: it is not the advisor for this repo.\n"
    "4. Gemini step (the user relays to Gemini; you can't reach it). Gemini items "
    f"(medium-to-high impact only) are {GEMINI_ITEMS}. Never for routine work "
    "(small fixes, routine review, CI or config tweaks). On one, tell the user "
    "\"Time for Gemini\": one line on why and a ready-to-paste Gemini prompt (the "
    "context, the exact question or thing to attack, what a good answer looks "
    "like). Don't code the item or hand it to a worker until they reply. For "
    "adversarial testing, ask before the PR is marked ready instead. Don't raise "
    "an item again once the user skipped it or Gemini reviewed it. Give the "
    "advisor each item's Gemini status; it only sees turns with tool work, so a "
    "design-only answer is yours to check. "
    "Every PR also needs a Gemini review of its final head before any merge "
    "go-ahead, however small; the exclusions above apply to items, not to this."
)


def _emit(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload))


def on_prompt(_event: dict) -> None:
    _emit(
        {
            "hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": RULES,
            }
        }
    )


def _field(tool_input: dict, key: str) -> str:
    """A tool input field as stripped text; anything but a string reads as unset."""
    value = tool_input.get(key)
    return value.strip() if isinstance(value, str) else ""


def _skill_dirs() -> list[str]:
    """Where pstack skills can be: the user's install, then a repo copy."""
    roots = [os.path.expanduser("~")]
    if os.environ.get("CLAUDE_PROJECT_DIR"):
        roots.append(os.environ["CLAUDE_PROJECT_DIR"])
    return [os.path.join(glob.escape(root), ".claude", "skills") for root in roots]


def _installed() -> tuple[dict[str, str], set[str]]:
    """(playbook name -> file, principle names) found on disk."""
    playbooks: dict[str, str] = {}
    principles: set[str] = set()
    for skills in _skill_dirs():
        for path in glob.glob(os.path.join(skills, "poteto-mode", "playbooks", "*.md")):
            playbooks.setdefault(os.path.basename(path)[: -len(".md")], path)
        for path in glob.glob(os.path.join(skills, "principle-*", "SKILL.md")):
            name = os.path.basename(os.path.dirname(path))
            principles.add(name.removeprefix("principle-"))
    return playbooks, principles


def brief_requirements(brief: str) -> tuple[set[str], set[str]]:
    """The installed playbooks and principles a brief asks its helper to load.

    `principle-*` requires every installed one. Otherwise named principles are
    required as listed, and a brief that names none but asks for them
    generically (principle-<name>, "principle skills") requires every one.
    """
    playbooks, principles = _installed()
    asked_playbooks = set(re.findall(r"playbooks/([a-z0-9-]+)\.md", brief)) & set(playbooks)
    asked = set(re.findall(r"\bprinciple-([a-z0-9-]*[a-z0-9])", brief)) & principles
    if "principle-*" in brief or (
        not asked and re.search(r"principle-<|\bprinciple skills\b", brief, re.IGNORECASE)
    ):
        asked = principles
    return asked_playbooks, asked


def _brief_verdict(tool_input: dict) -> str | None:
    if _field(tool_input, "subagent_type") in EXEMPT_AGENTS or not all(_installed()):
        return None
    if all(brief_requirements(_field(tool_input, "prompt"))):
        return None
    return (
        "Denied: the brief must name what the subagent loads. Add its playbook file "
        "(poteto-mode/playbooks/<name>.md, one of: "
        f"{', '.join(sorted(_installed()[0]))}) and the principle skills to load "
        "(principle-<name> for each, or principle-* for all)."
    )


def subagent_verdict(tool_input: dict) -> str | None:
    """Return a deny reason, or None when the subagent call is allowed."""
    if not isinstance(tool_input, dict):
        tool_input = {}
    return _model_verdict(tool_input) or _brief_verdict(tool_input)


def _model_verdict(tool_input: dict) -> str | None:
    """The deny reason for a call that wouldn't run as a foreground Sonnet or Haiku."""
    # null reads as omitted, as JSON tools commonly send an unset optional
    # field; the call then runs on the agent file's model (sonnet for the
    # pinned workers). Any other non-text value is denied.
    if any(
        tool_input.get(key) is not None and not isinstance(tool_input.get(key), str)
        for key in ("subagent_type", "model")
    ):
        return "Denied: subagent_type and model must be text."
    agent = _field(tool_input, "subagent_type")
    model = _field(tool_input, "model").lower()
    # The 1M-context variant runs the same model, so check it as the base name.
    model = model.removesuffix("[1m]")
    # A background run returns at once and its own steps are sidechain entries
    # the Stop gate skips: a background advisor would count as a review not yet
    # done, and a background worker's edits would land after the review.
    if tool_input.get("run_in_background"):
        return (
            "Denied: run subagents in the foreground, so their work is back before "
            "the turn ends. Several foreground calls in one message still run in parallel."
        )
    if agent == ADVISOR_AGENT:
        # Not a review on any model: the built-in advisor tool is the reviewer.
        return (
            f"Denied: `{ADVISOR_AGENT}` is not the advisor for this repo. Call the "
            "built-in `advisor` tool instead; it takes no parameters."
        )
    if agent in SONNET_AGENTS and model in ("", "sonnet"):
        return None
    # A Sonnet-pinned agent stays on Sonnet: Haiku is for basic work, and those
    # calls use a general-purpose or Explore subagent with model: haiku.
    if agent in SONNET_AGENTS and (model == "haiku" or model.startswith("claude-haiku")):
        return (
            f"Denied: `{agent}` runs on Sonnet only. For basic work, use a "
            "general-purpose or Explore subagent with model: haiku."
        )
    # Haiku is for basic work. A fork runs on the parent's model whatever it says.
    if agent != "fork" and (
        model in ("sonnet", "haiku")
        or model.startswith(("claude-sonnet", "claude-haiku"))
    ):
        return None
    if agent == "fork":
        # A fork always runs on the parent's model and ignores a model override.
        return (
            "Denied: a fork runs on the main session's model, not Sonnet. Retry "
            f"non-basic work with subagent_type `{WORKER_AGENT}`, or basic work with "
            "subagent_type general-purpose or Explore and model haiku."
        )
    shown = agent or "the default agent"
    return (
        f"Denied: {shown} would not run on Sonnet or Haiku. Retry non-basic work with "
        f"subagent_type `{WORKER_AGENT}` and model sonnet. Retry basic work with "
        "subagent_type general-purpose or Explore and model haiku. Reviews use the "
        "built-in advisor tool, not an agent."
    )


def on_subagent(event: dict) -> None:
    tool = event.get("tool_name")
    if tool in SCRIPTED_AGENT_TOOLS:
        reason = (
            f"{tool} starts agents this check can't see. Run each step with "
            "the Agent tool instead: a Sonnet pstack subagent for non-basic work, "
            "or model: haiku for basic work."
        )
    elif tool in AGENT_TOOLS:
        reason = subagent_verdict(event.get("tool_input") or {})
    else:
        return
    if reason is not None:
        _deny(reason)
    elif not all(_installed()):
        _warn("pstack skills are not installed, so the subagent brief was not checked")


def _deny(reason: str) -> None:
    _emit(
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        }
    )


def _warn(text: str) -> None:
    sys.stderr.write(f"workflow_rules: {text}\n")
    _emit({"systemMessage": f"Workflow check: {text}."})


def _message(entry: dict) -> dict:
    message = entry.get("message")
    return message if isinstance(message, dict) else {}


def _blocks(entry: dict) -> list:
    content = _message(entry).get("content")
    return content if isinstance(content, list) else []


# The origin kind Claude Code (2.1.332) treats as a person's message, as its
# own rule does (an absent origin counts too). Every other kind (a task or PR
# notification, a channel, a peer, an auto-continuation, a kind added later)
# never starts a turn; that only widens the window, which can add a block but
# never remove one.
# A tuple, so a malformed kind (a list, say) is compared, never hashed.
HUMAN_ORIGINS = ("human",)
# Fields Claude Code sets on user entries that a tool produced (tool results,
# a loaded skill's text) rather than a new message that starts a turn.
TOOL_DERIVED_KEYS = ("toolUseResult", "sourceToolUseID", "sourceToolAssistantUUID")


def _starts_turn(entry: dict) -> bool:
    """A user entry that opens a turn: a message the person typed.

    System-written entries never start a turn, so none of them can hide the
    work done before it: isMeta (relayed messages, reminders), the
    isCompactSummary entry written after a compaction, a subagent's prompt
    (isSidechain), and any entry whose origin is not a person's (a background
    task or PR notification, for one). Such an entry extends the previous
    turn, which can only add a block, never remove one. The Stop hook's own
    block reason needs no rule here: once a Stop chain starts, on_stop reuses
    the window it stored and never looks for a turn start again.
    """
    if (
        entry.get("type") != "user"
        or entry.get("isMeta")
        or entry.get("isCompactSummary")
        or entry.get("isSidechain")
    ):
        return False
    if any(entry.get(key) is not None for key in TOOL_DERIVED_KEYS):
        return False
    origin = entry.get("origin")
    if origin is not None and (
        not isinstance(origin, dict) or origin.get("kind") not in HUMAN_ORIGINS
    ):
        return False
    if any(b.get("type") == "tool_result" for b in _blocks(entry) if isinstance(b, dict)):
        return False
    return True


def turn_start(entries: list[dict]) -> int:
    """Index of the entry that started the current turn, or -1."""
    for i in range(len(entries) - 1, -1, -1):
        if _starts_turn(entries[i]):
            return i
    return -1


def _messages(turn: list[dict]) -> list[list[dict]]:
    """The turn's assistant content blocks, grouped by API message.

    Claude Code writes one entry per content block, so parallel tool calls
    from one message share a message id across several entries. A subagent's
    own entries (isSidechain) are skipped: its work already counts through the
    parent's Agent call, and a subagent's own steps must not undo the review that called it.
    """
    groups: dict = {}
    for n, entry in enumerate(turn):
        if entry.get("type") != "assistant" or entry.get("isSidechain"):
            continue
        msg_id = _message(entry).get("id")
        key = msg_id if isinstance(msg_id, str) and msg_id else ("entry", n)
        groups.setdefault(key, []).extend(
            b for b in _blocks(entry) if isinstance(b, dict)
        )
    return list(groups.values())


def _is_advisor(block: dict) -> bool:
    # Only the built-in advisor tool is a review. An Agent call never is, even
    # for the opus-advisor agent: it is denied at PreToolUse, and it counts as work.
    return block.get("type") == "advisor_tool_result" or block.get("name") == "advisor"


def _advisor_errored(block: dict) -> bool:
    """A built-in advisor result that holds no review.

    Matches how Claude Code itself marks an advisor result as errored: the
    API's error object, or a result (plain or redacted) whose stop reason is
    a refusal, with or without text.
    """
    content = block.get("content")
    if block.get("type") != "advisor_tool_result" or not isinstance(content, dict):
        return False
    if content.get("type") == "advisor_tool_result_error":
        return True
    return (
        content.get("type") in ("advisor_result", "advisor_redacted_result")
        and content.get("stop_reason") == "refusal"
    )


def _is_work(block: dict) -> bool:
    return (
        block.get("type") == "tool_use"
        and not _is_advisor(block)
        and block.get("name") not in NON_WORK_TOOLS
    )


def turn_summary(turn: list[dict]) -> tuple[bool, bool]:
    """(did tool work, consulted the advisor after the last work) for one turn.

    ponytail: any advisor call counts, whatever its verdict. A FIX FIRST that
    is answered with text and no work lets the turn end; the gate makes sure
    the advisor saw the final state, not that its advice was taken. Reading
    the verdict would need the agent's reply format to be a contract.

    An advisor call whose result is an error does not count: no review ran.
    Work clears an earlier advisor call. An advisor call in the same message
    as work does not count, since the two run side by side and the advisor
    cannot see that work's result.
    """
    failed = {
        b.get("tool_use_id")
        for entry in turn
        for b in _blocks(entry)
        if isinstance(b, dict)
        and (
            (
                entry.get("type") == "user"
                and b.get("type") == "tool_result"
                and b.get("is_error")
            )
            or _advisor_errored(b)
        )
    }

    def reviewed(b: dict) -> bool:
        return _is_advisor(b) and not _advisor_errored(b) and b.get("id") not in failed

    worked = consulted = False
    for blocks in _messages(turn):
        if any(_is_work(b) for b in blocks):
            worked, consulted = True, False
        elif any(reviewed(b) for b in blocks):
            consulted = True
    return worked, consulted


def _read_transcript(path: str) -> list[dict]:
    # ponytail: parses the whole JSONL on every Stop. Fine for a session's
    # transcript (a few MB); if Stop gets slow on very long sessions, read
    # backwards from the end to the turn start instead.
    # The transcript boundary: no line may raise here, since a crash outside
    # turn_summary's try ends the turn unchecked. A bad line is skipped; an odd
    # value inside a good one is turn_summary's to fail closed on.
    # errors="replace": a line cut mid-character (the CLI still appending)
    # can't raise while iterating, outside the per-line try.
    entries = []
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except (ValueError, RecursionError):
                # Not JSON, or nested too deep to parse: skipped either way.
                continue
            # A line that isn't an object is skipped, like one that isn't JSON.
            if isinstance(entry, dict):
                entries.append(entry)
    return entries


def _state_dir() -> str:
    """A private (0700, owned by us, not a symlink) dir for the Stop counter."""
    path = os.path.join(tempfile.gettempdir(), f"claude-workflow-hooks-{os.getuid()}")
    os.makedirs(path, mode=0o700, exist_ok=True)
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise OSError(f"unsafe state dir {path}")
    return path


def _state_path(event: dict) -> str:
    session = str(event.get("session_id") or event.get("transcript_path"))
    name = hashlib.sha256(session.encode()).hexdigest()[:32] + ".json"
    return os.path.join(_state_dir(), name)


def _read_state(path: str) -> dict | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, encoding="utf-8") as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        return None
    return state if isinstance(state, dict) else None


def _write_state(path: str, state: dict) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW
    with os.fdopen(os.open(path + ".tmp", flags, 0o600), "w", encoding="utf-8") as fh:
        json.dump(state, fh)
    os.replace(path + ".tmp", path)


def _window_start(entries: list[dict]) -> int:
    """The current turn's start, widened past messages typed while a helper ran.

    Such a message doesn't close the work that launched the helper, which would
    otherwise drop out of the window before it was ever reviewed.
    """
    start = turn_start(entries)
    while start >= 0 and helpers_running(entries[:start]):
        start = turn_start(entries[:start])
    return start


def _chain_state(event: dict, entries: list[dict]) -> tuple[int, int] | None:
    """(window start index, blocks made so far) for this Stop, or None if unknown.

    A chain is the run of Stops that Claude Code marks stop_hook_active, so it
    starts over with each new turn whatever the transcript holds. The first
    Stop finds the window start; later Stops in the chain find the same entry by
    the uuid it stored, so however the block reason is written back, it can't
    move the window. If that entry is gone (the transcript was rewritten, as by
    compaction) or had no uuid, the window is the whole transcript, which can
    only add a block.
    """
    if not event.get("stop_hook_active"):
        return _window_start(entries), 0
    try:
        state = _read_state(_state_path(event))
    except OSError:
        return None
    if state is None:
        return None
    start_uuid, count = state.get("start_uuid"), state.get("blocks")
    if not isinstance(count, int):
        return None
    for i, entry in enumerate(entries):
        if start_uuid is not None and entry.get("uuid") == start_uuid:
            return i, count
    return -1, count


def _record_block(event: dict, entries: list[dict], start: int, count: int) -> bool:
    start_uuid = entries[start].get("uuid") if start >= 0 else None
    try:
        _write_state(_state_path(event), {"start_uuid": start_uuid, "blocks": count})
        return True
    except OSError:
        return False


# Notification statuses that mean a helper is no longer running.
HELPER_ENDED = ("completed", "killed", "stopped", "failed")
TASK_NOTIFICATION = re.compile(
    r"\s*<task-notification>\s*<task-id>([^<]*)</task-id>.*?<status>([^<]*)</status>", re.S
)


def helpers_running(entries: list[dict]) -> bool:
    """Whether a background helper the main session launched hasn't ended yet.

    The Stop input doesn't name running tasks, so this reads them off the
    transcript; the last launch, resume, stop or notification per id wins.
    Launches come only from toolUseResult, so echoed text can't add one.
    """
    running = set()
    for entry in entries:
        if entry.get("isSidechain"):
            continue
        result = entry.get("toolUseResult")
        if isinstance(result, dict):
            launched = result.get("agentId") if result.get("status") == "async_launched" else None
            for agent_id in (launched, result.get("resumedAgentId")):
                if isinstance(agent_id, str):
                    running.add(agent_id)
            if result.get("task_type") == "local_agent":
                running.discard(str(result.get("task_id")))
        attachment = entry.get("attachment")
        attachment = attachment if isinstance(attachment, dict) else {}
        for text in (
            entry.get("content"),
            _message(entry).get("content"),
            attachment.get("prompt"),
            attachment.get("content"),
        ):
            note = TASK_NOTIFICATION.match(text) if isinstance(text, str) else None
            if note and note[2] in HELPER_ENDED:
                running.discard(note[1])
    return bool(running)


def on_stop(event: dict) -> None:
    path = event.get("transcript_path")
    if not path:
        return
    entries = _read_transcript(path)
    chain = _chain_state(event, entries)
    # Without a working state file, fall back to Claude Code's own one-shot
    # guard so a broken state file can never loop the session.
    if chain is None:
        return
    start, count = chain
    if count >= MAX_STOP_BLOCKS:
        return
    try:
        worked, consulted = turn_summary(entries[start + 1 :])
    except Exception:
        # A transcript the summary can't read is treated as work with no
        # review, so the turn blocks (still capped at MAX_STOP_BLOCKS) rather
        # than ending unchecked through main()'s fail-open.
        worked, consulted = True, False
    if not worked or consulted or helpers_running(entries):
        return
    if not _record_block(event, entries, start, count + 1) and event.get("stop_hook_active"):
        return
    _emit(
        {
            "decision": "block",
            "reason": STOP_REASON,
        }
    )


def _helper_state_path(event: dict, agent_id: str) -> str:
    key = f"{event.get('session_id')}:{agent_id}"
    name = hashlib.sha256(key.encode()).hexdigest()[:32] + ".helper.json"
    return os.path.join(_state_dir(), name)


def _helper_transcript(event: dict, agent_id: str) -> str:
    """SubagentStop names the helper's transcript; PreToolUse only the session's."""
    path = event.get("agent_transcript_path")
    if path:
        return path
    path = event["transcript_path"]
    name = f"agent-{agent_id}.jsonl"
    if os.path.basename(path) == name:
        return path
    return os.path.join(path.removesuffix(".jsonl"), "subagents", name)


def _text(content) -> str:
    """Message or tool-result content as text: a plain string or text blocks."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(
        b["text"] for b in content if isinstance(b, dict) and isinstance(b.get("text"), str)
    )


def _loaded(entries: list[dict]) -> tuple[list[str], set[str]]:
    """(texts of successful tool results, principles loaded with the Skill tool).

    Only results count: a command that merely names a file loaded nothing.
    """
    calls: dict = {}
    texts: list[str] = []
    skills: set[str] = set()
    for entry in entries:
        for block in _blocks(entry):
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                calls[block.get("id")] = block
            elif block.get("type") == "tool_result" and not block.get("is_error"):
                call = calls.get(block.get("tool_use_id"))
                if call is None:
                    continue
                if call.get("name") == "Skill":
                    name = str((call.get("input") or {}).get("skill")).removeprefix("pstack:")
                    if name.startswith("principle-"):
                        skills.add(name.removeprefix("principle-"))
                else:
                    texts.append(_text(block.get("content")))
    return texts, skills


def _has_line(texts: list[str], line: str) -> bool:
    """A whole line of some result, with or without Read's line-number prefix."""
    pattern = re.compile(rf"^(?:\s*\d+\t)?{re.escape(line)}\s*$", re.MULTILINE)
    return any(pattern.search(text) for text in texts)


def _missing(path: str) -> list[str]:
    """What the helper's brief named and it hasn't loaded. Raises if unreadable."""
    entries = _read_transcript(path)
    brief = next(
        (
            text
            for e in entries
            if e.get("type") == "user" and not e.get("isMeta")
            and (text := _text(_message(e).get("content")))
        ),
        None,
    )
    if brief is None:
        raise ValueError(f"no brief in {path}")
    playbooks, principles = brief_requirements(brief)
    files = _installed()[0]
    texts, skills = _loaded(entries)
    missing = []
    for name in sorted(playbooks):
        with open(files[name], encoding="utf-8") as fh:
            title = next(line.strip() for line in fh if line.strip())
        if not _has_line(texts, title):
            missing.append(f"playbooks/{name}.md")
    for name in sorted(principles - skills):
        if not _has_line(texts, f"name: principle-{name}"):
            missing.append(f"principle-{name}")
    return missing


def _tell_main(event: dict) -> None:
    response = event.get("tool_response")
    agent_id = response.get("agentId") if isinstance(response, dict) else None
    if not isinstance(agent_id, str):
        return
    path = _helper_state_path(event, agent_id)
    state = _read_state(path)
    if not state or not state.get("missing"):
        return
    _emit(
        {
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "additionalContext": (
                    "Workflow check: that subagent finished without loading "
                    f"{', '.join(state['missing'])}. Treat its report as not following them."
                ),
            }
        }
    )


def on_helper(event: dict) -> None:
    name = event.get("hook_event_name")
    if name == "PostToolUse":
        if event.get("tool_name") in AGENT_TOOLS:
            _tell_main(event)
        return
    agent_id = event.get("agent_id")
    handback = name == "PreToolUse" and event.get("tool_name") == HANDBACK_TOOL
    # No agent_id is the main thread, which has no brief to check.
    if not (handback or name == "SubagentStop") or not isinstance(agent_id, str):
        return
    if event.get("agent_type") in EXEMPT_AGENTS:
        return
    try:
        if not all(_installed()):
            raise ValueError("pstack skills are not installed")
        missing = _missing(_helper_transcript(event, agent_id))
        state_path = _helper_state_path(event, agent_id)
        blocked = bool((_read_state(state_path) or {}).get("blocks"))
        if missing or blocked:
            # Written before blocking: without a counter there is no block, so
            # a broken state dir can't loop the helper.
            _write_state(state_path, {"blocks": 1, "missing": missing})
    except Exception as exc:  # fail open, but never as a silent pass
        _warn(f"subagent {agent_id} was not checked ({exc})")
        return
    if not missing:
        return
    listed = ", ".join(missing)
    if not blocked:
        reason = (
            f"Before you report, load what your brief named. Missing: {listed}. Read each "
            "playbook with the Read tool and load each principle with the Skill tool or "
            "Read its SKILL.md (long `cat` output is cut to a preview and doesn't count)."
        )
        if handback:
            _deny(reason)
        else:
            _emit({"decision": "block", "reason": reason})
        return
    note = f"Workflow check: this subagent did not load {listed}."
    payload: dict = {"systemMessage": note}
    tool_input = event.get("tool_input")
    if handback and isinstance(tool_input, dict):
        # The report is the text the main session reads. No permissionDecision:
        # the handback keeps its normal permission flow.
        payload["hookSpecificOutput"] = {
            "hookEventName": "PreToolUse",
            "updatedInput": {**tool_input, "message": f"{note}\n\n{tool_input.get('message', '')}"},
        }
    _emit(payload)


MODES = {"prompt": on_prompt, "subagent": on_subagent, "helper": on_helper, "stop": on_stop}


def main() -> int:
    if os.environ.get("CLAUDE_CODE_REMOTE") != "true":
        return 0
    if os.environ.get("GITHUB_ACTIONS") == "true":  # Actions always sets this
        return 0
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    handler = MODES.get(mode)
    if handler is None:
        return 0
    try:
        raw = sys.stdin.read()
        handler(json.loads(raw) if raw.strip() else {})
    except Exception as exc:  # never wedge a session on a hook bug
        sys.stderr.write(f"workflow_rules {mode}: {exc}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
