#!/usr/bin/env python3
"""Claude Code hooks that enforce this repo's session workflow.

One script, five modes, picked by the first argument:

  prompt    UserPromptSubmit: restate the workflow rules every turn.
  subagent  PreToolUse on Agent/Task: deny a subagent that would not run on
            Sonnet or Haiku. The opus-advisor agent is denied too: reviews use
            the built-in advisor tool.
  stop      Stop: block the end of a turn whose last tool work came after
            the last advisor call. Re-checks after each block (so work done on
            the advisor's FIX FIRST is reviewed too), up to MAX_STOP_BLOCKS
            blocks per turn.
  marker    PostToolUse on Read: record a full read of the workflow bundle's
            boot.md or of one of its playbooks.
  gate      PreToolUse on every tool: deny an acting tool until the session
            has read boot.md and a playbook from the same bundle.

Active only in Claude Code cloud sessions (CLAUDE_CODE_REMOTE=true) and never
under GitHub Actions (GITHUB_ACTIONS=true), so the Claude review and mention
workflows in this repo run without these rules. PLAYBOOK_GATE=off turns off
the marker and gate modes.
Stdlib only. Any error in the prompt, subagent and stop modes allows the action,
so a broken hook never wedges a session. The gate's shell line lets the
allowlisted tools through before Python runs, going by the first tool_name in
the payload. For every other tool gate mode fails closed: any error exits
non-zero, and the shell line turns that into a deny.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
import tempfile
from pathlib import Path

ADVISOR_AGENT = "opus-advisor"
WORKER_AGENT = "pstack-worker"
# Agent files in .claude/agents that already pin model: sonnet. The gate trusts
# these names: an agent of the same name from a source that takes precedence
# would run on its own model. Fine for a workflow guard, not a security boundary.
SONNET_AGENTS = {WORKER_AGENT, "architect", "pr-review"}
AGENT_TOOLS = {"Agent", "Task"}
# Workflow starts agents from a script, which this gate can't check: it is
# denied, so agents go through the Agent tool and its model check. (The other
# known route, a skill with context: fork, is in the ponytail below.)
SCRIPTED_AGENT_TOOLS = {"Workflow"}
# The gate's allowlist: the only tools a session may use before it has read the
# workflow bundle. Each is bookkeeping, a read-only lookup, a question or a plan.
# SendMessage is left out: it can resume a subagent that then changes things.
GATE_ALLOWED_TOOLS = frozenset(
    {
        "Read", "Grep", "Glob", "LS", "Skill", "ToolSearch", "TodoWrite", "TaskCreate",
        "TaskUpdate", "TaskList", "TaskGet", "ReadNotifications", "AskUserQuestion",
        "ExitPlanMode", "advisor",
    }
)
# Tools that change nothing, so they don't count as work: the gate's allowlist, and
# also the lookups that reach outside (WebFetch, WebSearch, NotebookRead) and
# ScheduleWakeup. The gate still denies those last four. Bash always counts, since
# a command can change anything.
NON_WORK_TOOLS = GATE_ALLOWED_TOOLS | {"WebFetch", "WebSearch", "NotebookRead", "ScheduleWakeup"}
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
    "Workflow rules for this repo (hooks back up rules 1 to 3 when they run; "
    "follow all four yourself):\n"
    "1. Poteto mode is on. Read the workflow bundle before any action. boot.md, which "
    "holds poteto-mode's SKILL.md and the principles, is read in full once per session, "
    "and again after a compaction or clear. Then read one playbook for your task in full, "
    "from the playbooks folder beside it, after each new user message. Both are under "
    "~/.claude/skills/.pstack-gate-boot/<commit>/, the folder session-start names. "
    "The gate denies acting tools until both are read for the current task. A subagent "
    "that acts reads both itself, so give it the two paths in its brief. Do one-file "
    "edits in the main session.\n"
    "2. Subagents: non-basic tasks (coding, design, debugging, tests, docs, "
    f"multi-file research) go to a Sonnet pstack subagent: the `{WORKER_AGENT}` "
    "agent (or another agent with model sonnet), in the foreground. Basic tasks "
    "(a lookup, a git read, a one-line or one-file edit) you do yourself, or "
    "with a haiku subagent (model: haiku). "
    "Background runs are denied. This overrides poteto mode's "
    "`run_in_background: true` default.\n"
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


def subagent_verdict(tool_input: dict) -> str | None:
    """Return a deny reason, or None when the subagent call is allowed."""
    if not isinstance(tool_input, dict):
        tool_input = {}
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
    if reason is None:
        return
    _deny(reason)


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


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:32]


def _state_path(event: dict) -> str:
    session = str(event.get("session_id") or event.get("transcript_path"))
    name = _digest(session) + ".json"
    return os.path.join(_state_dir(), name)


def _chain_state(event: dict, entries: list[dict]) -> tuple[int, int] | None:
    """(turn start index, blocks made so far) for this Stop, or None if unknown.

    A chain is the run of Stops that Claude Code marks stop_hook_active, so it
    starts over with each new turn whatever the transcript holds. The first
    Stop finds the turn start; later Stops in the chain find the same entry by
    the uuid it stored, so however the block reason is written back, it can't
    move the window. If that entry is gone (the transcript was rewritten, as by
    compaction) or had no uuid, the window is the whole transcript, which can
    only add a block.
    """
    if not event.get("stop_hook_active"):
        return turn_start(entries), 0
    try:
        fd = os.open(_state_path(event), os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, encoding="utf-8") as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(state, dict):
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
        path = _state_path(event)
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW
        with os.fdopen(os.open(path + ".tmp", flags, 0o600), "w", encoding="utf-8") as fh:
            json.dump({"start_uuid": start_uuid, "blocks": count}, fh)
        os.replace(path + ".tmp", path)
        return True
    except OSError:
        return False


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
    if not worked or consulted:
        return
    if not _record_block(event, entries, start, count + 1) and event.get("stop_hook_active"):
        return
    _emit(
        {
            "decision": "block",
            "reason": STOP_REASON,
        }
    )


# The workflow bundle: session-start builds one folder per pinned commit under
# BOOT_ROOT, holding boot.md, boot.sha256 (bare hex of boot.md) and playbooks/*.md.
# Markers live under MARKER_DIR: boot-<session>-<agent>-<commit> and
# playbook-<session>-<agent>-<commit>, with <session> and <agent> hashed, and
# <agent> the literal "main" for the session's own calls.
COMMIT_RE = re.compile(r"[0-9a-f]{40}")


def _boot_root() -> Path:
    return Path.home() / ".claude" / "skills" / ".pstack-gate-boot"


def _marker_dir() -> Path:
    return Path.home() / ".claude" / "pstack-gate"


def _session_key(event: dict) -> str | None:
    """The hashed session_id, or None when it is missing, not text or blank."""
    session = event.get("session_id")
    if not isinstance(session, str) or not session.strip():
        return None
    return _digest(session)


def _agent_key(event: dict) -> str:
    """The hashed agent_id of a subagent's call, or "main" for the session's own."""
    agent = event.get("agent_id")
    return _digest(agent) if isinstance(agent, str) and agent.strip() else "main"


def _marker_path(kind: str, session: str, agent: str, commit: str) -> Path:
    return _marker_dir() / f"{kind}-{session}-{agent}-{commit}"


def _bundle_file(file_path: str) -> tuple[str, str, Path] | None:
    """(kind, commit, resolved path) for a boot.md or playbook in a pin's bundle, else None."""
    if not file_path:
        return None
    root = _boot_root().resolve()
    path = Path(os.path.expanduser(file_path)).resolve()
    if not path.is_relative_to(root):
        return None
    parts = path.relative_to(root).parts
    if len(parts) == 2 and parts[1] == "boot.md" and COMMIT_RE.fullmatch(parts[0]):
        return "boot", parts[0], path
    if len(parts) >= 3 and parts[1] == "playbooks" and COMMIT_RE.fullmatch(parts[0]):
        playbooks = (root / parts[0] / "playbooks").resolve()
        if path.suffix == ".md" and path.is_relative_to(playbooks):
            return "playbook", parts[0], path
    return None


def _full_read_problem(response: object) -> str | None:
    """None when the read returned the whole file, else why it does not count."""
    body = response.get("file") if isinstance(response, dict) else None
    if not isinstance(body, dict):
        return "the read returned no file"
    if body.get("truncatedByTokenCap"):
        return "the read was cut by the token cap"
    start, shown, total = (body.get(k) for k in ("startLine", "numLines", "totalLines"))
    if not all(type(v) is int for v in (start, shown, total)):
        return "the read has no line counts"
    if start != 1:
        return f"the read starts at line {start}"
    if total <= 0:
        return "the file is empty"
    if shown != total:
        return f"the read shows {shown} of {total} lines"
    return None


def _boot_problem(bundle: Path) -> str | None:
    """None when boot.md matches the bundle's boot.sha256."""
    try:
        expected = (bundle / "boot.sha256").read_text(encoding="utf-8").strip()
        actual = hashlib.sha256((bundle / "boot.md").read_bytes()).hexdigest()
    except OSError as exc:
        return f"could not check boot.md ({exc.strerror or exc})"
    return None if expected == actual else "boot.md does not match boot.sha256"


def on_marker(event: dict) -> None:
    if event.get("tool_name") != "Read":
        return
    session = _session_key(event)
    if session is None:
        sys.stderr.write("playbook marker: no session_id, so nothing was recorded\n")
        return
    tool_input = event.get("tool_input")
    file_path = _field(tool_input, "file_path") if isinstance(tool_input, dict) else ""
    found = _bundle_file(file_path)
    if found is None:
        return
    kind, commit, path = found
    reason = _full_read_problem(event.get("tool_response"))
    if reason is None and kind == "boot":
        reason = _boot_problem(path.parent)
    if reason is not None:
        sys.stderr.write(f"playbook marker: {file_path} not counted: {reason}\n")
        return
    try:
        _marker_dir().mkdir(mode=0o700, parents=True, exist_ok=True)
        _marker_path(kind, session, _agent_key(event), commit).touch()
    except OSError as exc:
        sys.stderr.write(f"playbook marker: could not record the {kind} read: {exc}\n")


def _checkout_pin() -> str | None:
    """The bundle_sha that session-start.sh pins in this checkout, or None."""
    project = os.environ.get("CLAUDE_PROJECT_DIR") or "."
    try:
        text = (Path(project) / ".claude" / "hooks" / "session-start.sh").read_text(
            encoding="utf-8"
        )
    except OSError:
        return None
    match = re.search(r'^bundle_sha="([0-9a-f]{40})"$', text, re.M)
    return match.group(1) if match else None


def _built(bundle: Path) -> bool:
    return (bundle / "boot.md").is_file() and (bundle / "boot.sha256").is_file()


def _bundle_to_read() -> Path | None:
    """This checkout's bundle if built, else the newest built one, else None."""
    root = _boot_root()
    pin = _checkout_pin()
    if pin and _built(root / pin):
        return root / pin
    try:
        builds = [d for d in root.iterdir() if COMMIT_RE.fullmatch(d.name) and _built(d)]
    except OSError:
        return None
    return max(builds, key=lambda d: (d / "boot.sha256").stat().st_mtime, default=None)


def _gate_deny(no_session: bool, session: str | None = None, agent: str = "main") -> str:
    lead = (
        "Denied: this call has no session_id, so the playbook gate cannot check it. "
        if no_session
        else "Denied: read the workflow bundle before you use this tool. "
    )
    bundle = _bundle_to_read()
    if bundle is None:
        return lead + (
            "No workflow bundle is built here. Start a new session, which builds it, or "
            "set PLAYBOOK_GATE=off in the environment variables and start a new session."
        )
    try:
        names = sorted(p.name for p in (bundle / "playbooks").glob("*.md") if p.is_file())
    except OSError:
        names = []
    choices = ", ".join(str(bundle / "playbooks" / name) for name in names) or str(
        bundle / "playbooks"
    )
    # boot.md is read once per session, so a boot marker for this same pin
    # means only the playbook is still owed. A pin's marker never counts for another pin.
    boot_read = (
        session is not None and _marker_path("boot", session, agent, bundle.name).exists()
    )
    if boot_read:
        return lead + (
            f"Read one playbook for your task in full, one of: {choices}. If this same "
            "call is denied again after you read it, stop retrying and tell the user."
        )
    return lead + (
        f"Read these files now, before you retry: {bundle / 'boot.md'} in full, then one "
        f"playbook for your task in full, one of: {choices}. If this same call is "
        "denied again after you read them, stop retrying and tell the user."
    )


def gate_verdict(event: dict) -> str | None:
    """A deny reason, or None when the tool call may run."""
    tool = event.get("tool_name")
    if isinstance(tool, str) and tool in GATE_ALLOWED_TOOLS:
        return None
    session = _session_key(event)
    if session is None:
        return _gate_deny(no_session=True)
    agent = _agent_key(event)
    for boot in _marker_dir().glob(f"boot-{session}-{agent}-*"):
        if _marker_path("playbook", session, agent, boot.name.rsplit("-", 1)[1]).exists():
            return None
    return _gate_deny(no_session=False, session=session, agent=agent)


def on_gate(event: dict) -> None:
    reason = gate_verdict(event)
    if reason is not None:
        _deny(reason)


MODES = {
    "prompt": on_prompt,
    "subagent": on_subagent,
    "stop": on_stop,
    "marker": on_marker,
    "gate": on_gate,
}
# The modes that only the playbook gate's shell lines run. PLAYBOOK_GATE=off turns them off.
PLAYBOOK_MODES = {"marker", "gate"}


def _read_event() -> dict:
    raw = sys.stdin.read()
    return json.loads(raw) if raw.strip() else {}


def main() -> int:
    if os.environ.get("CLAUDE_CODE_REMOTE") != "true":
        return 0
    if os.environ.get("GITHUB_ACTIONS") == "true":  # Actions always sets this
        return 0
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    handler = MODES.get(mode)
    if handler is None:
        return 0
    if mode in PLAYBOOK_MODES and os.environ.get("PLAYBOOK_GATE") == "off":
        return 0
    if mode == "gate":
        # No catch-all: an error exits non-zero, and the gate's shell line denies.
        handler(_read_event())
        return 0
    try:
        handler(_read_event())
    except Exception as exc:  # never wedge a session on a hook bug
        sys.stderr.write(f"workflow_rules {mode}: {exc}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
