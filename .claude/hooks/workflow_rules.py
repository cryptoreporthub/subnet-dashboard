#!/usr/bin/env python3
"""Claude Code hooks that enforce this repo's session workflow.

One script, three modes, picked by the first argument:

  prompt    UserPromptSubmit: restate the workflow rules every turn.
  subagent  PreToolUse on Agent/Task: deny a subagent that would not run on
            Sonnet or Haiku. The opus-advisor agent is denied too: reviews use
            the built-in advisor tool.
  stop      Stop: block the end of a turn whose last tool work came after
            the last advisor call. Re-checks after each block (so work done on
            the advisor's FIX FIRST is reviewed too), up to MAX_STOP_BLOCKS
            blocks per turn.

Active only in Claude Code cloud sessions (CLAUDE_CODE_REMOTE=true) and never
under GitHub Actions (GITHUB_ACTIONS=true), so the Claude review and mention
workflows in this repo run without these rules.
Stdlib only. Any error in this script allows the action, so a broken hook
never wedges a session.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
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
# Workflow starts agents from a script, which this gate can't check: it is
# denied, so agents go through the Agent tool and its model check. (The other
# known route, a skill with context: fork, is in the ponytail below.)
SCRIPTED_AGENT_TOOLS = {"Workflow"}
# Tools that change nothing, so they don't count as work: bookkeeping, and
# read-only lookups, so a turn that only reads and answers needs no advisor.
# Bash counts unless _bash_read_only proves the command read-only.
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
# ponytail: names are matched exactly and there is no verb guessing: only the
# MCP reads listed here are not work; every other MCP tool counts.
READ_ONLY_MCP_TOOLS = {
    "mcp__github__pull_request_read", "mcp__github__issue_read",
    "mcp__github__get_commit", "mcp__github__list_commits",
    "mcp__github__get_check_run", "mcp__memory__memory_read", "mcp__memory__memory_list",
    "mcp__Ditto__search_memories", "mcp__Ditto__search_memories_in_subjects",
    "mcp__Ditto__search_subjects", "mcp__Ditto__search_connector_catalog",
    "mcp__Ditto__search_models", "mcp__Ditto__fetch_memories",
}

GIT_READ_SUBCOMMANDS = {
    "show", "log", "diff", "grep", "ls-remote", "rev-parse", "merge-base", "cat-file", "ls-files",
}
GIT_BAD_FLAGS = ("--output", "-O", "--open-files-in-pager", "--ext-diff")
GH_BAD_FLAGS = {"-X", "--method", "-f", "-F", "--field", "--raw-field", "--input"}
# Long options take any unique prefix (gitcli, pflag), so --outp is --output.
GIT_BAD_LONG = ("--output", "--open-files-in-pager", "--ext-diff")
GH_BAD_LONG = ("--method", "--field", "--raw-field", "--input")
PIPE_FILTERS = {"head", "tail", "grep", "jq", "wc", "echo", "sort", "uniq", "cut", "tr"}
SORT_SHORT = re.compile(r"-[rnufbdiMVRhgs]+")
SORT_LONG = {
    "--reverse", "--numeric-sort", "--unique", "--ignore-case", "--human-numeric-sort",
    "--version-sort", "--ignore-leading-blanks", "--dictionary-order", "--stable",
    "--general-numeric-sort", "--month-sort",
}
SED_SCRIPT = re.compile(r"\d+(,\d+)?p(;\d+(,\d+)?p)*")


def _filter_ok(cmd: list[str]) -> bool:
    name, args = cmd[0], cmd[1:]
    if name == "sed":
        return len(args) == 2 and args[0] == "-n" and bool(SED_SCRIPT.fullmatch(args[1]))
    if name not in PIPE_FILTERS:
        return False
    if name == "sort":  # value-taking options (-o, -T, --compress-program) write or run, so allowlist
        return all(SORT_SHORT.fullmatch(a) or a in SORT_LONG for a in args)
    if name == "uniq":  # a positional is an input or output file; only -f/-s/-w take a number
        return all(a.startswith("-") or (i and args[i - 1] in ("-f", "-s", "-w") and a.isdigit())
                   for i, a in enumerate(args))
    return True


def _long_prefix_hit(arg: str, bad_longs: tuple[str, ...]) -> bool:
    name = arg.split("=", 1)[0]
    return len(name) > 2 and any(bad.startswith(name) for bad in bad_longs)


def _git_ok(args: list[str]) -> bool:
    if args[:1] == ["--no-pager"]:
        args = args[1:]
    if args[:1] == ["-C"]:
        args = args[2:]
    if not args or args[0] not in GIT_READ_SUBCOMMANDS:
        return False
    for a in args:
        if any(c in a for c in "*?["):  # the shell expands a glob after we classify, e.g. a file named --output=x
            return False
        if a.startswith(GIT_BAD_FLAGS):
            return False
        if a.startswith("--") and _long_prefix_hit(a, GIT_BAD_LONG):
            return False
        # A short cluster such as -iOtouch carries -O inside it.
        if a.startswith("-") and not a.startswith("--") and len(a) > 2 and "O" in a:
            return False
    return True


def _gh_ok(args: list[str]) -> bool:
    if args[:1] != ["api"]:
        return False
    for a in args:
        if a in GH_BAD_FLAGS or a.startswith(("--method=", "--field=", "--raw-field=", "--input=")):
            return False
        if a.startswith("--") and _long_prefix_hit(a, GH_BAD_LONG):
            return False
        # gh accepts combined shorthand, so -iXDELETE sets the method.
        if a.startswith("-") and not a.startswith("--") and len(a) > 2 and set("XfF") & set(a):
            return False
        # The shell expands * and ? before gh runs, so a file named -X could become a flag.
        if set("*?") & set(a):
            return False
        if a.strip("/") == "graphql":
            return False
    return True


def _bash_read_only(tool_input: object) -> bool:
    """True only for a command proven read-only; anything unparsed or unknown is work."""
    if not isinstance(tool_input, dict) or tool_input.get("run_in_background"):
        return False
    command = tool_input.get("command")
    # $ and { and ~ expand in the shell (variables, brace lists, home), so the text is not what runs.
    if not isinstance(command, str) or any(c in command for c in "`\n\r${~") or "$(" in command:
        return False
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        lexer.commenters = ""  # bash keeps a mid-word # literal; shlex would drop the rest
        tokens = list(lexer)
    except ValueError:
        return False
    commands: list[list[list[str]]] = [[[]]]  # commands split at ; && ||, each a pipeline of stages
    i = 0
    while i < len(tokens):
        tok, nxt = tokens[i], (tokens[i + 1] if i + 1 < len(tokens) else None)
        segments = commands[-1]
        if (tok, nxt) in ((">", "/dev/null"), (">&", "1")):
            if segments[-1][-1:] in (["1"], ["2"]):
                segments[-1].pop()  # the fd number of 2>&1 / 2>/dev/null
            i += 2
        elif tok == "|":
            segments.append([])
            i += 1
        elif tok in (";", "&&", "||"):
            commands.append([[]])
            i += 1
        elif tok and set(tok) <= set("();<>|&"):
            return False
        else:
            segments[-1].append(tok)
            i += 1
    return all(_command_ok(c) for c in commands)


def _command_ok(segments: list[list[str]]) -> bool:
    if any(not seg for seg in segments):
        return False
    head, filters = segments[0], segments[1:]
    if head[0] == "git":
        head_ok = _git_ok(head[1:])
    elif head[0] == "gh":
        head_ok = _gh_ok(head[1:])
    else:
        head_ok = head[0] == "echo" or (head[0] == "cd" and len(head) == 2)
    return head_ok and all(_filter_ok(f) for f in filters)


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
    _emit(
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        }
    )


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
    name = block.get("name")
    return (
        block.get("type") == "tool_use"
        and not _is_advisor(block)
        and name not in NON_WORK_TOOLS
        and name not in READ_ONLY_MCP_TOOLS
        and not (name == "Bash" and _bash_read_only(block.get("input")))
    )


def turn_summary(turn: list[dict]) -> tuple[bool, bool, bool]:
    """(did tool work, consulted the advisor after the last work, latest advisor call errored).

    ponytail: any advisor call counts, whatever its verdict. A FIX FIRST that
    is answered with text and no work lets the turn end; the gate makes sure
    the advisor saw the final state, not that its advice was taken. Reading
    the verdict would need the agent's reply format to be a contract.

    An advisor call whose result is an error does not count: no review ran.
    Work clears an earlier advisor call. An advisor call in the same message
    as work does not count, since the two run side by side and the advisor
    cannot see that work's result. The errored flag likewise only counts when
    the errored call came after the last work: later work was never offered to
    the advisor.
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

    worked = consulted = errored = False
    for blocks in _messages(turn):
        if any(_is_work(b) for b in blocks):
            worked, consulted, errored = True, False, False
        elif any(_is_advisor(b) for b in blocks):
            ok = any(reviewed(b) for b in blocks)
            consulted, errored = consulted or ok, not ok
    return worked, consulted, errored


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
        worked, consulted, errored = turn_summary(entries[start + 1 :])
    except Exception:
        # A transcript the summary can't read is treated as work with no
        # review, so the turn blocks (still capped at MAX_STOP_BLOCKS) rather
        # than ending unchecked through main()'s fail-open.
        worked, consulted, errored = True, False, False
    if not worked or consulted:
        return
    if count >= 1 and errored:
        # The advisor itself is failing: end the turn rather than loop on it.
        _emit({"systemMessage": "Advisor errored; this turn ended unreviewed."})
        return
    if not _record_block(event, entries, start, count + 1) and event.get("stop_hook_active"):
        return
    _emit(
        {
            "decision": "block",
            "reason": STOP_REASON,
        }
    )


MODES = {"prompt": on_prompt, "subagent": on_subagent, "stop": on_stop}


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
