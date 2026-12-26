"""Regression test: which jobs of claude-mention.yml run for a given comment.

Bot comments must never start a run. Only human OWNER, MEMBER or COLLABORATOR
comments that mention "@claude" start the write-capable claude-human job.
"""

import json
import re
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "claude-mention.yml"

_TOKEN = re.compile(
    r"\s*(?:(?P<str>'(?:[^']|'')*')|(?P<op>&&|\|\||==|!=|[()!,])|(?P<name>[A-Za-z_][A-Za-z0-9_.]*))"
)


def _tokenize(src):
    pos, out = 0, []
    src = src.strip()
    while pos < len(src):
        m = _TOKEN.match(src, pos)
        if not m:
            raise ValueError(f"cannot tokenize {src[pos:pos + 20]!r}")
        pos = m.end()
        if m.group("str") is not None:
            out.append(("str", m.group("str")[1:-1].replace("''", "'")))
        elif m.group("op"):
            out.append(("op", m.group("op")))
        else:
            out.append(("name", m.group("name")))
    return out


def _truthy(v):
    return v not in (None, False, 0, "")


def _fold(v):
    return v.lower() if isinstance(v, str) else v


def _contains(a, b):
    if isinstance(a, list):
        return any(_fold(x) == _fold(b) for x in a)
    return isinstance(a, str) and isinstance(b, str) and b.lower() in a.lower()


# GitHub's string functions and == compare case-insensitively, so these do too.
_FUNCS = {
    "contains": _contains,
    "startsWith": lambda a, b: isinstance(a, str) and isinstance(b, str) and a.lower().startswith(b.lower()),
    "endsWith": lambda a, b: isinstance(a, str) and isinstance(b, str) and a.lower().endswith(b.lower()),
    "fromJSON": lambda s: json.loads(s),
}


class _Parser:
    def __init__(self, tokens, ctx):
        self.t, self.i, self.ctx = tokens, 0, ctx

    def peek(self):
        return self.t[self.i] if self.i < len(self.t) else (None, None)

    def eat(self, val=None):
        tok = self.t[self.i]
        if val is not None and tok[1] != val:
            raise ValueError(f"expected {val!r}, got {tok!r}")
        self.i += 1
        return tok

    def or_(self):
        left = self.and_()
        while self.peek() == ("op", "||"):
            self.eat()
            right = self.and_()
            left = left if _truthy(left) else right
        return left

    def and_(self):
        left = self.eq()
        while self.peek() == ("op", "&&"):
            self.eat()
            right = self.eq()
            left = right if _truthy(left) else left
        return left

    def eq(self):
        left = self.unary()
        while self.peek() in (("op", "=="), ("op", "!=")):
            op = self.eat()[1]
            right = self.unary()
            same = _fold(left) == _fold(right)
            left = same if op == "==" else not same
        return left

    def unary(self):
        if self.peek() == ("op", "!"):
            self.eat()
            return not _truthy(self.unary())
        return self.atom()

    def atom(self):
        kind, val = self.eat()
        if kind == "str":
            return val
        if (kind, val) == ("op", "("):
            v = self.or_()
            self.eat(")")
            return v
        if kind == "name":
            if self.peek() == ("op", "("):
                self.eat()
                args = []
                if self.peek() != ("op", ")"):
                    args.append(self.or_())
                    while self.peek() == ("op", ","):
                        self.eat()
                        args.append(self.or_())
                self.eat(")")
                return _FUNCS[val](*args)
            if val == "null":
                return None
            cur = self.ctx
            for part in val.split("."):
                cur = cur.get(part) if isinstance(cur, dict) else None
            return cur
        raise ValueError(f"unexpected token {(kind, val)!r}")


def evaluate_value(expr, ctx):
    """Like evaluate, but returns the value (GitHub's 'cond && a || b' picks a string)."""
    p = _Parser(_tokenize(expr), ctx)
    result = p.or_()
    assert p.i == len(p.t), "trailing tokens in expression"
    return result


def evaluate(expr, ctx):
    """Evaluate the subset this workflow uses: && || ! == != contains startsWith endsWith fromJSON,
    quoted strings and dotted lookups. Indexing and ternaries are not supported."""
    return _truthy(evaluate_value(expr, ctx))


def _payload(login, body, association="NONE", app=None):
    return {
        "github": {
            "event": {
                "comment": {
                    "body": body,
                    "user": {"login": login},
                    "author_association": association,
                    "performed_via_github_app": app,
                }
            }
        }
    }


def _runs(payload):
    wf = yaml.safe_load(WORKFLOW.read_text())
    runs = {}
    for name, job in wf["jobs"].items():
        if evaluate(str(job["if"]), payload):
            assert "permissions" in job, (
                f"{name} has no permissions block, so GitHub gives it the repo default (write)"
            )
            runs[name] = job["permissions"]
    return runs


def _writes_contents(perms):
    return perms.get("contents") == "write"


CASES = [
    ("a_bot_handoff", _payload("cursor[bot]", "@claude handoff-review please check the diff"), "none"),
    (
        "b_bot_quoted_mention",
        _payload("cursor[bot]", "Quoting the bot: > @claude handoff-review and also @claude review"),
        "none",
    ),
    ("c_bot_no_mention", _payload("cursor[bot]", "Auto-review found two issues in server.py"), "none"),
    ("d_bot_plain_mention", _payload("simibot[bot]", "@claude review please"), "none"),
    ("e_claude_bot", _payload("claude[bot]", "@claude handoff-review"), "none"),
    ("f_owner_mention", _payload("octocat", "@claude review", association="OWNER"), "human-write"),
    ("j_collaborator_mention", _payload("octocat", "@claude review", association="COLLABORATOR"), "human-write"),
    ("g_member_no_mention", _payload("octocat", "hello", association="MEMBER"), "none"),
    ("h_bot_member_assoc", _payload("cursor[bot]", "@claude review", association="MEMBER"), "none"),
    ("i_app_owner_assoc", _payload("some-app", "@claude review", association="OWNER", app={"slug": "x"}), "none"),
]


@pytest.mark.parametrize("payload,expected", [c[1:] for c in CASES], ids=[c[0] for c in CASES])
def test_which_jobs_run(payload, expected):
    runs = _runs(payload)
    if expected == "none":
        assert runs == {}, f"jobs ran that must not: {sorted(runs)}"
    else:
        assert set(runs) == {"claude-human"}, f"jobs that ran: {sorted(runs)}"
        assert _writes_contents(runs["claude-human"]), f"human run lacks contents: write: {runs['claude-human']}"


def test_workflow_denies_default_permissions():
    wf = yaml.safe_load(WORKFLOW.read_text())
    assert wf.get("permissions") == {}, (
        "the workflow needs a top-level `permissions: {}`. Without it, any job that omits its own "
        "block gets the repo default token (write)."
    )

def _load():
    return yaml.safe_load(WORKFLOW.read_text())


def _human():
    return _load()["jobs"]["claude-human"]


def _step(uses_prefix=None, name=None):
    steps = _human()["steps"]
    if uses_prefix is not None:
        found = [s for s in steps if str(s.get("uses", "")).startswith(uses_prefix)]
        assert len(found) == 1, f"expected one step using {uses_prefix}, found {len(found)}"
        return found[0]
    found = [s for s in steps if s.get("name") == name]
    assert len(found) == 1, f"expected one step named {name!r}, found {len(found)}"
    return found[0]


def test_human_job_times_out_after_45_minutes():
    # A hung agent would otherwise hold contents: write until the runner default (6h).
    assert _human()["timeout-minutes"] == 45


def test_checkout_is_pinned_and_does_not_persist_the_workflow_token():
    # Same pin as the review job. The action replaces checkout credentials with its
    # own token before Claude runs, so git push still works without a persisted
    # checkout token sitting in .git/config.
    step = _step(uses_prefix="actions/checkout")
    assert step["uses"] == "actions/checkout@11d5960a326750d5838078e36cf38b85af677262"
    assert step["with"]["persist-credentials"] is False


_GIT_TOOLS = {
    "Bash(git diff:*)",
    "Bash(git log:*)",
    "Bash(git show:*)",
    "Bash(git blame:*)",
    "Bash(git status:*)",
}
_PYTEST_TOOLS = {
    "Bash(timeout 600 python -m pytest:*)",
    "Bash(timeout 600 pytest:*)",
}
_REPO = "cryptoreporthub/subnet-dashboard"


def _origin_step():
    return _step(name="Check whether the PR comes from this repository")


def _run_origin(event, *, review_head=None, issue_is_pr=False, gh=None, tmp_path):
    """Run the origin step's real shell script with a fake gh. gh is the head repo it prints,
    or None to make the lookup fail. Returns (same_repo output, combined stdout and stderr)."""
    import os
    import subprocess

    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "gh"
    fake.write_text("#!/bin/sh\nexit 1\n" if gh is None else f"#!/bin/sh\necho '{gh}'\n")
    fake.chmod(0o755)
    out = tmp_path / "output"
    out.write_text("")
    env = {
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "GH_TOKEN": "SECRET-TOKEN-VALUE",
        "EVENT_NAME": event,
        "REPO": _REPO,
        "REVIEW_COMMENT_HEAD_REPO": review_head or "",
        "ISSUE_IS_PR": "true" if issue_is_pr else "false",
        "ISSUE_NUMBER": "7",
        "GITHUB_OUTPUT": str(out),
    }
    proc = subprocess.run(["bash", "-e", "-c", _origin_step()["run"]], env=env, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert "SECRET-TOKEN-VALUE" not in proc.stdout + proc.stderr + out.read_text()
    values = dict(line.split("=", 1) for line in out.read_text().splitlines())
    return values["same_repo"], proc.stdout + proc.stderr


@pytest.mark.parametrize(
    "case, expected",
    [
        (dict(event="issue_comment", issue_is_pr=True, gh=_REPO), "true"),
        (dict(event="issue_comment", issue_is_pr=True, gh="someone/fork"), "false"),
        (dict(event="issue_comment", issue_is_pr=True, gh=None), "false"),  # lookup failure fails closed
        (dict(event="issue_comment", issue_is_pr=True, gh="null"), "false"),  # deleted fork
        (dict(event="issue_comment", issue_is_pr=True, gh=""), "false"),
        (dict(event="issue_comment", issue_is_pr=False, gh=_REPO), "false"),  # plain issue
        (dict(event="pull_request_review_comment", review_head=_REPO), "true"),
        (dict(event="pull_request_review_comment", review_head="someone/fork"), "false"),
        (dict(event="pull_request_review_comment", review_head=""), "false"),
    ],
)
def test_origin_step_decides_same_repo_and_fails_closed(case, expected, tmp_path):
    assert _run_origin(tmp_path=tmp_path, **case)[0] == expected


def _resolved_allowed_tools(same_repo):
    import shlex

    raw = _step(uses_prefix="anthropics/claude-code-action")["with"]["claude_args"]

    def sub(m):
        return evaluate_value(m.group(1), {"steps": {"origin": {"outputs": {"same_repo": same_repo}}}})

    args = shlex.split(re.sub(r"\$\{\{(.*?)\}\}", sub, raw))
    assert args.count("--allowedTools") == 1, "expected exactly one --allowedTools"
    value = args[args.index("--allowedTools") + 1]
    for flag in ("--allowed-tools", "--allowedtools", "--dangerously-skip-permissions", "--permission-mode"):
        assert flag not in args, f"{flag} must not be set"
    allowed = value.split(",")
    assert len(allowed) == len(set(allowed)), f"duplicate entries: {allowed}"
    return set(allowed)


def test_same_repo_runs_get_exactly_git_and_time_limited_pytest():
    assert _resolved_allowed_tools("true") == _GIT_TOOLS | _PYTEST_TOOLS


@pytest.mark.parametrize("same_repo", ["false", "", None])
def test_fork_and_unknown_runs_get_only_read_only_git(same_repo):
    # Pytest on fork code would load the fork's conftest.py, so it is not allowed there.
    assert _resolved_allowed_tools(same_repo) == _GIT_TOOLS


# Options on the allowed git commands that write a file, run a command, or read
# outside the repository (Gemini and Replit reviews of PR 1727, Dec 15).
_REQUIRED_DENY = {
    "Read(//proc/**)",
    "Grep(//proc/**)",
    "Glob(//proc/**)",
    "Bash(git diff*--output*)",
    "Bash(git log*--output*)",
    "Bash(git show*--output*)",
    "Bash(git diff*--ext-diff*)",
    "Bash(git log*--ext-diff*)",
    "Bash(git show*--ext-diff*)",
    "Bash(git diff*--textconv*)",
    "Bash(git log*--textconv*)",
    "Bash(git show*--textconv*)",
    "Bash(git diff*-O*)",
    "Bash(git log*-O*)",
    "Bash(git show*-O*)",
    "Bash(git diff*--no-index*)",
    "Bash(git diff* /**)",
    "Bash(git diff* ..*)",
    "Bash(git blame*--con*)",
    "Bash(git blame*--ignore-revs-*)",
    "Bash(git log*--show-signature*)",
    "Bash(git show*--show-signature*)",
}


def _claude_args(same_repo):
    import shlex

    raw = _step(uses_prefix="anthropics/claude-code-action")["with"]["claude_args"]

    def sub(m):
        return evaluate_value(m.group(1), {"steps": {"origin": {"outputs": {"same_repo": same_repo}}}})

    return shlex.split(re.sub(r"\$\{\{(.*?)\}\}", sub, raw))


@pytest.mark.parametrize("same_repo", ["true", "false", "", None])
def test_git_grep_is_not_allowed_for_any_run(same_repo):
    # git grep -O runs a pager command, so it is not read-only.
    allowed = _resolved_allowed_tools(same_repo)
    assert not any("git grep" in entry for entry in allowed), allowed
    assert "git grep" not in " ".join(_claude_args(same_repo))


def test_dangerous_git_options_and_proc_reads_are_disallowed():
    args = _claude_args("true")
    assert args.count("--disallowedTools") == 1, "expected exactly one --disallowedTools"
    deny = args[args.index("--disallowedTools") + 1].split(",")
    missing = _REQUIRED_DENY - set(deny)
    assert not missing, f"missing deny entries: {sorted(missing)}"
    # Lines starting with # inside the folded claude_args scalar are not comments;
    # they become CLI arguments.
    assert "#" not in args, "claude_args contains a # token"
    assert _claude_args("false")[args.index("--disallowedTools") + 1] == args[args.index("--disallowedTools") + 1]


def test_install_steps_run_only_for_same_repo_prs_and_after_the_origin_check():
    steps = _human()["steps"]
    origin = steps.index(_origin_step())
    installs = [_step(uses_prefix="actions/setup-python"), _step(name="Install dependencies")]
    for step in installs:
        assert steps.index(step) > origin
        for same_repo, runs in (("true", True), ("false", False), ("", False), (None, False)):
            ctx = {"steps": {"origin": {"outputs": {"same_repo": same_repo}}}}
            assert evaluate(step["if"], ctx) is runs
    assert origin < steps.index(_step(uses_prefix="anthropics/claude-code-action"))


def test_origin_token_is_scoped_to_that_step():
    # Only the origin step gets the job token in its environment.
    assert "GH_TOKEN" in _origin_step()["env"]
    for step in _human()["steps"]:
        if step.get("id") != "origin":
            assert "GH_TOKEN" not in step.get("env", {})
    assert "GH_TOKEN" not in _human().get("env", {})


def test_human_job_opts_into_subprocess_env_scrub():
    # The scrub without the sandbox deps would stall Bash calls, as it did on the review job.
    assert _human()["env"]["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] == "1"


def test_sandbox_dependencies_are_installed_before_claude():
    # Mirror of the review job: install bubblewrap and socat, then fail loudly if
    # bwrap cannot start, before a secret-holding run begins.
    steps = _human()["steps"]
    install = _step(name="Install Bash sandbox dependencies")
    assert steps.index(install) < steps.index(_step(uses_prefix="anthropics/claude-code-action"))
    assert "bubblewrap socat" in install["run"]
    assert "apparmor_restrict_unprivileged_userns=0" in install["run"]
    assert "continue-on-error" not in install
    assert "bwrap --unshare-all" in install["run"]

def test_human_job_uses_only_user_setting_sources():
    import shlex
    args = shlex.split(_step(uses_prefix="anthropics/claude-code-action")["with"]["claude_args"])
    assert "--setting-sources" in args
    assert args[args.index("--setting-sources") + 1] == "user"
    # The only other arg is the model, as Joshua chose.
    assert "--model" in args and args[args.index("--model") + 1] == "sonnet"


def test_human_job_uses_only_the_actions_own_mcp_servers():
    # The mention job runs the action in tag mode, which passes its GitHub servers with
    # --mcp-config; --strict-mcp-config keeps those and drops any other MCP source.
    import shlex
    args = shlex.split(_step(uses_prefix="anthropics/claude-code-action")["with"]["claude_args"])
    assert "--strict-mcp-config" in args


def test_header_says_the_job_holds_the_login_and_a_push_token():
    # The header must not claim the job runs without secrets: it holds the Claude login
    # and a token that can push, so the trigger check is the protection.
    header = WORKFLOW.read_text().split("\non:\n", 1)[0]
    flat = " ".join(line.lstrip("# ").strip() for line in header.splitlines())
    assert "holds the Claude login (CLAUDE_CODE_OAUTH_TOKEN)" in flat
    assert "token that can push" in flat
    assert "only an owner, member or collaborator can start it" in flat
    assert "never given the repo secret" not in flat.lower()
