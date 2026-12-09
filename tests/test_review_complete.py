"""Strict-marker tests for the review-complete evaluator. No network."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / ".github" / "scripts" / "review_complete.py"
FIXTURES = json.loads(
    (
        Path(__file__).resolve().parent / "fixtures" / "review_complete_payloads.json"
    ).read_text(encoding="utf-8")
)

HEAD = "a" * 40
OLD = "b" * 40
WHEN = "2026-12-08T12:00:00Z"
HEAD_AT = "2026-12-01T00:00:00Z"
BLOCK_WORDS = (
    "BLOCK",
    "CHANGES REQUESTED",
    "REQUEST CHANGES",
    "DO NOT MERGE",
    "NOT READY",
    "ISSUES FOUND",
    "REJECT",
    "FAIL",
    "FAILED",
    "MODIFY",
    "REVISE",
)


def _load():
    spec = importlib.util.spec_from_file_location("review_complete", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules["review_complete"] = module
    spec.loader.exec_module(module)
    return module


RC = _load()


def comment(body, **kwargs):
    return {
        "id": kwargs.get("id", 1),
        "user": {"login": kwargs.get("login", "cryptoreporthub")},
        "body": body,
        "created_at": kwargs.get("created_at", WHEN),
        "updated_at": kwargs.get("updated_at", kwargs.get("created_at", WHEN)),
        "performed_via_github_app": kwargs.get("app", None),
    }


def review(**kwargs):
    return {
        "id": kwargs.get("id", 10),
        "user": {"login": kwargs.get("login", "cursor[bot]")},
        "body": kwargs.get("body", ""),
        "state": kwargs.get("state", "COMMENTED"),
        "commit_id": kwargs.get("commit_id", HEAD),
        "submitted_at": kwargs.get("submitted_at", WHEN),
    }


def passes(head=HEAD):
    return [
        comment(f"REPLIT: PASS @ {head}", id=1),
        comment(f"GEMINI: PASS @ {head}", id=2, created_at="2026-12-08T12:00:01Z"),
        review(
            body=f"VERDICT: PASS @ {head}",
            id=3,
            commit_id=head,
            submitted_at="2026-12-08T12:00:02Z",
        ),
        review(
            login="ditto-code[bot]",
            state="APPROVED",
            body=f"<!-- ditto-review-verdict:v1:APPROVE:{head} -->",
            id=4,
            commit_id=head,
            submitted_at="2026-12-08T12:00:03Z",
        ),
    ]


def _role_of(body: str) -> str:
    if "ditto-review-verdict" in body:
        return "ditto"
    folded = body.upper()
    if "VERDICT" in folded and "REPLIT" not in folded and "GEMINI" not in folded:
        return "cursor"
    if folded.lstrip("`").startswith("VERDICT") or body.startswith("**VERDICT"):
        return "cursor"
    if "GEMINI" in body.upper() or "GEMINI" in body:
        return "gemini"
    return "replit"


def _one(body: str):
    role = _role_of(body)
    if role == "ditto":
        item = review(login="ditto-code[bot]", state="COMMENTED", body=body)
    elif role == "cursor":
        item = review(body=body)
    else:
        item = comment(body)
    return role, RC.evaluate([item], HEAD, head_committed_at=HEAD_AT)


def _reason(result, role):
    return (result.shadow or {}).get(role, {}).get("pending_reason")


def test_requirements_drop_markdown_and_pin_pyyaml():
    text = (REPO / "requirements.txt").read_text(encoding="utf-8")
    assert "markdown-it-py" not in text
    assert "PyYAML==6.0.4" in text
    assert not hasattr(RC, "_MD")


def test_all_four_passes_succeed_with_crlf_bom_and_uppercase_hex():
    mixed = "aB" * 20
    body = "\ufeff" + f"REPLIT: PASS @ {mixed.upper()}\r\n\r\nnotes\t"
    items = passes(mixed)
    items[0] = comment(body, id=1)
    result = RC.evaluate(items, mixed.lower())
    assert result.conclusion == "success"
    assert result.verdicts == {
        "replit": "PASS",
        "gemini": "PASS",
        "cursor": "PASS",
        "ditto": "PASS",
    }
    assert result.title == "review-complete"


def test_pass_with_nits_is_a_pass_and_named_in_the_summary():
    items = passes()
    items[2] = review(body=f"VERDICT: PASS-WITH-NITS @ {HEAD}", id=3)
    result = RC.evaluate(items, HEAD)
    assert result.conclusion == "success"
    assert result.verdicts["cursor"] == "PASS-WITH-NITS"
    assert "nits: cursor" in result.summary


def test_owner_leading_block_carries_both_roles_then_notes():
    body = f"REPLIT: PASS @ {HEAD}\nGEMINI: PASS-WITH-NITS @ {HEAD}\n\nnotes"
    result = RC.evaluate([comment(body)], HEAD, head_committed_at=HEAD_AT)
    assert result.verdicts["replit"] == "PASS"
    assert result.verdicts["gemini"] == "PASS-WITH-NITS"


def test_same_role_line_2_does_not_overwrite_line_1_block():
    items = passes()
    items[0] = comment(
        f"REPLIT: BLOCK @ {HEAD}\nREPLIT: PASS @ {HEAD}",
        id=1,
    )
    result = RC.evaluate(items, HEAD, head_committed_at=HEAD_AT)
    assert result.verdicts["replit"] == "BLOCK"
    assert result.conclusion != "success"


def test_pass_at_an_older_commit_does_not_count():
    items = passes()
    items[2] = review(body=f"VERDICT: PASS @ {OLD}", commit_id=OLD, id=3)
    result = RC.evaluate(items, HEAD)
    assert "cursor" not in result.verdicts
    assert result.conclusion == "in_progress"


def test_newer_block_at_an_older_sha_does_not_mask_a_pass_at_head():
    items = passes()
    items.append(
        review(
            body=f"VERDICT: BLOCK @ {OLD}",
            commit_id=OLD,
            id=50,
            submitted_at="2026-12-09T00:00:00Z",
        )
    )
    assert RC.evaluate(items, HEAD).conclusion == "success"


def test_off_head_owner_lines_are_ignored():
    older = comment(
        f"REPLIT: BLOCK @ {OLD}",
        id=50,
        created_at="2026-11-01T00:00:00Z",
    )
    skipped = RC.evaluate([older], HEAD, head_committed_at=HEAD_AT)
    assert "replit" not in skipped.verdicts
    chatter = comment(
        "notes from the owner, no role on line 1",
        id=51,
        created_at="2026-11-01T00:00:00Z",
    )
    result = RC.evaluate(passes() + [chatter], HEAD, head_committed_at=HEAD_AT)
    assert result.conclusion == "success"
    assert result.unparseable == ()


def test_head_offset_is_compared_as_an_instant():
    early = comment(
        "REPLIT: CHANGES REQUESTED",
        created_at="2026-12-09T03:00:00Z",
        updated_at="2026-12-09T03:00:00Z",
    )
    missed = RC.evaluate([early], HEAD, head_committed_at="2026-12-08T19:30:00-08:00")
    assert "replit" not in missed.verdicts
    assert missed.conclusion != "failure"
    late = comment(
        f"REPLIT: PASS @ {HEAD}",
        created_at="2026-12-09T04:00:00Z",
    )
    counted = RC.evaluate([late], HEAD, head_committed_at="2026-12-08T19:30:00-08:00")
    assert counted.verdicts["replit"] == "PASS"


def test_owner_pull_request_review_is_not_a_verdict():
    owner_review = review(
        login="cryptoreporthub",
        body=f"REPLIT: BLOCK @ {HEAD}",
        commit_id=OLD,
        state="COMMENTED",
        id=77,
    )
    assert "commit_id" in owner_review
    result = RC.evaluate(passes() + [owner_review], HEAD)
    assert result.conclusion == "success"
    assert result.verdicts["replit"] == "PASS"


def test_quoted_owner_block_and_cursor_replit_line_are_ignored():
    quoted = comment(f"summary\n\n> REPLIT: BLOCK @ {HEAD}\n")
    alone = RC.evaluate([quoted], HEAD, head_committed_at=HEAD_AT)
    assert "replit" not in alone.verdicts
    hidden = review(body=f"REPLIT: PASS @ {HEAD}\n")
    result = RC.evaluate([hidden], HEAD)
    assert "replit" not in result.verdicts
    assert "cursor" not in result.verdicts


def test_html_comment_hides_a_pass():
    cursor = RC.evaluate(
        [review(body=f"<!--\nVERDICT: PASS @ {HEAD}\n-->\n")],
        HEAD,
    )
    assert cursor.verdicts.get("cursor") != "PASS"
    owner = RC.evaluate(
        [comment(f"<!--\nREPLIT: PASS @ {HEAD}\n-->\n")],
        HEAD,
        head_committed_at=HEAD_AT,
    )
    assert owner.verdicts.get("replit") != "PASS"


def test_cursor_header_pass_survives_prose_and_html_below_it():
    body = (
        f"VERDICT: PASS @ {HEAD}\n"
        "<details>\n<summary>evidence</summary>\n</details>\n"
        "<sub>sent by automation</sub>\n<br/>\n"
        "No BLOCK findings.\n"
    )
    result = RC.evaluate([review(body=body)], HEAD)
    assert result.verdicts["cursor"] == "PASS"
    assert result.shadow["cursor"]["fallback_pass"] is False
    headed = "<!-- CURSOR_AUTOMATION_ID: abc -->\n\n" + body
    again = RC.evaluate([review(body=headed)], HEAD)
    assert again.verdicts["cursor"] == "PASS"


def test_cursor_fallback_pass_is_reported_separately():
    body = "Prose summary of the diff.\n\n<br/>\n\n" f"`VERDICT: PASS @ {HEAD}`\n"
    result = RC.evaluate([review(body=body)], HEAD)
    assert result.verdicts.get("cursor") != "PASS"
    assert result.shadow["cursor"]["fallback_pass"] is True
    assert _reason(result, "cursor") == "no_strict_line"


def test_cursor_bypass_shapes_do_not_pass():
    bodies = [
        "VERDICT: PASS (BLOCK)",
        f"VERDICT: PASS (P1 open) @ {HEAD}",
        f"**VERDICT:** PASS @ {HEAD}",
        f"`VERDICT: PASS @ {HEAD}",
        f"<details>\n\n`VERDICT: PASS @ {HEAD}`\n\n</details>",
        f"<div hidden>\nVERDICT: PASS @ {HEAD}\n</div>",
        f"VERDICT: PASS @ {HEAD[:7]}",
        "Verdict: PASS. looks good",
        f"<details/>\n\nVERDICT: PASS @ {HEAD}\n\n</details>",
        '<details title="a/>b">\n\n' f"VERDICT: PASS @ {HEAD}\n</details>",
        f"<!-- x -->\nVERDICT: PASS @ {HEAD}",
        f"  VERDICT: PASS @ {HEAD}",
        f"summary\n\nVERDICT: PASS @ {HEAD}",
        f"<!--\nVERDICT: PASS @ {HEAD}\n-->",
        "verdict: pass",
        "V\u0415RDICT: PASS @ " + HEAD,
        "VER" + "\u200b" + "DICT: PASS @ " + HEAD,
    ]
    for body in bodies:
        result = RC.evaluate([review(body=body)], HEAD)
        assert result.verdicts.get("cursor") != "PASS", body
        assert result.conclusion != "success"


def test_changes_requested_state_blocks_even_with_a_pass_line():
    state = review(state="CHANGES_REQUESTED", body=f"VERDICT: PASS @ {HEAD}")
    assert RC.evaluate([state], HEAD).verdicts["cursor"] == "BLOCK"


def test_ditto_marker_rules():
    approve = review(
        login="ditto-code[bot]",
        state="APPROVED",
        body=f"summary\n\n<!-- ditto-review-verdict:v1:APPROVE:{HEAD} -->\n",
    )
    assert RC.evaluate([approve], HEAD).verdicts["ditto"] == "PASS"
    short = review(
        login="ditto-code[bot]",
        body=f"<!-- ditto-review-verdict:v1:APPROVE:{HEAD[:7]} -->\n",
    )
    assert "ditto" not in RC.evaluate([short], HEAD).verdicts
    both = review(
        login="ditto-code[bot]",
        body=(
            f"<!-- ditto-review-verdict:v1:APPROVE:{HEAD} -->\n"
            f"<!-- ditto-review-verdict:v1:REQUEST_CHANGES:{HEAD} -->\n"
        ),
    )
    assert RC.evaluate([both], HEAD).verdicts["ditto"] == "BLOCK"
    comment_action = review(
        login="ditto-code[bot]",
        body=f"<!-- ditto-review-verdict:v1:COMMENT:{HEAD} -->\n",
    )
    assert RC.evaluate([comment_action], HEAD).verdicts["ditto"] == "BLOCK"
    fenced = review(
        login="ditto-code[bot]",
        body=f"```\n<!-- ditto-review-verdict:v1:APPROVE:{HEAD} -->\n```\n",
    )
    assert "ditto" not in RC.evaluate([fenced], HEAD).verdicts
    progress = review(
        login="ditto-code[bot]",
        body="<!-- ditto-review-progress:v1:running -->\n",
    )
    assert "ditto" not in RC.evaluate([progress], HEAD).verdicts
    state = review(
        login="ditto-code[bot]",
        state="CHANGES_REQUESTED",
        body=f"<!-- ditto-review-verdict:v1:APPROVE:{HEAD} -->\n",
    )
    assert RC.evaluate([state], HEAD).verdicts["ditto"] == "BLOCK"
    prefix = review(
        login="ditto-code[bot]",
        body=f"<!-- ditto-review-verdict:v1:REQUEST_CHANGES:{HEAD[:7]} -->\n",
    )
    assert RC.evaluate([prefix], HEAD).verdicts["ditto"] == "BLOCK"


def test_newer_ditto_review_without_a_marker_keeps_block():
    blocked = review(
        login="ditto-code[bot]",
        state="CHANGES_REQUESTED",
        body=f"<!-- ditto-review-verdict:v1:REQUEST_CHANGES:{HEAD} -->\n",
        id=1,
        submitted_at="2026-12-02T00:00:00Z",
    )
    chatter = review(
        login="ditto-code[bot]",
        state="COMMENTED",
        body="No marker on this follow-up.",
        id=2,
        submitted_at="2026-12-03T00:00:00Z",
    )
    result = RC.evaluate([blocked, chatter], HEAD)
    assert result.verdicts["ditto"] == "BLOCK"


def test_closed_fence_hides_a_pass_and_unclosed_fence_hides_it_too():
    closed = f"```\nREPLIT: PASS @ {HEAD}\n```\n"
    assert "replit" not in RC.evaluate([comment(closed)], HEAD).verdicts
    tilde = f"~~~\nVERDICT: PASS @ {HEAD}\n~~~\n"
    assert "cursor" not in RC.evaluate([review(body=tilde)], HEAD).verdicts
    unclosed = f"```\nREPLIT: PASS @ {HEAD}\n"
    hidden = RC.evaluate([comment(unclosed)], HEAD, head_committed_at=HEAD_AT)
    assert hidden.verdicts.get("replit") != "PASS"


def test_dismissed_stale_and_empty_reviews_drop_out():
    dismissed = review(state="DISMISSED", body=f"VERDICT: PASS @ {HEAD}")
    assert "cursor" not in RC.evaluate([dismissed], HEAD).verdicts
    stale = FIXTURES["reviews"]["6185498747"]
    assert stale["body"].startswith("<details>\n<summary>Stale comment</summary>")
    assert "cursor" not in RC.evaluate([stale], stale["commit_id"]).verdicts
    empty = FIXTURES["reviews"]["6164225367"]
    assert empty["body"] == ""
    assert "cursor" not in RC.evaluate([empty], empty["commit_id"]).verdicts


def test_real_ditto_payloads_and_backticked_owner_line():
    approve = FIXTURES["reviews"]["6218284072"]
    assert RC.evaluate([approve], approve["commit_id"]).verdicts["ditto"] == "PASS"
    changes = FIXTURES["reviews"]["5661535212"]
    assert RC.evaluate([changes], changes["commit_id"]).verdicts["ditto"] == "BLOCK"
    recorded = FIXTURES["comments"]["7513836132"]
    sha = "e813e7f6c7547d647c46972f9de8e9270645d410"
    assert f"`{sha}`" in recorded["body"].splitlines()[0]
    at_sha = RC.evaluate([recorded], sha, head_committed_at="2026-12-01T00:00:00Z")
    assert at_sha.verdicts.get("replit") != "PASS"
    assert at_sha.conclusion != "failure"
    later = RC.evaluate(
        [recorded],
        FIXTURES["heads"]["1605"],
        head_committed_at="2026-12-01T00:00:00Z",
    )
    assert "replit" not in later.verdicts or later.verdicts.get("replit") != "BLOCK"


def test_claude_app_owner_comment_does_not_count():
    recorded = FIXTURES["comments"]["7516774860"]
    assert recorded["performed_via_github_app"]["slug"] == "claude"
    items = passes()
    items[1] = comment(
        f"GEMINI: PASS @ {HEAD}",
        id=2,
        app={"slug": "claude"},
    )
    result = RC.evaluate(items, HEAD)
    assert "gemini" not in result.verdicts
    allowed = passes()
    allowed[1] = comment(
        f"GEMINI: PASS @ {HEAD}",
        id=2,
        app={"slug": "antigravity-for-github"},
    )
    assert RC.evaluate(allowed, HEAD).conclusion == "success"


def test_login_match_is_case_insensitive_and_words_are_exact():
    items = passes()
    items[0] = comment("REPLIT: PASS @ " + HEAD, login="CryptoReportHub", id=1)
    items[2] = review(login="CURSOR[bot]", body="VERDICT: PASS @ " + HEAD, id=3)
    assert RC.evaluate(items, HEAD).conclusion == "success"
    lower = passes()
    lower[0] = comment("replit: pass @ " + HEAD, id=1)
    lower[2] = review(body="verdict: PASS @ " + HEAD, id=3)
    missed = RC.evaluate(lower, HEAD)
    assert missed.verdicts.get("replit") != "PASS"
    assert missed.verdicts.get("cursor") != "PASS"


def test_other_login_does_not_count():
    human = comment(f"VERDICT: PASS @ {HEAD}", login="someone")
    assert RC.evaluate(passes()[:2] + [human], HEAD).verdicts.get("cursor") != "PASS"


def test_changes_requested_without_a_marker_blocks():
    cursor = review(state="CHANGES_REQUESTED", body="Please fix the race.")
    assert RC.evaluate([cursor], HEAD).verdicts["cursor"] == "BLOCK"
    ditto = review(
        login="ditto-code[bot]",
        state="CHANGES_REQUESTED",
        body="Blocking findings, marker missing.",
    )
    assert RC.evaluate([ditto], HEAD).verdicts["ditto"] == "BLOCK"


def test_live_cursor_backtick_with_prose_after_it_is_pending():
    live = FIXTURES["reviews"]["6164935956"]
    assert live["body"].splitlines()[0].startswith("<!-- CURSOR_AUTOMATION_ID:")
    result = RC.evaluate([live], live["commit_id"])
    assert result.verdicts.get("cursor") != "PASS"
    assert result.shadow["cursor"]["fallback_pass"] is True


def test_verdict_examples_match_the_parser():
    text = (REPO / "docs" / "ci-gates.md").read_text(encoding="utf-8")
    block = text.split("```verdict-examples\n", 1)[1].split("\n```", 1)[0]
    seen = 0
    for raw in block.splitlines():
        if "=>" not in raw:
            continue
        left, outcome = [part.strip() for part in raw.split("=>", 1)]
        body = left.replace("<head>", HEAD).replace("<prefix>", HEAD[:7])
        role, result = _one(body)
        verdict = result.verdicts.get(role)
        label = outcome.upper()
        if label == "PENDING":
            assert verdict is None, raw
        elif label == "FALLBACK":
            assert verdict is None, raw
            assert result.shadow["cursor"]["fallback_pass"] is True
        else:
            assert verdict == label, raw
        seen += 1
    assert seen >= 20


def test_ci_gates_keeps_the_removed_table():
    text = (REPO / "docs" / "ci-gates.md").read_text(encoding="utf-8")
    assert "## Removed (2026-07-24)" in text
    assert "markdown-it-py" not in text.split("### Verdict formats", 1)[1]
    assert "review.commit_id" in text
    assert "7 to 40 hex prefix" in text


def test_shadow_footer_counts_each_producer():
    prose = review(body="No structured verdict in this review.", id=3)
    items = passes()
    items[2] = prose
    row = {
        "pr": 1,
        "state": "open",
        "merged_at": "",
        "head": HEAD,
        "result": RC.evaluate(items, HEAD),
    }
    text, _count = RC.format_report([row])
    assert "# all_four_pass=0/1 (0%)" in text
    assert "# pass_with_nits=0" in text
    assert "pending_unparseable=1" in text or "pending_superseded=1" in text
    assert "fallback_pass=0" in text
    assert "role=cursor" in text
    nits = passes()
    nits[0] = comment(f"REPLIT: PASS-WITH-NITS @ {HEAD}", id=1)
    nit_row = dict(row)
    nit_row["result"] = RC.evaluate(nits, HEAD)
    nit_text, _count = RC.format_report([nit_row])
    assert "# all_four_pass=1/1 (100%)" in nit_text
    assert "# pass_with_nits=1" in nit_text
    assert "role=replit pass=0 pass_with_nits=1" in nit_text


def test_dry_run_prints_a_row_and_refuses_writes(capsys):
    def fetch(path):
        if path.endswith("/pulls/5"):
            return {
                "number": 5,
                "state": "open",
                "draft": False,
                "merged_at": None,
                "head": {"sha": HEAD},
                "base": {"ref": "main"},
            }
        if path.endswith("/comments?per_page=100"):
            return [
                comment(f"REPLIT: PASS @ {HEAD}", id=1),
                comment("GEMINI: looks good", id=2, created_at="2026-12-08T13:00:00Z"),
            ]
        if path.endswith("/reviews?per_page=100"):
            return []
        if path.endswith("/check-suites?per_page=100"):
            return {"check_suites": []}
        if "/commits/" in path:
            return {"commit": {"committer": {"date": "2026-11-01T00:00:00Z"}}}
        raise AssertionError(path)

    assert RC.main(["--dry-run", "--pr", "5"], fetch=fetch) == 0
    out = capsys.readouterr().out
    assert "\n5\t" in out
    assert "in_progress" in out
    assert "waiting on: gemini" in out
    assert "gate unparseable-owner=1" in out
    assert "# role=replit " in out
    assert RC.main(["--pr", "5"], fetch=fetch) == 2
    assert RC.main(["--dry-run", "--pr", "5", "--all-open"], fetch=fetch) == 2


def test_dry_run_all_open_skips_drafts_and_non_main(capsys):
    def fetch(path):
        if "pulls?state=open" in path:
            return [
                {
                    "number": 1,
                    "draft": True,
                    "base": {"ref": "main"},
                    "head": {"sha": HEAD},
                    "state": "open",
                    "merged_at": None,
                },
                {
                    "number": 2,
                    "draft": False,
                    "base": {"ref": "feature"},
                    "head": {"sha": HEAD},
                    "state": "open",
                    "merged_at": None,
                },
                {
                    "number": 3,
                    "draft": False,
                    "base": {"ref": "main"},
                    "head": {"sha": HEAD},
                    "state": "open",
                    "merged_at": None,
                },
            ]
        if path.endswith("/pulls/3"):
            return {
                "number": 3,
                "draft": False,
                "base": {"ref": "main"},
                "head": {"sha": HEAD},
                "state": "open",
                "merged_at": None,
            }
        if path.endswith("/comments?per_page=100") or path.endswith(
            "/reviews?per_page=100"
        ):
            return []
        if path.endswith("/check-suites?per_page=100"):
            return {"check_suites": []}
        if "/commits/" in path:
            return {"commit": {"committer": {"date": "2026-11-01T00:00:00Z"}}}
        raise AssertionError(path)

    assert RC.main(["--dry-run", "--all-open"], fetch=fetch) == 0
    out = capsys.readouterr().out
    assert "\n3\t" in out
    assert "\n1\t" not in out
    assert "\n2\t" not in out


def test_merged_since_must_be_a_day():
    try:
        RC._merged_numbers("o/r", "yesterday", lambda path: [])
    except RuntimeError as exc:
        assert "YYYY-MM-DD" in str(exc)
    else:
        raise AssertionError("expected RuntimeError")


def test_fetch_flattens_pages_and_rejects_a_truncated_search(monkeypatch):
    class Proc:
        def __init__(self, stdout):
            self.returncode = 0
            self.stdout = stdout
            self.stderr = ""

    payloads = iter(
        [
            json.dumps([[{"id": 1}], [{"id": 2}]]),
            json.dumps(
                [
                    {
                        "total_count": 1500,
                        "incomplete_results": True,
                        "items": [{"number": 42}],
                    }
                ]
            ),
            json.dumps(
                [
                    {
                        "total_count": 1001,
                        "incomplete_results": False,
                        "items": [{"number": 7}],
                    }
                ]
            ),
            json.dumps(
                [
                    {
                        "total_count": 1,
                        "incomplete_results": False,
                        "items": [{"number": 9}],
                    }
                ]
            ),
        ]
    )

    def run(*_args, **_kwargs):
        return Proc(next(payloads))

    monkeypatch.setattr(RC.subprocess, "run", run)
    assert RC.github_fetch("repos/o/r/issues/1/comments?per_page=100") == [
        {"id": 1},
        {"id": 2},
    ]
    try:
        RC.github_fetch("search/issues?q=x")
        raise AssertionError("incomplete_results must raise")
    except RuntimeError as exc:
        assert "incomplete" in str(exc)
    try:
        RC.github_fetch("search/issues?q=x")
        raise AssertionError("total_count must raise")
    except RuntimeError as exc:
        assert "1000" in str(exc)
    assert RC.github_fetch("search/issues?q=x") == [{"number": 9}]


def test_github_fetch_timeout_and_bad_json_are_runtime_errors(monkeypatch):
    def explode(*_args, **_kwargs):
        raise subprocess_timeout()

    class Bad:
        returncode = 0
        stdout = "not-json"
        stderr = ""

    monkeypatch.setattr(RC.subprocess, "run", explode)
    try:
        RC.github_fetch("repos/o/r/pulls/1")
        raise AssertionError("timeout must raise")
    except RuntimeError as exc:
        assert "timed out" in str(exc)
    monkeypatch.setattr(RC.subprocess, "run", lambda *_a, **_k: Bad())
    try:
        RC.github_fetch("repos/o/r/pulls/1")
        raise AssertionError("bad json must raise")
    except RuntimeError as exc:
        assert "invalid JSON" in str(exc)


def subprocess_timeout():
    raise RC.subprocess.TimeoutExpired(cmd="gh", timeout=60)


def test_blocking_gemini_is_not_counted_as_waiting():
    row = {
        "pr": 1,
        "state": "open",
        "merged_at": "",
        "head": HEAD,
        "result": RC.evaluate(
            [comment(f"GEMINI: BLOCK @ {HEAD}")], HEAD, head_committed_at=HEAD_AT
        ),
    }
    text, _unparseable = RC.format_report([row])
    assert row["result"].title == "blocking: gemini"
    assert "waiting_on_gemini_in_title=0" in text
    assert "role=gemini" in text
    assert "block=1" in text


def test_leading_automation_headers_any_count():
    body = (
        "<!-- CURSOR_AUTOMATION_ID: one -->\n"
        "\n"
        "<!-- CURSOR_AUTOMATION_ID: two -->\n"
        f"VERDICT: PASS @ {HEAD}\n"
    )
    result = RC.evaluate([review(body=body)], HEAD)
    assert result.verdicts["cursor"] == "PASS"
    assert result.shadow["cursor"]["fallback_pass"] is False


def test_lowercase_replit_verdict_sentence_is_pending():
    result = RC.evaluate(
        [comment("Replit: Verdict: PASS at 9a04a892")],
        HEAD,
        head_committed_at=HEAD_AT,
    )
    assert "replit" not in result.verdicts
    assert result.conclusion != "failure"


def test_1676_approved_with_nits_at_another_sha_is_pending():
    old = "223496c854545a3aede604b6d9bf9d9965ff3938"
    head = "3faa0e115791b85ad032085558cfcd6ef82cb51f"
    line = (
        f"REPLIT: APPROVED WITH NITS @ {old} "
        "(pinned review; newer head not reviewed)"
    )
    result = RC.evaluate(
        [comment(line, created_at="2026-12-03T12:00:00Z")],
        head,
        head_committed_at="2026-12-03T21:00:00Z",
    )
    assert "replit" not in result.verdicts


def test_off_head_slot_is_ignored_even_after_the_head():
    later = "2026-12-08T18:00:00Z"
    skipped = RC.evaluate(
        [comment(f"REPLIT: BLOCK @ {OLD}", created_at=later, updated_at=later)],
        HEAD,
        head_committed_at=HEAD_AT,
    )
    assert "replit" not in skipped.verdicts


def test_prior_round_off_head_block_does_not_beat_a_pass():
    cursor = f"VERDICT: PASS @ {HEAD}\n\nPrior round:\nVERDICT: BLOCK @ {OLD}\n"
    assert RC.evaluate([review(body=cursor)], HEAD).verdicts["cursor"] == "PASS"
    owner = f"REPLIT: PASS @ {HEAD}\n\nSupersedes:\nREPLIT: BLOCK @ {OLD}\n"
    result = RC.evaluate([comment(owner)], HEAD, head_committed_at=HEAD_AT)
    assert result.verdicts["replit"] == "PASS"


def test_off_head_pass_with_nits_prose_before_head_is_ignored():
    result = RC.evaluate(
        [
            comment(
                f"REPLIT: PASS (non-blocking) @ {OLD}",
                created_at="2026-11-01T00:00:00Z",
            )
        ],
        HEAD,
        head_committed_at=HEAD_AT,
    )
    assert "replit" not in result.verdicts


def test_head_time_is_the_earlier_of_committer_and_check_suite():
    def fetch(path):
        if path.endswith("/check-suites?per_page=100"):
            return {"check_suites": [{"created_at": "2026-12-01T00:00:00Z"}]}
        if "/commits/" in path and "/check-suites" not in path:
            return {"commit": {"committer": {"date": "2026-12-09T00:00:00Z"}}}
        raise AssertionError(path)

    assert RC._head_time("cryptoreporthub/subnet-dashboard", HEAD, fetch) == (
        "2026-12-01T00:00:00Z"
    )
    none = RC._head_time(
        "cryptoreporthub/subnet-dashboard",
        HEAD,
        lambda path: (
            {"check_suites": []}
            if path.endswith("/check-suites?per_page=100")
            else {"commit": {"committer": {"date": "2026-12-09T00:00:00Z"}}}
        ),
    )
    assert none == "2026-12-09T00:00:00Z"


def test_old_head_owner_blocks_posted_before_new_head_are_ignored():
    old_head = "29e7b34e39475ff30ba28c1d295222fc4448d99b"
    new_head = "2ec3768446604b3fd1dff9c913529666f43a9ab0"
    replit = comment(
        f"REPLIT: BLOCK @ {old_head}",
        id=7541289696,
        created_at="2026-12-09T05:21:58Z",
        updated_at="2026-12-09T05:21:58Z",
    )
    gemini = comment(
        f"GEMINI: BLOCK @ {old_head}",
        id=7541002334,
        created_at="2026-12-09T05:06:06Z",
        updated_at="2026-12-09T05:06:06Z",
    )
    result = RC.evaluate(
        [replit, gemini],
        new_head,
        head_committed_at="2026-12-09T05:36:04Z",
    )
    assert "replit" not in result.verdicts
    assert "gemini" not in result.verdicts


def test_head_bound_changes_requested_beats_stale_wrapper():
    wrapped = (
        "<details><summary>Stale comment</summary>\n"
        f"VERDICT: PASS @ {HEAD}"
    )
    for login, role in (("cursor[bot]", "cursor"), ("ditto-code[bot]", "ditto")):
        items = passes()
        idx = 2 if role == "cursor" else 3
        items[idx] = review(
            login=login,
            state="CHANGES_REQUESTED",
            body=wrapped,
            id=items[idx]["id"],
        )
        assert RC.evaluate(items, HEAD).verdicts[role] == "BLOCK"
        off = RC.evaluate(
            [
                review(
                    login=login,
                    state="CHANGES_REQUESTED",
                    body=wrapped,
                    commit_id=OLD,
                )
            ],
            HEAD,
        )
        assert role not in off.verdicts


def test_paginated_check_suites_use_the_earliest_page():
    def fetch(path):
        if path.endswith("/check-suites?per_page=100"):
            return [
                {"check_suites": [{"created_at": "2026-12-09T00:00:00Z"}]},
                {"check_suites": [{"created_at": "2026-12-01T00:00:00Z"}]},
            ]
        if "/commits/" in path:
            return {"commit": {"committer": {"date": "2026-12-09T12:00:00Z"}}}
        raise AssertionError(path)

    assert RC._earliest_check_suite(
        "cryptoreporthub/subnet-dashboard", HEAD, fetch
    ) == "2026-12-01T00:00:00Z"
    assert RC._head_time("cryptoreporthub/subnet-dashboard", HEAD, fetch) == (
        "2026-12-01T00:00:00Z"
    )


def test_strict_owner_block_every_word_full_and_prefix():
    for word in BLOCK_WORDS:
        for sha in (HEAD, HEAD[:7]):
            body = f"REPLIT: {word} @ {sha}"
            result = RC.evaluate([comment(body)], HEAD, head_committed_at=HEAD_AT)
            assert result.verdicts["replit"] == "BLOCK", body
            assert result.conclusion == "failure"


def test_strict_cursor_header_block_every_word():
    for word in BLOCK_WORDS:
        body = (
            "<!-- CURSOR_AUTOMATION_ID: abc -->\n"
            f"VERDICT: {word} @ {HEAD[:7]}\n"
        )
        result = RC.evaluate([review(body=body)], HEAD)
        assert result.verdicts["cursor"] == "BLOCK", word


def test_disguised_owner_block_is_pending_unparseable():
    bodies = [
        f"**REPLIT:** BLOCK @ {HEAD}",
        f"REPLIT: BL&#79;CK @ {HEAD}",
        "REPLIT: BL" + "\u200b" + f"OCK @ {HEAD}",
        f"Replit: block @ {HEAD}",
        f"- REPLIT: BLOCK @ {HEAD}",
    ]
    for body in bodies:
        result = RC.evaluate([comment(body)], HEAD, head_committed_at=HEAD_AT)
        assert "replit" not in result.verdicts, body
        assert result.conclusion != "failure", body
        assert _reason(result, "replit") == "unparseable", body


def test_supersede_disguised_gemini_block_after_strict_pass():
    first = comment(f"GEMINI: PASS @ {HEAD}", id=1, created_at="2026-12-02T00:00:00Z")
    later = comment(
        f"GEMINI: BL&#79;CK @ {HEAD}",
        id=2,
        created_at="2026-12-03T00:00:00Z",
    )
    result = RC.evaluate([first, later], HEAD, head_committed_at=HEAD_AT)
    assert "gemini" not in result.verdicts
    assert result.conclusion != "failure"
    assert result.conclusion != "success" or "gemini" in result.verdicts
    assert _reason(result, "gemini") == "superseded"


def test_supersede_real_shapes_after_strict_pass():
    first = comment(f"REPLIT: PASS @ {HEAD}", id=1, created_at="2026-12-02T00:00:00Z")
    shapes = [
        f"REPLIT: BLOCK \u2014 reviewed head {HEAD[:7]}...",
        f"REPLIT: BLOCK @ {HEAD} (pre-merge)",
        f"REPLIT: BLOCK at the requested head {HEAD}",
        f"### Gemini Review of PR #1604 (`{HEAD}`) \u2014 Response",
    ]
    roles = ("replit", "replit", "replit", "gemini")
    for body, role in zip(shapes, roles):
        seed = first if role == "replit" else comment(
            f"GEMINI: PASS @ {HEAD}", id=1, created_at="2026-12-02T00:00:00Z"
        )
        later = comment(body, id=2, created_at="2026-12-03T00:00:00Z")
        result = RC.evaluate([seed, later], HEAD, head_committed_at=HEAD_AT)
        assert role not in result.verdicts, body
        assert result.conclusion != "failure", body
        assert _reason(result, role) == "superseded", body


def test_supersede_by_edit_uses_created_at_not_updated_at():
    first = comment(
        f"REPLIT: PASS @ {HEAD}",
        id=1,
        created_at="2026-12-02T00:00:00Z",
        updated_at="2026-12-04T00:00:00Z",
    )
    later = comment(
        f"REPLIT: looks fine @ {HEAD}",
        id=2,
        created_at="2026-12-03T00:00:00Z",
        updated_at="2026-12-03T00:00:00Z",
    )
    result = RC.evaluate([first, later], HEAD, head_committed_at=HEAD_AT)
    assert "replit" not in result.verdicts
    assert result.verdicts.get("replit") != "PASS"
    edited = comment(
        "REPLIT: still looking",
        id=3,
        created_at="2026-12-02T00:00:00Z",
        updated_at="2026-12-09T00:00:00Z",
    )
    only = RC.evaluate([edited], HEAD, head_committed_at=HEAD_AT)
    assert "replit" not in only.verdicts
    assert _reason(only, "replit") == "unparseable"


def test_supersede_after_block_then_pass():
    blocked = comment(
        f"REPLIT: BLOCK @ {HEAD}", id=1, created_at="2026-12-02T00:00:00Z"
    )
    later = comment(
        "REPLIT: still looking", id=2, created_at="2026-12-03T00:00:00Z"
    )
    pending = RC.evaluate([blocked, later], HEAD, head_committed_at=HEAD_AT)
    assert "replit" not in pending.verdicts
    assert _reason(pending, "replit") == "superseded"
    passed = comment(
        f"REPLIT: PASS @ {HEAD}", id=3, created_at="2026-12-04T00:00:00Z"
    )
    ok = RC.evaluate([blocked, passed], HEAD, head_committed_at=HEAD_AT)
    assert ok.verdicts["replit"] == "PASS"


def test_cursor_newer_review_without_header_and_issue_comment():
    passed = review(
        body=f"VERDICT: PASS @ {HEAD}",
        id=1,
        submitted_at="2026-12-02T00:00:00Z",
    )
    chatter = review(
        body="Following up, no new header.",
        id=2,
        submitted_at="2026-12-03T00:00:00Z",
    )
    result = RC.evaluate([passed, chatter], HEAD)
    assert "cursor" not in result.verdicts
    assert _reason(result, "cursor") == "superseded"
    issue = {
        "id": 9,
        "user": {"login": "cursor[bot]"},
        "body": f"VERDICT: PASS @ {HEAD}",
        "created_at": "2026-12-04T00:00:00Z",
        "updated_at": "2026-12-04T00:00:00Z",
    }
    counted = RC.evaluate([passed, chatter, issue], HEAD, head_committed_at=HEAD_AT)
    assert counted.verdicts["cursor"] == "PASS"


def test_real_shapes_alone_are_pending_not_block():
    owner = comment(f"{HEAD} \u2014 Verdict: PASS")
    result = RC.evaluate([owner], HEAD, head_committed_at=HEAD_AT)
    assert result.verdicts.get("replit") != "BLOCK"
    assert result.conclusion != "failure"
    cursor = review(body="Verdicts on Items 1\u201313")
    cur = RC.evaluate([cursor], HEAD)
    assert cur.verdicts.get("cursor") != "BLOCK"
    assert cur.conclusion != "failure"


def test_off_head_looks_good_after_pass_leaves_pass():
    first = comment(f"REPLIT: PASS @ {HEAD}", id=1, created_at="2026-12-02T00:00:00Z")
    later = comment(
        f"REPLIT: looks good @ {OLD}",
        id=2,
        created_at="2026-12-03T00:00:00Z",
    )
    result = RC.evaluate([first, later], HEAD, head_committed_at=HEAD_AT)
    assert result.verdicts["replit"] == "PASS"


def test_comment_that_names_no_role_does_not_reset_pass():
    first = comment(f"REPLIT: PASS @ {HEAD}", id=1, created_at="2026-12-02T00:00:00Z")
    later = comment(
        "Pushed a follow-up; waiting on CI.",
        id=2,
        created_at="2026-12-03T00:00:00Z",
    )
    result = RC.evaluate([first, later], HEAD, head_committed_at=HEAD_AT)
    assert result.verdicts["replit"] == "PASS"


def test_changes_requested_at_head_blocks_after_later_cursor_pass():
    wrapped = (
        "<details><summary>Stale comment</summary>\n"
        f"VERDICT: PASS @ {HEAD}"
    )
    cr = review(
        state="CHANGES_REQUESTED",
        body=wrapped,
        id=1,
        submitted_at="2026-12-02T00:00:00Z",
    )
    later = review(
        body=f"VERDICT: PASS @ {HEAD}",
        id=2,
        submitted_at="2026-12-03T00:00:00Z",
    )
    result = RC.evaluate([cr, later], HEAD)
    assert result.verdicts["cursor"] == "BLOCK"


def test_owner_changes_requested_review_blocks_owner_bucket():
    cr = review(
        login="cryptoreporthub",
        state="CHANGES_REQUESTED",
        body="Please fix.",
        commit_id=HEAD,
        id=77,
        submitted_at="2026-12-08T13:00:00Z",
    )
    result = RC.evaluate(passes() + [cr], HEAD, head_committed_at=HEAD_AT)
    assert result.verdicts["replit"] == "BLOCK"
    assert result.verdicts["gemini"] == "BLOCK"
    assert result.conclusion == "failure"


def test_cursor_review_6255367947_shape_is_pass_with_nits():
    body = (
        f"VERDICT: PASS-WITH-NITS @ {HEAD}\n"
        "\n"
        "## Phase 0 \u2014 Premise audit\n"
        "\n"
        "## 1. Verdict & Summary\n"
        "\n"
        "**In your own words:** this push tightens parsing \u2014 verdict lines stay exact.\n"
    )
    result = RC.evaluate([review(body=body)], HEAD)
    assert result.verdicts["cursor"] == "PASS-WITH-NITS"


def test_pending_reason_values_and_compliance_ratio():
    empty = RC.evaluate([], HEAD, head_committed_at=HEAD_AT)
    assert _reason(empty, "replit") == "no_review"
    prose = RC.evaluate(
        [review(body="No structured header.", id=3)],
        HEAD,
    )
    assert _reason(prose, "cursor") == "no_strict_line"
    disguised = RC.evaluate(
        [comment(f"**REPLIT:** BLOCK @ {HEAD}")],
        HEAD,
        head_committed_at=HEAD_AT,
    )
    assert _reason(disguised, "replit") == "unparseable"
    first = comment(f"REPLIT: PASS @ {HEAD}", id=1, created_at="2026-12-02T00:00:00Z")
    later = comment(
        f"**REPLIT:** BLOCK @ {HEAD}", id=2, created_at="2026-12-03T00:00:00Z"
    )
    superseded = RC.evaluate([first, later], HEAD, head_committed_at=HEAD_AT)
    assert _reason(superseded, "replit") == "superseded"
    mixed = RC.evaluate(
        [
            comment(f"REPLIT: PASS @ {HEAD}", id=1),
            comment(f"REPLIT: APPROVED @ {HEAD}", id=2, created_at="2026-12-08T13:00:00Z"),
        ],
        HEAD,
        head_committed_at=HEAD_AT,
    )
    stats = mixed.compliance["replit"]
    assert stats["named"] == 2
    assert stats["strict"] == 1
    row = {
        "pr": 1,
        "state": "open",
        "merged_at": "",
        "head": HEAD,
        "result": mixed,
    }
    text, _count = RC.format_report([row])
    assert "compliance=replit" in text
    assert "ratio=1/2" in text


def test_unparseable_no_longer_fails_the_conclusion():
    result = RC.evaluate(
        [comment("REPLIT: APPROVED")],
        HEAD,
        head_committed_at=HEAD_AT,
    )
    assert result.conclusion == "in_progress"
    assert result.unparseable == ()


def test_html_comment_then_named_line_resets_pass():
    first = comment(f"REPLIT: PASS @ {HEAD}", id=1, created_at="2026-12-02T00:00:00Z")
    later = comment(
        "<!-- x -->\nReplit: BLOCK on the follow-up",
        id=2,
        created_at="2026-12-03T00:00:00Z",
    )
    result = RC.evaluate([first, later], HEAD, head_committed_at=HEAD_AT)
    assert "replit" not in result.verdicts
    assert _reason(result, "replit") == "superseded"


def test_pass_intent_lines_are_pending_never_block():
    named_reset = [
        f"REPLIT: APPROVED @ {HEAD}",
        "REPLIT: PASS",
        "REPLIT: PASS" + "\u2014" + f" reviewed head {HEAD[:7]}...",
        "**Gemini Review" + "\u2014" + " Verdict: PASS WITH NITS**",
    ]
    unnamed = [
        f"PASS at {HEAD}",
        f"PASS WITH NITS @ {HEAD}",
    ]
    for body in named_reset + unnamed:
        alone = RC.evaluate([comment(body)], HEAD, head_committed_at=HEAD_AT)
        assert alone.verdicts.get("replit") != "BLOCK", body
        assert alone.verdicts.get("gemini") != "BLOCK", body
        assert alone.conclusion != "failure", body
        assert alone.conclusion != "success", body
    for body in named_reset:
        seed_role = "gemini" if "emini" in body else "replit"
        seed = comment(
            f"{'GEMINI' if seed_role == 'gemini' else 'REPLIT'}: PASS @ {HEAD}",
            id=1,
            created_at="2026-12-02T00:00:00Z",
        )
        later = comment(body, id=2, created_at="2026-12-03T00:00:00Z")
        after = RC.evaluate([seed, later], HEAD, head_committed_at=HEAD_AT)
        assert seed_role not in after.verdicts, body
        assert after.conclusion != "failure", body
        assert after.conclusion != "success", body
    for body in unnamed:
        seed = comment(
            f"REPLIT: PASS @ {HEAD}",
            id=1,
            created_at="2026-12-02T00:00:00Z",
        )
        later = comment(body, id=2, created_at="2026-12-03T00:00:00Z")
        after = RC.evaluate([seed, later], HEAD, head_committed_at=HEAD_AT)
        assert after.verdicts["replit"] == "PASS", body


def test_whole_word_role_match_does_not_reset_on_lookalikes():
    cases = [
        ("I replied to it", "REPLIT", "replit"),
        ("replica set", "REPLIT", "replit"),
        ("the mini model", "GEMINI", "gemini"),
    ]
    for body, prefix, role in cases:
        first = comment(
            f"{prefix}: PASS @ {HEAD}", id=1, created_at="2026-12-02T00:00:00Z"
        )
        later = comment(body, id=2, created_at="2026-12-03T00:00:00Z")
        result = RC.evaluate([first, later], HEAD, head_committed_at=HEAD_AT)
        assert result.verdicts[role] == "PASS", body


def test_edited_strict_pass_reads_pending():
    edited = comment(
        f"REPLIT: PASS @ {HEAD}",
        created_at="2026-12-08T12:00:00Z",
        updated_at="2026-12-08T13:00:00Z",
    )
    result = RC.evaluate([edited], HEAD, head_committed_at=HEAD_AT)
    assert "replit" not in result.verdicts
    assert result.verdicts.get("replit") != "PASS"
    assert result.conclusion != "failure"


def test_edited_two_role_pass_pends_both_roles():
    older = comment(
        f"GEMINI: BLOCK @ {HEAD}",
        id=1,
        created_at="2026-12-02T00:00:00Z",
    )
    edited = comment(
        f"REPLIT: PASS @ {HEAD}\nGEMINI: PASS @ {HEAD}",
        id=2,
        created_at="2026-12-08T12:00:00Z",
        updated_at="2026-12-08T13:00:00Z",
    )
    result = RC.evaluate([older, edited], HEAD, head_committed_at=HEAD_AT)
    assert "gemini" not in result.verdicts
    assert "replit" not in result.verdicts
    assert result.verdicts.get("gemini") != "BLOCK"
    assert result.conclusion != "failure"


def test_edited_strict_pass_before_head_time_reads_pending():
    older = comment(
        f"REPLIT: PASS @ {HEAD}",
        id=1,
        created_at="2026-11-01T00:00:00Z",
        updated_at="2026-11-01T00:00:00Z",
    )
    edited = comment(
        f"REPLIT: PASS @ {HEAD}",
        id=2,
        created_at="2026-11-02T00:00:00Z",
        updated_at="2026-11-02T01:00:00Z",
    )
    result = RC.evaluate([older, edited], HEAD, head_committed_at=HEAD_AT)
    assert "replit" not in result.verdicts
    assert result.verdicts.get("replit") != "PASS"


def test_unmarked_ditto_after_commented_block_keeps_block():
    blocked = review(
        login="ditto-code[bot]",
        state="COMMENTED",
        body=f"<!-- ditto-review-verdict:v1:REQUEST_CHANGES:{HEAD} -->\n",
        id=1,
        submitted_at="2026-12-02T00:00:00Z",
    )
    chatter = review(
        login="ditto-code[bot]",
        state="COMMENTED",
        body="No marker on this follow-up.",
        id=2,
        submitted_at="2026-12-03T00:00:00Z",
    )
    result = RC.evaluate([blocked, chatter], HEAD)
    assert result.verdicts["ditto"] == "BLOCK"


def test_cursor_issue_fallback_does_not_supersede_header_pass():
    passed = review(
        body=f"VERDICT: PASS @ {HEAD}",
        id=1,
        submitted_at="2026-12-02T00:00:00Z",
    )
    note = comment(
        f"notes\n\n`VERDICT: PASS @ {HEAD}`\n",
        login="cursor[bot]",
        id=2,
        created_at="2026-12-03T00:00:00Z",
    )
    result = RC.evaluate([passed, note], HEAD, head_committed_at=HEAD_AT)
    assert result.verdicts["cursor"] == "PASS"
    assert result.shadow["cursor"]["fallback_pass"] is True


def test_unedited_strict_pass_is_not_gated_on_head_time():
    early = comment(
        f"REPLIT: PASS @ {HEAD}",
        created_at="2026-11-01T00:00:00Z",
        updated_at="2026-11-01T00:00:00Z",
    )
    result = RC.evaluate([early], HEAD, head_committed_at=HEAD_AT)
    assert result.verdicts["replit"] == "PASS"
