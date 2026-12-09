"""Attack tests for the review-complete evaluator. No network."""

from __future__ import annotations

import importlib.util
import json
import re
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


def _load():
    spec = importlib.util.spec_from_file_location("review_complete", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules["review_complete"] = module
    spec.loader.exec_module(module)
    return module


RC = _load()


def comment(body, **kwargs):
    app = kwargs.get("app", None)
    return {
        "id": kwargs.get("id", 1),
        "user": {"login": kwargs.get("login", "cryptoreporthub")},
        "body": body,
        "created_at": kwargs.get("created_at", "2026-12-01T00:00:00Z"),
        "updated_at": kwargs.get("updated_at", "2026-12-01T00:00:00Z"),
        "performed_via_github_app": app,
    }


def review(**kwargs):
    return {
        "id": kwargs.get("id", 10),
        "user": {"login": kwargs.get("login", "cursor[bot]")},
        "body": kwargs.get("body", ""),
        "state": kwargs.get("state", "COMMENTED"),
        "commit_id": kwargs.get("commit_id", HEAD),
        "submitted_at": kwargs.get("submitted_at", "2026-12-01T00:00:00Z"),
    }


def passes(head=HEAD):
    return [
        comment(f"REPLIT: PASS @ {head}", id=1),
        comment(f"GEMINI: PASS @ {head}", id=2, created_at="2026-12-01T00:00:01Z"),
        review(
            body=f"VERDICT: PASS @ {head}", id=3, submitted_at="2026-12-01T00:00:02Z"
        ),
        review(
            login="ditto-code[bot]",
            state="APPROVED",
            body=f"Ditto: approved\n\n<!-- ditto-review-verdict:v1:APPROVE:{head} -->",
            id=4,
            submitted_at="2026-12-01T00:00:03Z",
        ),
    ]


def test_all_four_passes_succeed():
    result = RC.evaluate(passes(), HEAD)
    assert result.conclusion == "success"
    assert result.title == "review-complete"
    assert result.verdicts == {
        "replit": "PASS",
        "gemini": "PASS",
        "cursor": "PASS",
        "ditto": "PASS",
    }
    assert f"head={HEAD}" in result.summary


def test_pass_with_nits_is_a_pass_and_named_in_the_summary():
    items = passes()
    items[0] = comment(f"REPLIT: PASS-WITH-NITS @ {HEAD}", id=1)
    result = RC.evaluate(items, HEAD)
    assert result.conclusion == "success"
    assert result.verdicts["replit"] == "PASS-WITH-NITS"
    assert "nits: replit" in result.summary


def test_pass_at_older_sha_does_not_count_after_a_push():
    result = RC.evaluate([comment(f"REPLIT: PASS @ {OLD}")], HEAD)
    assert result.conclusion == "in_progress"
    assert "replit" not in result.verdicts
    assert result.conclusion != "success"


def test_newer_block_at_an_older_sha_does_not_mask_a_pass_at_head():
    items = [
        comment(f"REPLIT: PASS @ {HEAD}", id=1, created_at="2026-12-01T00:00:00Z"),
        comment(f"REPLIT: BLOCK @ {OLD}", id=2, created_at="2026-12-03T00:00:00Z"),
    ]
    result = RC.evaluate(items, HEAD)
    assert result.verdicts["replit"] == "PASS"
    assert "blocking" not in result.title


def test_short_or_nonhex_sha_does_not_bind_and_is_not_a_pass():
    older = comment(f"REPLIT: PASS @ {HEAD}", id=1, created_at="2026-12-01T00:00:00Z")
    for broken in (f"REPLIT: PASS @ {'a' * 4}", "REPLIT: PASS @ zzzzzzz"):
        result = RC.evaluate(
            [older, comment(broken, id=2, created_at="2026-12-02T00:00:00Z")],
            HEAD,
            head_committed_at="2026-12-01T12:00:00Z",
        )
        assert result.verdicts.get("replit") == "PASS"
        assert "unparseable" not in result.title
        assert result.conclusion != "failure"


def test_quoted_verdict_does_not_count():
    result = RC.evaluate([comment(f"> REPLIT: PASS @ {HEAD}")], HEAD)
    assert "replit" not in result.verdicts
    assert result.conclusion == "in_progress"


def test_verdict_inside_a_code_fence_does_not_count():
    body = f"```\nREPLIT: PASS @ {HEAD}\n```\n"
    result = RC.evaluate([comment(body)], HEAD)
    assert "replit" not in result.verdicts
    assert result.conclusion != "failure"


def test_tilde_fence_hides_a_verdict_the_same_way_as_a_backtick_fence():
    body = f"~~~\nREPLIT: PASS @ {HEAD}\n~~~\n"
    result = RC.evaluate([comment(body)], HEAD)
    assert "replit" not in result.verdicts
    assert result.conclusion != "failure"


def test_other_login_does_not_count():
    result = RC.evaluate(
        [comment(f"REPLIT: PASS @ {HEAD}", login="someone-else")],
        HEAD,
    )
    assert "replit" not in result.verdicts


def test_newer_block_after_a_pass_fails():
    items = [
        comment(f"REPLIT: PASS @ {HEAD}", id=1, created_at="2026-12-01T00:00:00Z"),
        comment(f"REPLIT: BLOCK @ {HEAD}", id=2, created_at="2026-12-02T00:00:00Z"),
    ]
    result = RC.evaluate(items, HEAD)
    assert result.conclusion == "failure"
    assert result.verdicts["replit"] == "BLOCK"
    assert "blocking: replit" in result.title


def test_edited_body_is_what_counts():
    """The API returns the edited body. A PASS that now reads BLOCK fails."""
    result = RC.evaluate([comment(f"REPLIT: BLOCK @ {HEAD}")], HEAD)
    assert result.verdicts["replit"] == "BLOCK"
    assert result.conclusion == "failure"


def test_updated_at_does_not_let_an_older_pass_override_a_newer_block():
    items = [
        comment(
            f"REPLIT: PASS @ {HEAD}",
            id=1,
            created_at="2026-12-01T00:00:00Z",
            updated_at="2026-12-09T00:00:00Z",
        ),
        comment(
            f"REPLIT: BLOCK @ {HEAD}",
            id=2,
            created_at="2026-12-03T00:00:00Z",
            updated_at="2026-12-03T00:00:01Z",
        ),
    ]
    result = RC.evaluate(items, HEAD)
    assert result.verdicts["replit"] == "BLOCK"


def test_same_timestamp_higher_id_wins():
    items = [
        comment(f"REPLIT: PASS @ {HEAD}", id=1, created_at="2026-12-01T00:00:00Z"),
        comment(f"REPLIT: BLOCK @ {HEAD}", id=2, created_at="2026-12-01T00:00:00Z"),
    ]
    assert RC.evaluate(items, HEAD).verdicts["replit"] == "BLOCK"


def test_dismissed_review_and_absent_comment_drop_out():
    items = [
        review(
            state="DISMISSED",
            body=f"VERDICT: CHANGES REQUESTED @ {HEAD}",
            id=9,
        )
    ]
    result = RC.evaluate(items, HEAD)
    assert "cursor" not in result.verdicts
    assert "blocking" not in result.title


def test_missing_gemini_is_in_progress_and_names_gemini():
    items = [item for item in passes() if "GEMINI:" not in item["body"]]
    result = RC.evaluate(items, HEAD)
    assert result.conclusion == "in_progress"
    assert result.title == "waiting on: gemini"


def test_unknown_ditto_action_at_the_head_blocks():
    """A marker that names the head and is not APPROVE counts as BLOCK."""
    items = passes()
    items[3] = review(
        login="ditto-code[bot]",
        state="COMMENTED",
        body=f"<!-- ditto-review-verdict:v1:COMMENT:{HEAD} -->",
        id=4,
    )
    result = RC.evaluate(items, HEAD)
    assert result.verdicts["ditto"] == "BLOCK"
    assert result.conclusion == "failure"


def test_ditto_approve_on_line_3_passes_and_request_changes_blocks():
    approve = review(
        login="ditto-code[bot]",
        state="APPROVED",
        body=(
            "Ditto: approved, no blocking findings.\n\n"
            f"<!-- ditto-review-verdict:v1:APPROVE:{HEAD} -->"
        ),
        id=4,
    )
    items = passes()
    items[3] = approve
    assert RC.evaluate(items, HEAD).verdicts["ditto"] == "PASS"

    items[3] = review(
        login="ditto-code[bot]",
        state="CHANGES_REQUESTED",
        body=(
            "Ditto: changes requested.\n\n"
            f"<!-- ditto-review-verdict:v1:REQUEST_CHANGES:{HEAD} -->"
        ),
        id=4,
    )
    blocked = RC.evaluate(items, HEAD)
    assert blocked.verdicts["ditto"] == "BLOCK"
    assert blocked.conclusion == "failure"


def test_ditto_changes_requested_state_blocks_even_with_an_approve_marker():
    items = passes()
    items[3] = review(
        login="ditto-code[bot]",
        state="CHANGES_REQUESTED",
        body=f"note\n\n<!-- ditto-review-verdict:v1:APPROVE:{HEAD} -->",
        id=4,
    )
    result = RC.evaluate(items, HEAD)
    assert result.verdicts["ditto"] == "BLOCK"
    assert result.conclusion == "failure"


def test_ditto_approved_state_with_request_changes_marker_blocks():
    real = FIXTURES["reviews"]["6218284072"]
    body = real["body"].replace("APPROVE:", "REQUEST_CHANGES:")
    items = passes(real["commit_id"])
    items[3] = review(
        login="ditto-code[bot]",
        state="APPROVED",
        body=body,
        commit_id=real["commit_id"],
        id=real["id"],
    )
    result = RC.evaluate(items, real["commit_id"])
    assert result.verdicts["ditto"] == "BLOCK"


def test_real_ditto_approve_and_request_changes_payloads():
    approve = FIXTURES["reviews"]["6218284072"]
    result = RC.evaluate([approve], approve["commit_id"])
    assert result.verdicts["ditto"] == "PASS"

    changes = FIXTURES["reviews"]["5661535212"]
    result = RC.evaluate([changes], changes["commit_id"])
    assert result.verdicts["ditto"] == "BLOCK"


def test_cursor_live_formats_and_blocking_words():
    live = FIXTURES["reviews"]["6164935956"]
    assert live["body"].splitlines()[0].startswith("<!-- CURSOR_AUTOMATION_ID:")
    result = RC.evaluate([live], live["commit_id"])
    assert result.verdicts["cursor"] == "PASS"

    for word in ("CHANGES REQUESTED", "ISSUES FOUND", "FAIL"):
        blocked = RC.evaluate(
            [review(body=f"VERDICT: {word} @ {HEAD}", state="COMMENTED")],
            HEAD,
        )
        assert blocked.verdicts["cursor"] == "BLOCK"


def test_cursor_sentence_does_not_count_and_the_last_line_wins():
    """A BLOCK in a body is sticky; otherwise the last standalone verdict wins."""
    prose = (
        f"The post says VERDICT: PASS @ {HEAD} in the middle of a sentence, "
        "which is not a verdict line."
    )
    result = RC.evaluate([review(body=prose, state="COMMENTED")], HEAD)
    assert "cursor" not in result.verdicts

    body = f"VERDICT: PASS @ {HEAD}\n\nVERDICT: CHANGES REQUESTED @ {HEAD}\n"
    result = RC.evaluate([review(body=body, state="COMMENTED")], HEAD)
    assert result.verdicts["cursor"] == "BLOCK"


def test_empty_approved_cursor_review_is_ignored():
    real = FIXTURES["reviews"]["6164225367"]
    assert real["body"] == ""
    assert real["state"] == "APPROVED"
    result = RC.evaluate([real], real["commit_id"])
    assert "cursor" not in result.verdicts


def test_bot_changes_requested_without_a_marker_blocks():
    result = RC.evaluate(
        [review(state="CHANGES_REQUESTED", body="Please fix the race.")],
        HEAD,
    )
    assert result.verdicts["cursor"] == "BLOCK"
    assert result.conclusion == "failure"

    ditto = review(
        login="ditto-code[bot]",
        state="CHANGES_REQUESTED",
        body="Blocking findings, marker missing.",
    )
    assert RC.evaluate([ditto], HEAD).verdicts["ditto"] == "BLOCK"


def test_commit_at_head_with_an_older_embedded_sha_is_not_a_verdict():
    """#1679 review 6185498747: commit_id 7aa8ea83, VERDICT SHA 1f5942eb."""
    real = FIXTURES["reviews"]["6185498747"]
    assert "1f5942eb1c8bc987fa133388cfaa8cab44de5f19" in real["body"]
    assert real["commit_id"].startswith("7aa8ea83")
    stale = RC.evaluate([real], real["commit_id"])
    assert "cursor" not in stale.verdicts

    body = "`VERDICT: PASS @ 1f5942eb1c8bc987fa133388cfaa8cab44de5f19`\n"
    styled = review(body=body, commit_id=HEAD, state="COMMENTED")
    result = RC.evaluate([styled], HEAD)
    assert "cursor" not in result.verdicts
    assert result.conclusion != "success"


def test_multiline_stale_wrapper_is_skipped():
    real = FIXTURES["reviews"]["6185498747"]
    assert real["body"].startswith("<details>\n<summary>Stale comment</summary>")
    result = RC.evaluate([real], HEAD)
    assert "cursor" not in result.verdicts


def test_cursor_evidence_line_prefix_parses():
    real = FIXTURES["reviews"]["6217990282"]
    line = next(
        row for row in real["body"].splitlines() if "Verdict evidence line" in row
    )
    sha = "244ab445ec4d8b6faa810e5509f9b153f4ed0099"
    assert sha in line
    result = RC.evaluate(
        [review(body=line + "\n", commit_id=sha, state="COMMENTED")],
        sha,
    )
    assert result.verdicts["cursor"] == "PASS"


def test_bold_gemini_block_on_line_1_blocks_and_line_2_fails():
    blocked = RC.evaluate([comment(f"**GEMINI: BLOCK @ {HEAD}**\n\nreason\n")], HEAD)
    assert blocked.verdicts["gemini"] == "BLOCK"
    assert blocked.conclusion == "failure"

    late = RC.evaluate(
        [comment(f"Thanks for the review.\n\nGEMINI: PASS @ {HEAD}\n")],
        HEAD,
        head_committed_at="2026-11-01T00:00:00Z",
    )
    assert late.conclusion == "failure"
    assert "verdict line must be the first non-blank line" in late.title
    assert late.verdicts.get("gemini") != "PASS"


def test_verdict_after_a_closing_fence_must_be_the_first_line():
    body = f"```\nnotes\n```\nGEMINI: PASS @ {HEAD}\n"
    result = RC.evaluate(
        [comment(body)], HEAD, head_committed_at="2026-11-01T00:00:00Z"
    )
    assert result.conclusion == "failure"
    assert "first non-blank" in result.title


def test_claude_app_owner_comment_does_not_count():
    recorded = FIXTURES["comments"]["7516774860"]
    assert recorded["performed_via_github_app"]["slug"] == "claude"
    items = passes()
    items[1] = comment(
        f"GEMINI: PASS @ {HEAD}",
        id=2,
        app={"slug": "claude"},
        created_at="2026-12-01T00:00:01Z",
    )
    result = RC.evaluate(items, HEAD)
    assert "gemini" not in result.verdicts
    assert result.title == "waiting on: gemini"

    allowed = passes()
    allowed[1] = comment(
        f"GEMINI: PASS @ {HEAD}",
        id=2,
        app={"slug": "antigravity-for-github"},
        created_at="2026-12-01T00:00:01Z",
    )
    assert RC.evaluate(allowed, HEAD).conclusion == "success"


def test_backticked_replit_sha_from_1605_parses():
    recorded = FIXTURES["comments"]["7513836132"]
    sha = "e813e7f6c7547d647c46972f9de8e9270645d410"
    assert f"`{sha}`" in recorded["body"].splitlines()[0]
    at_reviewed = RC.evaluate([recorded], sha)
    assert at_reviewed.verdicts["replit"] == "PASS"
    at_later_head = RC.evaluate([recorded], FIXTURES["heads"]["1605"])
    assert "replit" not in at_later_head.verdicts


def test_1671_loose_lines_fail_that_sha_and_do_not_wedge_the_final_head():
    first = FIXTURES["comments"]["7362644459"]
    second = FIXTURES["comments"]["7362914041"]
    approved = FIXTURES["comments"]["7370425689"]
    old = "53f718153d788c4c9c504716adacea81cc179fbf"
    final_head = FIXTURES["heads"]["1671"]
    assert old in first["body"] and old in second["body"]
    at_old = RC.evaluate([first, second], old, head_committed_at="2026-12-02T23:00:00Z")
    assert at_old.conclusion == "failure"
    assert "unparseable" in at_old.title
    assert at_old.verdicts.get("replit") != "PASS"

    at_approved = RC.evaluate(
        [approved], final_head, head_committed_at="2026-12-03T06:00:00Z"
    )
    assert at_approved.conclusion == "failure"
    assert "unparseable" in at_approved.title

    strict = comment(
        f"REPLIT: PASS @ {final_head}",
        id=99,
        created_at="2026-12-03T14:00:00Z",
    )
    final = RC.evaluate(
        [first, second, strict],
        final_head,
        head_committed_at="2026-12-03T13:00:00Z",
    )
    assert final.verdicts["replit"] == "PASS"
    assert final.conclusion != "failure"


def test_loose_owner_synonyms_are_unparseable():
    for word in (
        "APPROVED",
        "APPROVED WITH NITS",
        "PASS WITH NITS",
        "PASS WITH NIT",
        "CHANGES REQUESTED",
        "REVISE",
        "MODIFY",
        "ACCEPT",
    ):
        result = RC.evaluate(
            [
                comment(
                    f"REPLIT: {word} @ {HEAD}",
                    created_at="2026-12-02T00:00:00Z",
                )
            ],
            HEAD,
            head_committed_at="2026-12-01T00:00:00Z",
        )
        assert result.conclusion == "failure", word
        assert "unparseable" in result.title
        assert result.verdicts.get("replit") != "PASS"


def test_status_correction_does_not_become_a_pass():
    items = [
        comment(
            f"REPLIT: CHANGES REQUESTED @ {HEAD}",
            id=1,
            created_at="2026-12-04T19:52:46Z",
        ),
        comment(
            f"REPLIT: CHECK STATUS CORRECTION @ {HEAD}",
            id=2,
            created_at="2026-12-04T19:53:10Z",
        ),
    ]
    result = RC.evaluate(items, HEAD, head_committed_at="2026-12-04T19:00:00Z")
    assert result.conclusion == "failure"
    assert "unparseable" in result.title
    assert result.verdicts.get("replit") != "PASS"


def test_login_match_is_case_insensitive():
    items = passes()
    items[0] = comment(f"REPLIT: PASS @ {HEAD}", login="CryptoReportHub", id=1)
    items[2] = review(login="CURSOR[bot]", body=f"VERDICT: PASS @ {HEAD}", id=3)
    assert RC.evaluate(items, HEAD).conclusion == "success"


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
            return [comment(f"REPLIT: PASS @ {HEAD}")]
        if path.endswith("/reviews?per_page=100"):
            return []
        if "/commits/" in path:
            return {"commit": {"committer": {"date": "2026-11-01T00:00:00Z"}}}
        raise AssertionError(path)

    assert RC.main(["--dry-run", "--pr", "5"], fetch=fetch) == 0
    out = capsys.readouterr().out
    assert "\n5\t" in out
    assert "in_progress" in out
    assert "waiting on: gemini" in out
    assert "gate unparseable-replit-cursor-ditto=0" in out
    assert RC.main(["--pr", "5"], fetch=fetch) == 2
    assert RC.main(["--dry-run", "--pr", "5", "--all-open"], fetch=fetch) == 2


def test_dry_run_all_open_skips_drafts_and_non_main(capsys):
    calls = []

    def fetch(path):
        calls.append(path)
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
        if "/commits/" in path:
            return {"commit": {"committer": {"date": "2026-11-01T00:00:00Z"}}}
        raise AssertionError(path)

    assert RC.main(["--dry-run", "--all-open"], fetch=fetch) == 0
    out = capsys.readouterr().out
    assert "\n3\t" in out
    assert "\n1\t" not in out
    assert "\n2\t" not in out


def test_fetch_flattens_paginated_lists(monkeypatch):
    payload = json.dumps([[{"id": 1}], [{"id": 2}]])

    class Proc:
        returncode = 0
        stdout = payload
        stderr = ""

    monkeypatch.setattr(RC.subprocess, "run", lambda *args, **kwargs: Proc())
    assert RC.github_fetch("repos/o/r/issues/1/comments?per_page=100") == [
        {"id": 1},
        {"id": 2},
    ]


def test_older_off_head_owner_block_does_not_fail_current_passes():
    """Item 1. A comment about another SHA adds no verdict and no failure."""
    head_at = "2026-12-01T00:00:00Z"
    older = comment(
        f"context before the verdict\nREPLIT: BLOCK @ {OLD}",
        id=50,
        created_at="2026-11-01T00:00:00Z",
    )
    result = RC.evaluate(passes() + [older], HEAD, head_committed_at=head_at)
    assert result.conclusion == "success"
    assert result.verdicts["replit"] == "PASS"

    line1 = comment(
        f"REPLIT: BLOCK @ {OLD}",
        id=51,
        created_at="2026-11-01T00:00:00Z",
    )
    again = RC.evaluate(passes() + [line1], HEAD, head_committed_at=head_at)
    assert again.conclusion == "success"
    assert "blocking" not in again.title
    assert "unparseable" not in again.title


def test_owner_line_must_match_the_pinned_format():
    """A line that names the head and is not the pinned format fails."""
    bodies = (
        f"REPLIT: PASS {HEAD} trailing prose",
        f"REPLIT: PASS {HEAD}",
    )
    for body in bodies:
        result = RC.evaluate(
            [comment(body, created_at="2026-12-02T00:00:00Z")],
            HEAD,
            head_committed_at="2026-12-01T00:00:00Z",
        )
        assert result.conclusion == "failure", body
        assert "unparseable" in result.title
        assert result.verdicts.get("replit") != "PASS"
    short = RC.evaluate(
        [comment(f"REPLIT: PASS @ {'a' * 7}", created_at="2026-12-02T00:00:00Z")],
        HEAD,
        head_committed_at="2026-12-01T00:00:00Z",
    )
    # A 7-hex prefix of the head is not a strict PASS. Round 10 fails it closed.
    assert short.verdicts.get("replit") == "BLOCK"
    assert "unparseable" in short.title
    assert short.conclusion == "failure"


def test_bare_block_after_the_head_commit_is_unparseable():
    """Item 3. A BLOCK with no SHA posted after the head commit fails closed."""
    for body in ("REPLIT: BLOCK", "GEMINI: BLOCK"):
        result = RC.evaluate(
            [comment(body, created_at="2026-12-02T00:00:00Z")],
            HEAD,
            head_committed_at="2026-12-01T00:00:00Z",
        )
        assert result.conclusion == "failure", body
        assert "unparseable" in result.title
        role = "replit" if body.startswith("REPLIT") else "gemini"
        assert role not in result.verdicts


def test_verdict_word_boundary_rejects_longer_tokens():
    """Item 4. The word must end at whitespace, @, or end of string."""
    for body in (
        f"GEMINI: PASS-WITH-BLOCKERS @ {HEAD}",
        f"GEMINI: PASSED @ {HEAD}",
        f"GEMINI: PASS-WITH-NITSX @ {HEAD}",
    ):
        result = RC.evaluate(
            [comment(body, created_at="2026-12-02T00:00:00Z")],
            HEAD,
            head_committed_at="2026-12-01T00:00:00Z",
        )
        assert result.verdicts.get("gemini") != "PASS", body
        assert result.conclusion == "failure", body
        assert "unparseable" in result.title


def test_head_block_inside_one_body_is_sticky():
    """Item 5. A head BLOCK survives a later PASS and a later non-head line."""
    cursor_cases = (
        f"VERDICT: CHANGES REQUESTED @ {HEAD}\nVERDICT: PASS @ {HEAD}\n",
        f"VERDICT: CHANGES REQUESTED @ {HEAD}\nVERDICT: PASS @ {OLD}\n",
        f"VERDICT: CHANGES REQUESTED @ {HEAD}\nVERDICT: PASS\n",
    )
    for body in cursor_cases:
        result = RC.evaluate([review(body=body, state="COMMENTED")], HEAD)
        assert result.verdicts["cursor"] == "BLOCK", body

    ditto_cases = (
        f"<!-- ditto-review-verdict:v1:REQUEST_CHANGES:{HEAD} -->\n"
        f"<!-- ditto-review-verdict:v1:APPROVE:{HEAD} -->\n",
        f"<!-- ditto-review-verdict:v1:REQUEST_CHANGES:{HEAD} -->\n"
        f"<!-- ditto-review-verdict:v1:APPROVE:{OLD} -->\n",
    )
    for body in ditto_cases:
        result = RC.evaluate(
            [review(login="ditto-code[bot]", state="APPROVED", body=body)],
            HEAD,
        )
        assert result.verdicts["ditto"] == "BLOCK", body


def test_old_sha_line_under_a_head_pass_does_not_fail():
    """Item 1. An old-SHA owner line under a head PASS is ignored."""
    body = f"REPLIT: PASS @ {HEAD}\n\n" "fixed in push N\n" f"REPLIT: BLOCK @ {OLD}\n"
    items = passes()
    items[0] = comment(body, id=1, created_at="2026-12-02T00:00:00Z")
    result = RC.evaluate(items, HEAD, head_committed_at="2026-12-01T00:00:00Z")
    assert result.conclusion == "success"
    assert result.verdicts["replit"] == "PASS"
    assert "first non-blank" not in result.title


def test_new_comment_about_an_old_sha_is_ignored():
    """Item 1. A newer comment whose line 1 names another SHA adds nothing."""
    newer = comment(
        f"REPLIT: BLOCK @ {OLD}",
        id=51,
        created_at="2026-12-03T00:00:00Z",
    )
    result = RC.evaluate(
        passes() + [newer], HEAD, head_committed_at="2026-12-01T00:00:00Z"
    )
    assert result.conclusion == "success"
    assert result.verdicts["replit"] == "PASS"
    assert "blocking" not in result.title
    assert "unparseable" not in result.title


def test_block_without_a_sha_is_sticky():
    """Item 2. A BLOCK with no SHA stays; otherwise the last standalone line wins."""
    for body in (
        f"VERDICT: BLOCK\nVERDICT: PASS @ {HEAD}\n",
        f"VERDICT: CHANGES REQUESTED\nVERDICT: PASS @ {HEAD}\n",
    ):
        result = RC.evaluate([review(body=body, state="COMMENTED")], HEAD)
        assert result.verdicts["cursor"] == "BLOCK", body

    ditto = (
        "<!-- ditto-review-verdict:v1:REQUEST_CHANGES -->\n"
        f"<!-- ditto-review-verdict:v1:APPROVE:{HEAD} -->\n"
    )
    blocked = RC.evaluate(
        [review(login="ditto-code[bot]", state="APPROVED", body=ditto)],
        HEAD,
    )
    assert blocked.verdicts["ditto"] == "BLOCK"

    last = RC.evaluate(
        [
            review(
                body=f"VERDICT: PASS-WITH-NITS @ {HEAD}\nVERDICT: PASS @ {HEAD}\n",
                state="COMMENTED",
            )
        ],
        HEAD,
    )
    assert last.verdicts["cursor"] == "PASS"


def test_bot_issue_comment_naming_the_head_does_not_count():
    """A Cursor or Ditto verdict counts only from a PR review at the head."""
    cursor_comment = comment(f"VERDICT: PASS @ {HEAD}", login="cursor[bot]", id=20)
    assert "commit_id" not in cursor_comment
    cursor = RC.evaluate(
        [
            comment(f"REPLIT: PASS @ {HEAD}", id=1),
            comment(f"GEMINI: PASS @ {HEAD}", id=2),
            review(
                login="ditto-code[bot]",
                state="APPROVED",
                body=f"<!-- ditto-review-verdict:v1:APPROVE:{HEAD} -->",
                id=4,
            ),
            cursor_comment,
        ],
        HEAD,
    )
    assert cursor.conclusion == "in_progress"
    assert "cursor" not in cursor.verdicts
    assert "waiting on: cursor" in cursor.title

    ditto_comment = comment(
        f"<!-- ditto-review-verdict:v1:APPROVE:{HEAD} -->",
        login="ditto-code[bot]",
        id=22,
    )
    ditto = RC.evaluate(
        [
            comment(f"REPLIT: PASS @ {HEAD}", id=1),
            comment(f"GEMINI: PASS @ {HEAD}", id=2),
            review(body=f"VERDICT: PASS @ {HEAD}", id=3),
            ditto_comment,
        ],
        HEAD,
    )
    assert ditto.conclusion == "in_progress"
    assert "ditto" not in ditto.verdicts
    assert "waiting on: ditto" in ditto.title


def test_ci_gates_matches_the_owner_parser_and_keeps_the_removed_table():
    text = (REPO / "docs" / "ci-gates.md").read_text(encoding="utf-8")
    assert "## Removed (2026-07-24)" in text
    assert (
        "| `ci-check.yml` | Duplicated contract tests under a second workflow name |"
        in text
    )
    assert (
        "| `phase-k.yml` | Eight gates with overlap (duplicate health/subnets), "
        "non-blocking lint theater, GATE 7/8 no-ops |" in text
    )
    assert "full 40-hex head SHA after `@`" in text
    assert "7 to 40 hex SHA that is a prefix of the head" not in text
    assert "`@` or `at` both count" not in text
    assert "review.commit_id" in text


def test_gemini_block_is_not_counted_as_waiting():
    """Item 4. The waiting count matches the waiting-on list, not any gemini mention."""
    row = {
        "pr": 1,
        "state": "open",
        "merged_at": "",
        "head": HEAD,
        "result": RC.evaluate([comment(f"GEMINI: BLOCK @ {HEAD}")], HEAD),
    }
    text, _unparseable = RC.format_report([row])
    assert row["result"].title == "blocking: gemini"
    assert "waiting_on_gemini_in_title=0" in text
    assert "blocking-verdict-at-head-as-success" not in text


def test_cursor_changes_requested_state_blocks_a_pass_line():
    """Item 6. Cursor state CHANGES_REQUESTED blocks even when the line says PASS."""
    result = RC.evaluate(
        [review(state="CHANGES_REQUESTED", body=f"VERDICT: PASS @ {HEAD}")],
        HEAD,
    )
    assert result.verdicts["cursor"] == "BLOCK"
    assert result.conclusion == "failure"


def test_progress_comment_is_not_a_ditto_verdict():
    body = f"<!-- ditto-review-progress:v1:running:{HEAD} -->\n"
    result = RC.evaluate(
        [review(login="ditto-code[bot]", state="COMMENTED", body=body)],
        HEAD,
    )
    assert "ditto" not in result.verdicts
    assert "unparseable" not in result.title


def _role_body(role, first, second=None):
    """One body: a strict pass line, then an optional second verdict line."""
    if role == "cursor":
        lines = [f"VERDICT: {first}"]
        if second:
            lines.append(f"VERDICT: {second}")
        return "\n".join(lines) + "\n", review(body="\n".join(lines) + "\n", state="COMMENTED")
    if role == "ditto":
        lines = [f"<!-- ditto-review-verdict:v1:{first} -->"]
        if second:
            lines.append(f"<!-- ditto-review-verdict:v1:{second} -->")
        return "\n".join(lines) + "\n", review(
            login="ditto-code[bot]",
            state="COMMENTED",
            body="\n".join(lines) + "\n",
        )
    lines = [f"REPLIT: {first}"]
    if second:
        lines.append(f"REPLIT: {second}")
    return "\n".join(lines) + "\n", comment("\n".join(lines) + "\n")


def test_non_strict_verdict_line_fails_closed_for_every_role():
    """A head line that is not a strict PASS cannot leave an earlier PASS standing."""
    cases = {
        "cursor": (
            f"PASS @ {HEAD}",
            f"FAIL @ {HEAD} — blocker found",
            f"BLOCK @ {HEAD} — blocking issue",
            f"BOGUS @ {HEAD}",
        ),
        "ditto": (
            f"APPROVE:{HEAD}",
            f"FAIL:{HEAD} — blocker found",
            f"REQUEST_CHANGES:{HEAD} — blocking issue",
            f"CONFUSED:{HEAD}",
        ),
        "replit": (
            f"PASS @ {HEAD}",
            f"FAIL @ {HEAD} — blocker found",
            f"BLOCK @ {HEAD} — blocking issue",
            f"BOGUS @ {HEAD}",
        ),
    }
    for role, (ok, fail, block, unknown) in cases.items():
        for second in (fail, block, unknown):
            _body, item = _role_body(role, ok, second)
            result = RC.evaluate([item], HEAD)
            assert result.conclusion == "failure", (role, second)
            assert result.verdicts.get(role) == "BLOCK", (role, second)
        _body, alone = _role_body(role, ok)
        passed = RC.evaluate([alone], HEAD)
        assert passed.verdicts.get(role) == "PASS", role


def test_owner_block_is_visible_past_another_sha_and_a_short_prefix():
    """Line 1 naming another SHA cannot hide a later head BLOCK."""
    hidden = comment(
        f"REPLIT: PASS @ {OLD}\n\nREPLIT: BLOCK @ {HEAD}\n",
        id=2,
        created_at="2026-12-03T00:00:00Z",
    )
    result = RC.evaluate(
        [comment(f"REPLIT: PASS @ {HEAD}", id=1), hidden],
        HEAD,
        head_committed_at="2026-12-01T00:00:00Z",
    )
    assert result.verdicts["replit"] == "BLOCK"
    assert result.conclusion == "failure"

    prefix = comment(
        f"GEMINI: BLOCK @ {HEAD[:7]}",
        id=3,
        created_at="2026-12-03T00:00:00Z",
    )
    prefixed = RC.evaluate(
        [comment(f"GEMINI: PASS @ {HEAD}", id=1), prefix],
        HEAD,
        head_committed_at="2026-12-01T00:00:00Z",
    )
    assert prefixed.verdicts["gemini"] == "BLOCK"
    assert prefixed.conclusion == "failure"

    prose = comment(
        "REPLIT: BLOCK — broken",
        id=4,
        created_at="2026-12-03T00:00:00Z",
    )
    trailed = RC.evaluate(
        [comment(f"REPLIT: PASS @ {HEAD}", id=1), prose],
        HEAD,
        head_committed_at="2026-12-01T00:00:00Z",
    )
    assert trailed.verdicts["replit"] == "BLOCK"


def test_bare_block_uses_submitted_at_and_fails_when_the_head_date_is_missing():
    item = review(
        login="cryptoreporthub",
        body="GEMINI: BLOCK",
        submitted_at="2026-12-02T00:00:00Z",
    )
    assert "created_at" not in item
    stamped = RC.evaluate([item], HEAD, head_committed_at="2026-12-01T00:00:00Z")
    assert stamped.conclusion == "failure"
    assert "unparseable" in stamped.title

    missing = RC.evaluate(
        [comment("REPLIT: BLOCK", created_at="2026-12-02T00:00:00Z")],
        HEAD,
    )
    assert missing.conclusion == "failure"
    assert "unparseable" in missing.title


def test_commonmark_fence_stays_open_until_the_same_marker_closes_it():
    four = "````\n```\n" f"VERDICT: PASS @ {HEAD}\n" "````\n"
    tilde = "~~~\n```\n" f"VERDICT: PASS @ {HEAD}\n" "~~~\n"
    for body in (four, tilde):
        items = passes()
        items[2] = review(body=body, state="COMMENTED", id=3)
        result = RC.evaluate(items, HEAD)
        assert "cursor" not in result.verdicts
        assert result.conclusion != "success"


def test_ci_gates_verdict_examples_match_the_parser():
    """Docs list the lines the parser accepts, and each example parses that way."""
    text = (REPO / "docs" / "ci-gates.md").read_text(encoding="utf-8")
    match = re.search(r"```verdict-examples\n(.*?)```", text, re.S)
    assert match, "docs/ci-gates.md has no verdict-examples block"
    rows = [row.strip() for row in match.group(1).splitlines() if row.strip()]
    assert rows
    for row in rows:
        example, expected = [part.strip() for part in row.split("=>")]
        example = example.replace("<prefix>", HEAD[:7]).replace("<head>", HEAD)
        if "ditto-review-verdict:" in example:
            item = review(
                login="ditto-code[bot]", state="COMMENTED", body=example + "\n"
            )
            role = "ditto"
        elif re.search(r"(?i)verdict\s*:", example):
            item = review(body=example + "\n", state="COMMENTED")
            role = "cursor"
        else:
            item = comment(example + "\n")
            role = "gemini" if "GEMINI" in example.upper() else "replit"
        result = RC.evaluate([item], HEAD)
        if expected == "pending":
            assert role not in result.verdicts, row
            assert result.conclusion != "success", row
            continue
        assert result.verdicts.get(role) == expected, row


def test_owner_line_without_a_sha_is_ignored_before_the_head():
    """A no-SHA owner line counts only after the head commit."""
    head_at = "2026-12-02T00:00:00Z"
    old = comment(
        "GEMINI: waiting on CI",
        id=8,
        created_at="2026-12-01T00:00:00Z",
    )
    result = RC.evaluate(
        passes() + [old],
        HEAD,
        head_committed_at=head_at,
    )
    assert result.verdicts["gemini"] == "PASS"
    assert "unparseable" not in result.title
    assert result.conclusion == "success"

    late = comment(
        "GEMINI: waiting on CI",
        id=9,
        created_at="2026-12-03T00:00:00Z",
    )
    failed = RC.evaluate([late], HEAD, head_committed_at=head_at)
    assert failed.conclusion == "failure"
    assert failed.verdicts.get("gemini") != "PASS"


def test_owner_role_and_verdict_words_are_case_insensitive():
    blocked = RC.evaluate(
        [comment(f"REPLIT: PASS @ {HEAD}\nreplit: block @ {HEAD} oops\n")],
        HEAD,
    )
    assert blocked.verdicts["replit"] == "BLOCK"
    assert blocked.conclusion == "failure"

    passed = RC.evaluate([comment(f"gemini: pass @ {HEAD}\n")], HEAD)
    assert passed.verdicts["gemini"] == "PASS"


def test_newer_head_review_without_a_verdict_clears_an_older_pass():
    """The newest head review with no verdict leaves that role pending."""
    cases = (
        (
            "cursor",
            "cursor[bot]",
            f"VERDICT: PASS @ {HEAD}",
            "```\n" f"VERDICT: PASS @ {HEAD}\n",
        ),
        (
            "ditto",
            "ditto-code[bot]",
            f"<!-- ditto-review-verdict:v1:APPROVE:{HEAD} -->",
            "```\n" f"<!-- ditto-review-verdict:v1:APPROVE:{HEAD} -->\n",
        ),
    )
    for role, login, older_body, fence in cases:
        items = [
            comment(f"REPLIT: PASS @ {HEAD}", id=1),
            comment(f"GEMINI: PASS @ {HEAD}", id=2),
            review(
                login=login,
                body=older_body,
                id=10,
                submitted_at="2026-12-01T00:00:00Z",
                state="COMMENTED",
            ),
            review(
                login=login,
                body=fence,
                id=11,
                submitted_at="2026-12-02T00:00:00Z",
                state="COMMENTED",
            ),
        ]
        if role == "cursor":
            items.append(
                review(
                    login="ditto-code[bot]",
                    state="APPROVED",
                    body=f"<!-- ditto-review-verdict:v1:APPROVE:{HEAD} -->",
                    id=12,
                )
            )
        else:
            items.append(review(body=f"VERDICT: PASS @ {HEAD}", id=12))
        result = RC.evaluate(items, HEAD)
        assert role not in result.verdicts, role
        assert result.conclusion == "in_progress", role
        assert f"{role}: newest review has no verdict" in result.title, role
        assert result.conclusion != "success"


def test_ditto_marker_is_only_a_case_insensitive_comment_line():
    low = review(
        login="ditto-code[bot]",
        state="COMMENTED",
        body=f"<!-- ditto-review-verdict:v1:approve:{HEAD} -->\n",
    )
    assert RC.evaluate([low], HEAD).verdicts["ditto"] == "PASS"

    quoted = review(
        login="ditto-code[bot]",
        state="COMMENTED",
        body=f"See <!-- ditto-review-verdict:v1:APPROVE:{HEAD} --> in the note.\n",
    )
    result = RC.evaluate([quoted], HEAD)
    assert "ditto" not in result.verdicts


def test_fence_with_an_info_string_hides_a_verdict():
    bodies = (
        "```text\n" f"VERDICT: PASS @ {HEAD}\n" "```\n",
        "~~~python\n" f"VERDICT: PASS @ {HEAD}\n" "~~~\n",
    )
    for body in bodies:
        items = passes()
        items[2] = review(body=body, state="COMMENTED", id=3)
        result = RC.evaluate(items, HEAD)
        assert "cursor" not in result.verdicts, body
        assert result.conclusion != "success"


def test_edited_block_is_ordered_by_updated_at():
    """A comment edited to BLOCK uses the edit time, so it can follow a newer PASS."""
    items = [
        comment(
            f"REPLIT: BLOCK @ {HEAD}",
            id=1,
            created_at="2026-12-01T00:00:00Z",
            updated_at="2026-12-05T00:00:00Z",
        ),
        comment(
            f"REPLIT: PASS @ {HEAD}",
            id=2,
            created_at="2026-12-03T00:00:00Z",
            updated_at="2026-12-03T00:00:00Z",
        ),
    ]
    result = RC.evaluate(items, HEAD)
    assert result.verdicts["replit"] == "BLOCK"

    head_at = "2026-12-02T00:00:00Z"
    edited = comment(
        "GEMINI: waiting on CI",
        id=8,
        created_at="2026-12-01T00:00:00Z",
        updated_at="2026-12-03T00:00:00Z",
    )
    late = RC.evaluate(passes() + [edited], HEAD, head_committed_at=head_at)
    assert late.conclusion == "failure"
    assert late.verdicts.get("gemini") != "PASS"


def test_unclosed_fence_still_counts_a_block():
    """A non-pass inside a fence that never closes still blocks. A pass there does not."""
    bodies = {
        "cursor": (
            "cursor[bot]",
            f"VERDICT: PASS @ {HEAD}\n```\nVERDICT: BLOCK @ {HEAD}\n",
        ),
        "ditto": (
            "ditto-code[bot]",
            "<!-- ditto-review-verdict:v1:APPROVE:"
            f"{HEAD} -->\n```\n"
            "<!-- ditto-review-verdict:v1:REQUEST_CHANGES:"
            f"{HEAD} -->\n",
        ),
        "replit": (
            "cryptoreporthub",
            f"REPLIT: PASS @ {HEAD}\n```\nREPLIT: BLOCK @ {HEAD}\n",
        ),
    }
    for role, (login, body) in bodies.items():
        item = (
            comment(body)
            if role == "replit"
            else review(login=login, body=body, state="COMMENTED")
        )
        result = RC.evaluate([item], HEAD)
        assert result.verdicts.get(role) == "BLOCK", role


def test_pass_hidden_by_markdown_does_not_count():
    hidden = (
        "```\n" f"VERDICT: PASS @ {HEAD}\n" "    ```\n",
        f"    VERDICT: PASS @ {HEAD}\n",
        f"\tVERDICT: PASS @ {HEAD}\n",
        f"> note\nVERDICT: PASS @ {HEAD}\n",
    )
    for body in hidden:
        result = RC.evaluate([review(body=body, state="COMMENTED")], HEAD)
        assert "cursor" not in result.verdicts, repr(body)
        assert result.verdicts.get("cursor") != "PASS"

    blocked = RC.evaluate(
        [review(body=f"    VERDICT: BLOCK @ {HEAD}\n", state="COMMENTED")],
        HEAD,
    )
    assert blocked.verdicts["cursor"] == "BLOCK"

    # A 4-space fence closer does not end the fence, so the BLOCK inside still counts.
    fake_closer = (
        "```\n"
        f"VERDICT: BLOCK @ {HEAD}\n"
        "    ```\n"
        f"VERDICT: PASS @ {HEAD}\n"
    )
    hidden_block = RC.evaluate(
        [review(body=fake_closer, state="COMMENTED")], HEAD
    )
    assert hidden_block.verdicts["cursor"] == "BLOCK"


def test_cursor_line_allows_one_trailing_period():
    for body in (f"VERDICT: PASS.\n", f"VERDICT: PASS @ {HEAD}.\n"):
        result = RC.evaluate([review(body=body, state="COMMENTED")], HEAD)
        assert result.verdicts["cursor"] == "PASS", body
    prose = RC.evaluate(
        [review(body="VERDICT: PASS. looks good\n", state="COMMENTED")],
        HEAD,
    )
    assert "cursor" not in prose.verdicts
    assert prose.conclusion == "in_progress"


CURSOR_REVIEW_6251857176 = """<!-- CURSOR_AUTOMATION_ID: e211187d-cff6-11f1-89ee-7aa6f0729b11 | RUN_ID: bc-f23055c2-6a6d-491b-a4e4-8d9999f29537 -->
## 1. Verdict & Summary

- **Verdict:** `PASS` at head `0a22c023084cd027e03765583757c8c7bbb46f6d`.
- **In your own words:** Round 6 tightens three real wedge cases in the read-only review-complete gate: edited owner comments that now read `BLOCK` sort by `max(created_at, updated_at)`; non-`PASS` lines inside an unclosed fence are still scanned (only `PASS` stays suppressed); and smoke hydration no longer treats `timeout` + `0 passed` as green. Docs (`ci-gates.md`, `AGENTS.md`, `replit.md`) match the parser behavior.
- **Blast radius:** `.github/scripts/review_complete.py` (merge gate semantics, shadow-only today); `.github/workflows/ci-smoke.yml` hydration branch (required `smoke` job). Verify with:
  - `.venv/bin/python -m pytest tests/test_review_complete.py tests/test_ci_smoke_hydration.py -q`
  - `.venv/bin/python -m pytest tests/test_endpoint_contract.py -q`
  - `.venv/bin/python .github/scripts/review_complete.py --dry-run --pr 1693`

| Location | Claim | Evidence | Verified |
|----------|-------|----------|----------|
| `review_complete.py:475-486` | Edited `BLOCK` uses later of `updated_at`/`created_at` for bare-BLOCK dating | `test_edited_block_is_ordered_by_updated_at` MEASURED (pytest) | MEASURED |
| `review_complete.py:210-212` | Unclosed fence appends inner lines; `BLOCK` not suppressed | `test_unclosed_fence_still_counts_a_block` MEASURED | MEASURED |
| `ci-smoke.yml:164-165` | Exit 124 requires `[1-9]… passed` | `test_exit_124_with_zero_passed_is_not_a_pass` MEASURED | MEASURED |
| `review_complete.py:771-787` | CLI refuses non-`--dry-run` | MEASURED: no write path in `main` | INFERRED |

---

## Phase 0 — Premise

1. **Premise:** Ship Units 0–1: canonical verdict formats, pure `evaluate()` + read-only CLI, smoke hydration guard, tests/docs—no check-run workflow yet.
2. **Frame audit:** Alternative frame “wire enforcement now” is intentionally deferred; diff contains no workflow posting `review-complete` checks (VERIFIED: no new workflow file; script stderr gate at `771-787`).
3. **Claim vs diff:** **VERIFIED** — eight files per `git diff c5884801…0a22c023 --stat` MEASURED.
4. **Fix classification:** `[ROOT CAUSE REPAIR]` for fence/unclosed visibility (`173-212`), owner edit dating (`475-486`), hydration false-green (`ci-smoke.yml:165`); not symptom-only guards.

---

## 2. Principles Checklist

| Principle | Result | Evidence |
|-----------|--------|----------|
| Verify claims | Pass | PR body matches tree; round-6 commit message matches `git show 0a22c023` MEASURED |
| Fix root causes | Pass | See Phase 0 #4 |
| Behavior over implementation | Pass | 70 tests hit `evaluate()` outputs and hydration exit codes, not private helpers |
| Concurrency & locks | Pass | `evaluate()` pure; no shared mutable state INFERRED |
| Idempotency | Pass | Repeated `--dry-run` read-only MEASURED |
| Boundaries & types | Pass | Regex/parsing at text boundary; `Verdict` enum internal |
| Domain modeling | Pass | Sticky-`BLOCK` / last-strict-pass policy centralized in parsers |
| Security | Pass | No new network attack surface; `gh api` only in CLI INFERRED; bounded PR item lists (ponytail: `--per_page=100` cap documented as accepted shadow risk in PR body) |

---

## 3. Actionable Findings

### P0 / Blocking

_None._

### P1 / Major

_None._

### P2 / Minor

| Location | Finding | Evidence | Severity | Fix |
|----------|---------|----------|----------|-----|
| `review_complete.py:204-206` | A verdict on a line that **starts with `>`** is skipped entirely, so `> REPLIT: BLOCK @ <head>` is invisible to the gate | Documented at `docs/ci-gates.md:49`; no pytest for `>`-prefixed `BLOCK` | P2 | Optional hardening: treat `>` lines like lazy continuation (read `BLOCK`, suppress only `PASS`) if product wants fail-closed blockquotes |
| `review_complete.py:678-679` | Comments+reviews fetched with `per_page=100` only | INFERRED from `_pull`; accepted risk in PR scope | P2 | Unit 2+: paginate until empty |

### Nits

_None blocking merge of this slice._

---

## 4. Verification Evidence

```text
$ git rev-parse HEAD
0a22c023084cd027e03765583757c8c7bbb46f6d

$ .venv/bin/python -m pytest tests/test_review_complete.py tests/test_ci_smoke_hydration.py -q
70 passed in 1.09s

$ .venv/bin/python -m pytest tests/test_endpoint_contract.py -q
146 passed in 15.70s

$ .venv/bin/python .github/scripts/review_complete.py --dry-run --pr 1693
pr	…	1693	open		0a22c023084cd027e03765583757c8c7bbb46f6d	in_progress	waiting on: replit, gemini, cursor, ditto	…
```

Dry-run `in_progress` is expected until head-bound bot/owner verdicts exist for this SHA.

---

`VERDICT: PASS @ 0a22c023084cd027e03765583757c8c7bbb46f6d`

<div><a href="https://cursor.com/agents/bc-f23055c2-6a6d-491b-a4e4-8d9999f29537?cursor_ref=pr_footer&cursor_cta=open_in_web"><picture><source media="(prefers-color-scheme: dark)" srcset="https://cursor.com/assets/images/open-in-web-dark.png"><source media="(prefers-color-scheme: light)" srcset="https://cursor.com/assets/images/open-in-web-light.png"><img alt="Open in Web" width="114" height="28" src="https://cursor.com/assets/images/open-in-web-dark.png"></picture></a>&nbsp;<a href="https://cursor.com/automations/e211187d-cff6-11f1-89ee-7aa6f0729b11"><picture><source media="(prefers-color-scheme: dark)" srcset="https://cursor.com/assets/images/view-automation-dark.png"><source media="(prefers-color-scheme: light)" srcset="https://cursor.com/assets/images/view-automation-light.png"><img alt="View Automation" width="141" height="28" src="https://cursor.com/assets/images/view-automation-dark.png"></picture></a>&nbsp;</div>

<sub>Sent by Cursor Automation: Auto-Review</sub>

"""


def test_cursor_at_head_summary_parses_as_the_word_says():
    """Cursor's own summary line is a pass when it names this head.

    A bound SHA with text beyond one period or a parenthetical blocks.
    Round 8 treated that trailing prose as neutral; round 9 restores the block.
    """
    head = "0a22c023084cd027e03765583757c8c7bbb46f6d"
    result = RC.evaluate(
        [
            review(
                body=CURSOR_REVIEW_6251857176,
                commit_id=head,
                state="COMMENTED",
                id=6251857176,
            )
        ],
        head,
    )
    assert result.verdicts["cursor"] == "PASS"

    blocked = RC.evaluate(
        [
            review(
                body=f"- **Verdict:** `BLOCK` at head `{HEAD}`.\n",
                state="COMMENTED",
            )
        ],
        HEAD,
    )
    assert blocked.verdicts["cursor"] == "BLOCK"

    prose = RC.evaluate(
        [
            review(
                body=f"- **Verdict:** `PASS` at head `{HEAD}` but see P1\n",
                state="COMMENTED",
            )
        ],
        HEAD,
    )
    assert prose.verdicts["cursor"] == "BLOCK"
    cleared = RC.evaluate(
        [
            review(
                body=(
                    f"- **Verdict:** `PASS` at head `{HEAD}` but see P1\n"
                    f"VERDICT: PASS @ {HEAD}\n"
                ),
                state="COMMENTED",
            )
        ],
        HEAD,
    )
    assert cleared.verdicts["cursor"] == "BLOCK"

    other = RC.evaluate(
        [
            review(
                body=f"- **Verdict:** `PASS` at head `{OLD}`.\n",
                state="COMMENTED",
            )
        ],
        HEAD,
    )
    assert "cursor" not in other.verdicts


def test_owner_list_marker_is_read():
    older = comment(
        f"GEMINI: PASS @ {HEAD}",
        id=1,
        created_at="2026-12-01T00:00:00Z",
    )
    dashed = comment(
        f"- GEMINI: BLOCK @ {HEAD}",
        id=2,
        created_at="2026-12-02T00:00:00Z",
    )
    numbered = comment(
        f"1. GEMINI: BLOCK @ {HEAD}",
        id=3,
        created_at="2026-12-02T00:00:00Z",
    )
    assert RC.evaluate([older, dashed], HEAD).verdicts["gemini"] == "BLOCK"
    assert RC.evaluate([older, numbered], HEAD).verdicts["gemini"] == "BLOCK"
    alone = RC.evaluate([comment(f"- REPLIT: PASS @ {HEAD}")], HEAD)
    assert alone.verdicts["replit"] == "PASS"


def _cursor_only(body: str, head: str = HEAD):
    return RC.evaluate([review(body=body, state="COMMENTED", commit_id=head)], head)


def test_cursor_prose_after_pass_is_neutral_and_a_structured_line_wins():
    """Prose after PASS is not a verdict word. A structured line at the head is."""
    prose = (
        "Verdict: PASS. No BLOCK findings.\n",
        "Verdict: PASS. Not a fail.\n",
        "**Verdict: PASS.** Previously BLOCK, now fixed\n",
        "**Verdict: PASS.** But P1 still open.\n",
        "**Verdict: PASS.** The blocking P1 is fixed.\n",
    )
    for line in prose:
        alone = _cursor_only(line)
        assert "cursor" not in alone.verdicts, line
        assert alone.conclusion == "in_progress", line
        with_line = _cursor_only(line + f"VERDICT: PASS @ {HEAD}\n")
        assert with_line.verdicts["cursor"] == "PASS", line

    not_a_pass = (
        "Verdict: PASS. This does NOT pass\n",
        "Verdict: PASS-WITH-NITS. One BLOCK-level nit? no\n",
    )
    for line in not_a_pass:
        result = _cursor_only(line)
        assert "cursor" not in result.verdicts, line
        assert result.verdicts.get("cursor") != "PASS", line
        assert result.conclusion != "success", line

    looks = _cursor_only(
        f"**Verdict: PASS.** Looks good.\nVERDICT: BLOCK @ {HEAD}\n"
    )
    assert looks.verdicts["cursor"] == "BLOCK"
    prose_block = _cursor_only(
        f"**Verdict: BLOCK.** P1 open.\nVERDICT: PASS @ {HEAD}\n"
    )
    assert prose_block.verdicts["cursor"] == "BLOCK"


def test_newer_neutral_cursor_review_clears_a_structured_pass():
    """A later prose-only review at the same head leaves Cursor pending."""
    older = review(
        body=f"VERDICT: PASS @ {HEAD}\n",
        id=3,
        submitted_at="2026-12-01T00:00:00Z",
    )
    newer = review(
        body="**Verdict: PASS.** The blocking P1 is fixed.\n",
        id=30,
        submitted_at="2026-12-02T00:00:00Z",
    )
    items = passes()
    items[2] = older
    result = RC.evaluate(items + [newer], HEAD)
    assert "cursor" not in result.verdicts
    assert result.conclusion == "in_progress"
    assert "cursor: newest review has no verdict" in result.title


def test_pr_1621_and_1628_cursor_shapes_at_head():
    """The prose lines that wedged those heads are not a false BLOCK."""
    pending_shapes = (
        "**Verdict: PASS** for the code at this SHA. This is a COMMENT, "
        "not an approval. It supersedes the `CHANGES REQUESTED` on an older "
        "commit; that P1 is closed.\n",
        "**Verdict:** PASS. No P0 or P1 defect in the diff. Findings below "
        "are non-blocking.\n",
    )
    for body in pending_shapes:
        result = _cursor_only(body)
        assert "cursor" not in result.verdicts, body
        assert result.conclusion == "in_progress", body

    passing_shapes = (
        "**Verdict: PASS.** The fix is correct and both new tests guard it. "
        "Three P2 findings below; none blocks merge.\n"
        "- **Verdict:** `PASS`\n",
        "**Verdict: PASS** for the code at this SHA. Both items are fixed.\n",
        "**Verdict:** `PASS`. No P0 or P1 in this head. The P2 items below "
        "do not block.\n",
    )
    for body in passing_shapes:
        result = _cursor_only(body + f"VERDICT: PASS @ {HEAD}\n")
        assert result.verdicts["cursor"] == "PASS", body


def _cursor_among_passes(body: str):
    items = passes()
    items[2] = review(body=body, state="COMMENTED", id=3)
    return RC.evaluate(items, HEAD)


def _owner_among_passes(body: str):
    return RC.evaluate(
        [
            comment(body, id=1),
            review(body=f"VERDICT: PASS @ {HEAD}", id=3, state="COMMENTED"),
            review(
                login="ditto-code[bot]",
                state="APPROVED",
                body=f"<!-- ditto-review-verdict:v1:APPROVE:{HEAD} -->",
                id=4,
            ),
        ],
        HEAD,
    )


def test_commonmark_hides_pass_and_keeps_visible_block():
    """Round 9. Hidden PASS is not a pass. A visible BLOCK still blocks."""
    hidden_cursor = (
        "   \tVERDICT: PASS @ " + HEAD,
        "> VERDICT: PASS @ " + HEAD,
    )
    for body in hidden_cursor:
        result = _cursor_among_passes(body)
        assert result.verdicts.get("cursor") != "PASS", repr(body)
        assert "cursor" not in result.verdicts, repr(body)
        assert result.conclusion != "success", repr(body)
    # A PASS inside an HTML comment is a hidden span: unparseable-block, not pending.
    comment_pass = _cursor_among_passes(
        "<!--\n" + f"VERDICT: PASS @ {HEAD}\n" + "-->"
    )
    assert comment_pass.verdicts["cursor"] == "BLOCK"
    assert comment_pass.conclusion == "failure"
    hidden_owner = _owner_among_passes("   \tREPLIT: PASS @ " + HEAD)
    assert "replit" not in hidden_owner.verdicts
    assert hidden_owner.conclusion != "success"

    numbered = _cursor_among_passes(
        f"VERDICT: PASS @ {HEAD}\n1. VERDICT: BLOCK @ {HEAD}\n"
    )
    assert numbered.verdicts["cursor"] == "BLOCK"
    assert _cursor_among_passes("+ VERDICT: PASS @ " + HEAD).verdicts["cursor"] == "PASS"
    assert _cursor_among_passes("1. VERDICT: PASS @ " + HEAD).verdicts["cursor"] == "PASS"

    cited = _cursor_among_passes(
        f"VERDICT: PASS @ {HEAD}\n"
        f"VERDICT: BLOCK (regression from @{OLD[:7]})\n"
    )
    assert cited.verdicts["cursor"] == "BLOCK"
    owner_cited = _owner_among_passes(
        f"REPLIT: PASS @ {HEAD}\nREPLIT: BLOCK, regression from @{OLD[:7]}\n"
    )
    assert owner_cited.verdicts["replit"] == "BLOCK"

    quoted = _owner_among_passes(
        f"REPLIT: PASS @ {HEAD}\n> REPLIT: BLOCK @ {HEAD}\n"
    )
    assert quoted.verdicts["replit"] == "BLOCK"
    fence = _owner_among_passes("```REPLIT: BLOCK @ " + HEAD)
    assert fence.verdicts["replit"] == "BLOCK"

    both = _owner_among_passes(
        f"REPLIT: PASS @ {HEAD}\nGEMINI: BLOCK @ {HEAD}\n"
    )
    assert both.verdicts["replit"] == "PASS"
    assert both.verdicts["gemini"] == "BLOCK"
    swapped = _owner_among_passes(
        f"REPLIT: BLOCK @ {HEAD}\nGEMINI: PASS @ {HEAD}\n"
    )
    assert swapped.verdicts["replit"] == "BLOCK"
    assert swapped.verdicts["gemini"] == "PASS"

    rejected = _cursor_among_passes(f"VERDICT: PASS @ {HEAD}\nVERDICT: REJECT\n")
    assert rejected.verdicts["cursor"] == "BLOCK"
    do_not = _cursor_only("VERDICT: PASS. DO NOT MERGE\n")
    # The paragraph holds a verdict line and "do not merge", so Cursor blocks.
    assert do_not.verdicts["cursor"] == "BLOCK"
    alone = _cursor_only(f"VERDICT: PASS @ {HEAD} but see P1\n")
    assert alone.verdicts["cursor"] == "BLOCK"
    summary = _cursor_only(
        f"- **Verdict:** `PASS` at head `{HEAD}` but see P1\n"
    )
    assert summary.verdicts["cursor"] == "BLOCK"
    unresolved = _cursor_among_passes(
        f"VERDICT: PASS @ {HEAD}\n"
        f"VERDICT: PASS @ {HEAD} but BLOCK: unresolved\n"
    )
    assert unresolved.verdicts["cursor"] == "BLOCK"


def test_two_roles_in_one_owner_comment_keep_a_gemini_block():
    """A later Replit PASS must not drop the Gemini BLOCK from the middle comment."""
    items = [
        comment(
            f"GEMINI: PASS @ {HEAD}",
            id=1,
            created_at="2026-12-01T00:00:00Z",
        ),
        comment(
            f"GEMINI: BLOCK @ {HEAD}\nREPLIT: BLOCK @ {HEAD}",
            id=2,
            created_at="2026-12-02T00:00:00Z",
        ),
        comment(
            f"REPLIT: PASS @ {HEAD}",
            id=3,
            created_at="2026-12-03T00:00:00Z",
        ),
        review(body=f"VERDICT: PASS @ {HEAD}", id=4, state="COMMENTED"),
        review(
            login="ditto-code[bot]",
            state="APPROVED",
            body=f"<!-- ditto-review-verdict:v1:APPROVE:{HEAD} -->",
            id=5,
        ),
    ]
    result = RC.evaluate(items, HEAD)
    assert result.verdicts["gemini"] == "BLOCK"
    assert result.verdicts["replit"] == "PASS"
    assert result.verdicts["cursor"] == "PASS"
    assert result.verdicts["ditto"] == "PASS"
    assert result.conclusion == "failure"


def test_nested_ditto_marker_inside_a_comment_does_not_count():
    body = (
        "<!--\n"
        f"<!-- ditto-review-verdict:v1:APPROVE:{HEAD} -->\n"
        "-->\n"
    )
    result = RC.evaluate(
        [review(login="ditto-code[bot]", state="COMMENTED", body=body)],
        HEAD,
    )
    assert "ditto" not in result.verdicts


def test_real_pr_1621_and_1628_reviews_match_their_structured_lines():
    """Bodies that contain a structured PASS parse PASS. Prose-only stays pending."""
    payload = json.loads(
        (REPO / "tests" / "fixtures" / "review_complete_pr_shapes.json").read_text(
            encoding="utf-8"
        )
    )
    seen = set()
    for row in payload:
        seen.add(row["commit_id"][:8])
        result = RC.evaluate(
            [
                review(
                    body=row["body"],
                    commit_id=row["commit_id"],
                    state=row["state"],
                    id=row["id"],
                    submitted_at=row["submitted_at"],
                )
            ],
            row["commit_id"],
        )
        expected = row["expected_cursor"]
        if expected is None:
            assert "cursor" not in result.verdicts, row["commit_id"]
            assert result.conclusion != "success", row["commit_id"]
        else:
            assert result.verdicts.get("cursor") == expected, row["commit_id"]
    assert seen == {
        "56738cd4",
        "91e2dbc8",
        "a6d2aef4",
        "b1faec4a",
        "284b28aa",
        "63ed9c2a",
    }


def test_github_fetch_timeout_and_bad_json_are_runtime_errors(monkeypatch):
    def timed_out(*_args, **kwargs):
        assert kwargs.get("timeout") == 60
        raise RC.subprocess.TimeoutExpired(cmd=["gh"], timeout=60)

    monkeypatch.setattr(RC.subprocess, "run", timed_out)
    try:
        RC.github_fetch("repos/o/r/pulls/1")
    except RuntimeError:
        pass
    else:
        raise AssertionError("timeout should be RuntimeError")

    class Proc:
        returncode = 0
        stdout = "not-json"
        stderr = ""

    monkeypatch.setattr(RC.subprocess, "run", lambda *_a, **_k: Proc())
    try:
        RC.github_fetch("repos/o/r/pulls/1")
    except RuntimeError:
        pass
    else:
        raise AssertionError("invalid JSON should be RuntimeError")


def test_round10_edited_role_keeps_its_own_timestamp():
    """An edited PASS stays at created_at. Only that role's BLOCK moves to the edit."""
    items = [
        comment(
            f"REPLIT: PASS @ {HEAD}\nGEMINI: BLOCK @ {HEAD}",
            id=1,
            created_at="2026-12-01T00:00:00Z",
            updated_at="2026-12-03T00:00:00Z",
        ),
        comment(
            f"REPLIT: BLOCK @ {HEAD}",
            id=2,
            created_at="2026-12-02T00:00:00Z",
            updated_at="2026-12-02T00:00:00Z",
        ),
        comment(
            f"GEMINI: PASS @ {HEAD}",
            id=4,
            created_at="2026-12-04T00:00:00Z",
            updated_at="2026-12-04T00:00:00Z",
        ),
        review(body=f"VERDICT: PASS @ {HEAD}", id=5, state="COMMENTED"),
        review(
            login="ditto-code[bot]",
            state="APPROVED",
            body=f"<!-- ditto-review-verdict:v1:APPROVE:{HEAD} -->",
            id=6,
        ),
    ]
    result = RC.evaluate(items, HEAD)
    assert result.verdicts["replit"] == "BLOCK"
    assert result.verdicts["gemini"] == "PASS"
    assert result.verdicts["cursor"] == "PASS"
    assert result.verdicts["ditto"] == "PASS"
    assert result.conclusion == "failure"


def test_round10_cursor_veto_parenthetical_and_phrase():
    """A veto inside a parenthetical or the verdict's own paragraph blocks."""
    blocking = (
        f"VERDICT: PASS @ {HEAD} (BLOCK)\n",
        f"VERDICT: PASS (DO NOT MERGE) @ {HEAD}\n",
        f"**Verdict: PASS.** Do not merge.\n\nVERDICT: PASS @ {HEAD}\n",
        f"VERDICT: PASS. DO NOT MERGE\nVERDICT: PASS @ {HEAD}\n",
        f"VERDICT: PASS (don't merge) @ {HEAD}\n",
        f"VERDICT: PASS (not ready) @ {HEAD}\n",
    )
    for body in blocking:
        result = _cursor_among_passes(body)
        assert result.verdicts["cursor"] == "BLOCK", body
        assert result.conclusion == "failure", body
    kept = (
        f"## Verdict: PASS (non-blocking) @ `{HEAD}`\n",
        f"VERDICT: PASS @ {HEAD}\n",
        f"`VERDICT: PASS @ {HEAD}`\n",
        f"- **Verdict:** `PASS` at head `{HEAD}`.\n",
        f"**Verdict:** PASS @ `{HEAD}`\n",
        "Verdict: PASS. No BLOCK findings.\n" + f"VERDICT: PASS @ {HEAD}\n",
        "Verdict: PASS. Not a fail.\n" + f"VERDICT: PASS @ {HEAD}\n",
        "**Verdict: PASS.** Previously BLOCK, now fixed\n" + f"VERDICT: PASS @ {HEAD}\n",
        "**Verdict:** `PASS` (merge gate: prior BLOCK was pinned to `"
        + OLD[:8]
        + "`; tip `"
        + HEAD[:8]
        + "` addresses it.)\n"
        + f"VERDICT: PASS @ {HEAD}\n",
    )
    for body in kept:
        result = _cursor_among_passes(body)
        assert result.verdicts["cursor"] == "PASS", body
        assert result.conclusion == "success", body
    cited = _cursor_among_passes(
        f"VERDICT: BLOCK (regression from @{OLD[:7]})\n"
    )
    assert cited.verdicts["cursor"] == "BLOCK"


def test_round10_owner_block_colon_and_short_pass():
    """BLOCK: is a block. A counting PASS with no SHA or a short prefix fails closed."""
    colon = _owner_among_passes(
        f"REPLIT: PASS @ {HEAD}\nREPLIT: BLOCK: regression from @{OLD[:7]}\n"
    )
    assert colon.verdicts["replit"] == "BLOCK"
    assert colon.conclusion == "failure"
    gemini = RC.evaluate(
        passes()[:1]
        + [
            comment(
                f"GEMINI: PASS @ {HEAD}\nGEMINI: BLOCK: see P1\n",
                id=2,
            )
        ]
        + passes()[2:],
        HEAD,
    )
    assert gemini.verdicts["gemini"] == "BLOCK"
    assert gemini.verdicts["replit"] == "PASS"
    assert gemini.conclusion == "failure"

    head_at = "2026-12-02T00:00:00Z"
    bare = RC.evaluate(
        [
            comment(
                "REPLIT: PASS",
                id=1,
                created_at="2026-12-03T00:00:00Z",
                updated_at="2026-12-03T00:00:00Z",
            )
        ],
        HEAD,
        head_committed_at=head_at,
    )
    assert bare.conclusion == "failure"
    assert bare.verdicts["replit"] == "BLOCK"
    assert "unparseable" in bare.title

    early = comment(
        "REPLIT: PASS",
        id=9,
        created_at="2026-12-01T00:00:00Z",
        updated_at="2026-12-01T00:00:00Z",
    )
    kept = RC.evaluate(passes() + [early], HEAD, head_committed_at=head_at)
    assert kept.conclusion == "success"
    assert kept.verdicts["replit"] == "PASS"
    assert "unparseable" not in kept.title

    other = comment(
        f"REPLIT: PASS @ {OLD[:7]}",
        id=9,
        created_at="2026-12-03T00:00:00Z",
        updated_at="2026-12-03T00:00:00Z",
    )
    ignored = RC.evaluate(passes() + [other], HEAD, head_committed_at=head_at)
    assert ignored.conclusion == "success"
    assert ignored.verdicts["replit"] == "PASS"


def test_round10_inline_html_hides_a_pass_and_not_a_distant_details():
    """html_inline or an adjacent html_block makes a PASS unparseable. A BLOCK stays."""
    hidden = (
        f"VERDICT: PASS <!--\nVERDICT: BLOCK\n--> @ {HEAD}",
        f"<del>VERDICT: PASS @ {HEAD}</del>",
        f"<details><summary>Hidden</summary>\n\nVERDICT: PASS @ {HEAD}\n</details>",
    )
    for body in hidden:
        result = _cursor_among_passes(body)
        assert result.verdicts.get("cursor") != "PASS", body
        assert result.conclusion == "failure", body
    owner = _owner_among_passes(f"REPLIT: PASS @ {HEAD} <!-- hidden -->")
    assert owner.verdicts.get("replit") != "PASS"
    assert owner.conclusion == "failure"
    distant = _cursor_among_passes(
        f"VERDICT: PASS @ {HEAD}\n\nNotes.\n\n"
        "<details><summary>n</summary>\n\nx\n</details>\n"
    )
    assert distant.verdicts["cursor"] == "PASS"
    assert distant.conclusion == "success"
    ditto = RC.evaluate(
        [
            review(
                login="ditto-code[bot]",
                state="COMMENTED",
                body=f"<!-- ditto-review-verdict:v1:APPROVE:{HEAD} -->\n",
            )
        ],
        HEAD,
    )
    assert ditto.verdicts["ditto"] == "PASS"


def test_round10_multi_role_pass_lines_must_be_consecutive():
    """Prose between roles stops a later PASS. A later BLOCK still blocks."""
    split = RC.evaluate(
        [
            comment(f"REPLIT: PASS @ {HEAD}\n\nsome prose\nGEMINI: PASS @ {HEAD}"),
            review(body=f"VERDICT: PASS @ {HEAD}", id=3, state="COMMENTED"),
            review(
                login="ditto-code[bot]",
                state="APPROVED",
                body=f"<!-- ditto-review-verdict:v1:APPROVE:{HEAD} -->",
                id=4,
            ),
        ],
        HEAD,
    )
    assert split.verdicts["replit"] == "PASS"
    assert split.verdicts.get("gemini") != "PASS"
    assert "gemini" not in split.verdicts
    assert split.conclusion == "failure"
    blocked = RC.evaluate(
        [
            comment(f"REPLIT: PASS @ {HEAD}\n\nsome prose\nGEMINI: BLOCK @ {HEAD}"),
            review(body=f"VERDICT: PASS @ {HEAD}", id=3, state="COMMENTED"),
            review(
                login="ditto-code[bot]",
                state="APPROVED",
                body=f"<!-- ditto-review-verdict:v1:APPROVE:{HEAD} -->",
                id=4,
            ),
        ],
        HEAD,
    )
    assert blocked.verdicts["replit"] == "PASS"
    assert blocked.verdicts["gemini"] == "BLOCK"
    assert blocked.conclusion == "failure"


def test_round11_html_span_hides_pass_and_keeps_wrapped_block():
    """PASS counts only outside HTML. BLOCK counts inside tags and comments."""
    hidden_pass = (
        f"<details><summary>hidden</summary>\n\n- VERDICT: PASS @ {HEAD}\n\n</details>",
        f"<details><summary>hidden</summary>\n\n1. VERDICT: PASS @ {HEAD}\n\n</details>",
        (
            "<details><summary>hidden</summary>\n\n"
            f"filler\n\nVERDICT: PASS @ {HEAD}\n\nmore\n\n</details>"
        ),
        f"<div hidden>VERDICT: PASS @ {HEAD}</div>",
        f"<details>\n\nVERDICT: PASS @ {HEAD}",
    )
    for body in hidden_pass:
        result = _cursor_among_passes(body)
        assert result.verdicts.get("cursor") != "PASS", body
        assert result.conclusion == "failure", body
    hidden_owner = (
        f"<details><summary>hidden</summary>\n\n- REPLIT: PASS @ {HEAD}\n\n</details>",
        f"<details><summary>hidden</summary>\n\n1. REPLIT: PASS @ {HEAD}\n\n</details>",
        (
            "<details><summary>hidden</summary>\n\n"
            f"filler\n\nREPLIT: PASS @ {HEAD}\n\nmore\n\n</details>"
        ),
    )
    for body in hidden_owner:
        result = _owner_among_passes(body)
        assert result.verdicts.get("replit") != "PASS", body
        assert result.conclusion == "failure", body

    later = passes()
    later.append(
        comment(
            f"<div>REPLIT: BLOCK @ {HEAD}</div>",
            id=9,
            created_at="2026-12-02T00:00:00Z",
        )
    )
    wrapped_owner = RC.evaluate(later, HEAD)
    assert wrapped_owner.verdicts["replit"] == "BLOCK"
    assert wrapped_owner.conclusion == "failure"

    same_cursor = _cursor_among_passes(
        f"VERDICT: PASS @ {HEAD}\n\n<div>VERDICT: BLOCK @ {HEAD}</div>\n"
    )
    assert same_cursor.verdicts["cursor"] == "BLOCK"
    comment_block = _cursor_among_passes(f"<!--\nVERDICT: BLOCK @ {HEAD}\n-->")
    assert comment_block.verdicts["cursor"] == "BLOCK"
    one_block = _cursor_among_passes(
        f"<details><summary>d</summary>\nVERDICT: BLOCK @ {HEAD}\n</details>"
    )
    assert one_block.verdicts["cursor"] == "BLOCK"
    div_block = _cursor_among_passes(f"<div>\nVERDICT: BLOCK @ {HEAD}\n</div>")
    assert div_block.verdicts["cursor"] == "BLOCK"
    paragraph_block = _owner_among_passes(f"<p>REPLIT: BLOCK @ {HEAD}</p>")
    assert paragraph_block.verdicts["replit"] == "BLOCK"

    still = (
        f"## Verdict: PASS (non-blocking) @ `{HEAD}`\n",
        (
            f"- **Verdict:** `PASS` at head `{HEAD}`.\n"
            f"`VERDICT: PASS @ {HEAD}`\n"
        ),
        (
            f"VERDICT: PASS @ {HEAD}\n\n"
            "<details><summary>evidence</summary>\n\nlog\n\n</details>\n"
        ),
    )
    for body in still:
        result = _cursor_among_passes(body)
        assert result.verdicts["cursor"] == "PASS", body
        assert result.conclusion == "success", body


def test_round11_only_non_blocking_parenthetical_is_a_pass():
    """A SHA-bound PASS accepts only (non-blocking). Any other paren blocks."""
    blocked = (
        f"VERDICT: PASS (BLOCK: P1 open) @ {HEAD}",
        f"VERDICT: PASS @ {HEAD} (FAIL: needs work)",
        f"VERDICT: PASS (blocked by P1) @ {HEAD}",
        f"VERDICT: PASS (needs changes) @ {HEAD}",
        f"VERDICT: PASS (not ready for merge) @ {HEAD}",
        f"VERDICT: PASS (BLOCK: P1) at head {HEAD}",
    )
    for body in blocked:
        result = _cursor_among_passes(body)
        assert result.verdicts["cursor"] == "BLOCK", body
        assert result.conclusion == "failure", body
    kept = _cursor_among_passes(f"## Verdict: PASS (non-blocking) @ `{HEAD}`")
    assert kept.verdicts["cursor"] == "PASS"
    assert kept.conclusion == "success"
    block_word = _cursor_among_passes(
        f"VERDICT: BLOCK (regression from @{OLD[:7]}) @ {HEAD}"
    )
    assert block_word.verdicts["cursor"] == "BLOCK"


def test_round11_prose_veto_is_review_wide():
    """The four merge-refusal phrases block anywhere in the Cursor review."""
    same = _cursor_among_passes(f"VERDICT: PASS @ {HEAD}\nNot ready for merge.")
    assert same.verdicts["cursor"] == "BLOCK"
    earlier = _cursor_among_passes(
        f"Do not merge, P1 open.\n\nVERDICT: PASS @ {HEAD}\n"
    )
    assert earlier.verdicts["cursor"] == "BLOCK"
    bare = _cursor_among_passes(
        f"Previously BLOCK, now fixed.\n\nVERDICT: PASS @ {HEAD}\n"
    )
    assert bare.verdicts["cursor"] == "PASS"
    assert bare.conclusion == "success"


def test_round11_owner_at_mention_is_not_a_sha_slot():
    """An @ inside a parenthetical is not the SHA slot, so the PASS does not bind."""
    items = [
        comment(f"REPLIT: PASS @ {HEAD}", id=1),
        comment(
            "REPLIT: PASS (see @alice)",
            id=9,
            created_at="2026-12-03T00:00:00Z",
            updated_at="2026-12-03T00:00:00Z",
        ),
        review(body=f"VERDICT: PASS @ {HEAD}", id=3, state="COMMENTED"),
        review(
            login="ditto-code[bot]",
            state="APPROVED",
            body=f"<!-- ditto-review-verdict:v1:APPROVE:{HEAD} -->",
            id=4,
        ),
    ]
    result = RC.evaluate(items, HEAD, head_committed_at="2026-12-02T00:00:00Z")
    assert result.verdicts["replit"] == "BLOCK"
    assert "unparseable" in result.title
    assert result.conclusion == "failure"
