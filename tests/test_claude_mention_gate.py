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
SESSION_START = (
    Path(__file__).resolve().parent.parent / ".claude" / "hooks" / "session-start.sh"
)
PSTACK_BUNDLE_SHA = "53f1161a6a549a5319d655943296ce875c12efda"
CODE_REVIEW_PLUGIN_SHA = "c9308d8f85c0dd11919e9c9620743e5246980241"
PINNED_CODE_REVIEW_MARKETPLACE = "pinned-code-review"
PINNED_MARKETPLACE_TEMP = "${{ runner.temp }}/pinned-code-review-marketplace"
CHECKOUT_PIN = "actions/checkout@11d5960a326750d5838078e36cf38b85af677262"
_BUNDLE_SHA_RE = re.compile(r'^bundle_sha="([0-9a-f]{40})"$', re.MULTILINE)


def _session_start_bundle_sha():
    m = _BUNDLE_SHA_RE.search(SESSION_START.read_text())
    assert m, "session-start.sh must declare bundle_sha"
    return m.group(1)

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


def evaluate(expr, ctx):
    """Evaluate the subset this workflow uses: && || ! == != contains startsWith endsWith fromJSON,
    quoted strings and dotted lookups. Indexing and ternaries are not supported."""
    p = _Parser(_tokenize(expr), ctx)
    result = p.or_()
    assert p.i == len(p.t), "trailing tokens in expression"
    return _truthy(result)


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
    # Repo checkout is the first step (a second sparse checkout loads pstack-skills).
    # The action replaces checkout credentials with its own token before Claude runs,
    # so git push still works without a persisted checkout token in .git/config.
    step = _human()["steps"][0]
    assert step["uses"] == CHECKOUT_PIN
    assert step["with"]["persist-credentials"] is False
    assert "path" not in step.get("with", {})


def test_pstack_bundle_sha_matches_session_start_hook():
    assert PSTACK_BUNDLE_SHA == _session_start_bundle_sha()


def test_pinned_pstack_checkout_is_sparse_and_does_not_persist_credentials():
    step = _step(name="Checkout pinned pstack skills")
    assert step["uses"] == CHECKOUT_PIN
    with_ = step["with"]
    assert with_["ref"] == PSTACK_BUNDLE_SHA
    assert with_["sparse-checkout"] == "pstack-skills"
    assert with_["path"] == ".pstack-src"
    assert with_["persist-credentials"] is False


def test_pinned_code_review_checkout_is_sparse_and_does_not_persist_credentials():
    step = _step(name="Checkout pinned code-review plugin")
    assert step["uses"] == CHECKOUT_PIN
    with_ = step["with"]
    assert with_["repository"] == "anthropics/claude-plugins-official"
    assert with_["ref"] == CODE_REVIEW_PLUGIN_SHA
    assert with_["path"] == ".code-review-src"
    assert with_["sparse-checkout"] == "plugins/code-review"
    assert with_["persist-credentials"] is False


def test_assembled_marketplace_uses_non_reserved_name_under_runner_temp():
    assemble = _step(name="Assemble pinned code-review marketplace")
    run = assemble["run"]
    assert PINNED_MARKETPLACE_TEMP in run
    assert f'"name":"{PINNED_CODE_REVIEW_MARKETPLACE}"' in run.replace(" ", "")
    assert "rm -rf" in run and ".code-review-src" in run
    assert "claude-plugins-official" not in run


def test_code_review_plugin_is_verified_before_claude():
    steps = _human()["steps"]
    verify = _step(name="Verify code-review plugin")
    action = _step(uses_prefix="anthropics/claude-code-action")
    assert steps.index(verify) < steps.index(action)
    assert PINNED_MARKETPLACE_TEMP in verify["run"]
    assert "plugin.json" in verify["run"]


def test_plugin_prep_steps_run_before_claude():
    steps = _human()["steps"]
    action = _step(uses_prefix="anthropics/claude-code-action")
    for name in (
        "Checkout pinned pstack skills",
        "Assemble pstack plugin",
        "Verify pstack plugin",
        "Checkout pinned code-review plugin",
        "Assemble pinned code-review marketplace",
        "Verify code-review plugin",
    ):
        assert steps.index(_step(name=name)) < steps.index(action)


def test_human_job_opts_into_subprocess_env_scrub():
    # claude_args sets model, setting-sources, MCP strict, and one --plugin-dir for pstack.
    # The scrub without sandbox deps would stall Bash, as it did on the review job.
    assert _human()["env"]["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] == "1"
    args = _step(uses_prefix="anthropics/claude-code-action")["with"]["claude_args"]
    # Tag mode adds its own --allowedTools and the action merges every occurrence,
    # so this list is added to the defaults. It must stay exactly this set: the
    # subagent and skill tools plus read-only git, never pytest or bare Bash.
    import shlex
    tokens = shlex.split(args)
    assert tokens.count("--allowedTools") == 1
    allowed = tokens[tokens.index("--allowedTools") + 1].split(",")
    # .venv/bin/pytest is deliberately absent: the action's untrusted-PR deny list
    # blocks pytest/python/python3 by prefix but not this path (Replit, #1770).
    assert not any(".venv" in tool for tool in allowed)
    # Bash(git diff:*) is deliberately absent: it also permits
    # `git diff --no-index -- .git/config /dev/null`, which prints the token in
    # .git/config (Replit, #1770).
    assert "Bash(git diff:*)" not in allowed
    assert not any(tool.startswith("Bash(git diff") for tool in allowed)
    # pytest in any form is deliberately absent: it runs PR-controlled code in
    # this job, which holds the Claude login and a push token (Replit, #1770).
    assert not any("pytest" in tool for tool in allowed)
    for absent in ("Bash(pytest:*)", "Bash(python -m pytest:*)", "Bash(python3 -m pytest:*)", "Bash(.venv/bin/pytest:*)", "Bash(git diff:*)"):
        assert absent not in allowed
    assert allowed == [
        "Agent",
        "Skill",
        "Bash(git log:*)",
        "Bash(git show:*)",
        "Bash(git status:*)",
        "Bash(git merge-base:*)",
    ]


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
    action = _step(uses_prefix="anthropics/claude-code-action")
    with_block = action["with"]
    # claude-code-action@4411a9e9 overwrites duplicate --plugin-dir; pstack uses
    # --plugin-dir and code-review via pinned local marketplace path.
    assert with_block["plugins"] == f"code-review@{PINNED_CODE_REVIEW_MARKETPLACE}"
    assert with_block["plugin_marketplaces"] == PINNED_MARKETPLACE_TEMP
    args = shlex.split(with_block["claude_args"])
    assert "--setting-sources" in args
    assert args[args.index("--setting-sources") + 1] == "user"
    assert "--model" in args and args[args.index("--model") + 1] == "sonnet"
    # Joshua approved --effort high for @claude mentions (Dec 27). The action
    # passes it through claude_args to the CLI as extraArgs.
    assert args.count("--effort") == 1
    assert args[args.index("--effort") + 1] == "high"
    assert "--strict-mcp-config" in args
    assert args.count("--plugin-dir") == 1
    assert args[args.index("--plugin-dir") + 1] == "${{ runner.temp }}/pstack-plugin"


def test_human_job_uses_only_the_actions_own_mcp_servers():
    # The mention job runs the action in tag mode, which passes its GitHub servers with
    # --mcp-config; --strict-mcp-config keeps those and drops any other MCP source.
    import shlex
    args = shlex.split(_step(uses_prefix="anthropics/claude-code-action")["with"]["claude_args"])
    assert args.count("--strict-mcp-config") == 1


def test_header_says_the_job_holds_the_login_and_a_push_token():
    # The header must not claim the job runs without secrets: it holds the Claude login
    # and a token that can push, so the trigger check is the protection.
    header = WORKFLOW.read_text().split("\non:\n", 1)[0]
    flat = " ".join(line.lstrip("# ").strip() for line in header.splitlines())
    assert "holds the Claude login (CLAUDE_CODE_OAUTH_TOKEN)" in flat
    assert "token that can push" in flat
    assert "only an owner, member or collaborator can start it" in flat
    assert "never given the repo secret" not in flat.lower()
