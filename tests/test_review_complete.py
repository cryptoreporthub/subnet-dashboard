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
    if "GEMINI" in body.upper():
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
    blocked = RC.evaluate([older], HEAD, head_committed_at=HEAD_AT)
    assert blocked.verdicts["replit"] == "BLOCK"
    chatter = comment(
        "REPLIT: looks fine",
        id=51,
        created_at="2026-11-01T00:00:00Z",
    )
    result = RC.evaluate(passes() + [chatter], HEAD, head_committed_at=HEAD_AT)
    assert result.conclusion == "success"
    assert result.unparseable == ()


def test_pre_head_strict_pass_does_not_become_fresh_by_editing_the_sha():
    swapped = comment(
        f"REPLIT: PASS @ {HEAD}",
        created_at="2026-11-01T00:00:00Z",
        updated_at="2026-12-09T00:00:00Z",
    )
    result = RC.evaluate([swapped], HEAD, head_committed_at=HEAD_AT)
    assert result.verdicts.get("replit") != "PASS"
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


def test_owner_fail_closed_shapes_block():
    em = "REPLIT: BLOCK\N{EM DASH}regression from @" + HEAD[:7]
    bodies = [
        f"- REPLIT: PASS @ {HEAD}",
        f"REPLIT: PASS @ {HEAD[:7]}",
        f"thanks\n\nREPLIT: PASS @ {HEAD}",
        "REPLIT: CHANGES REQUESTED (from @54ef289)",
        "REPLIT: APPROVED",
        "REPLIT: PASS (see @alice)",
        f"REPLIT: CHANGES REQUESTED @ {HEAD}",
        "**REPLIT:** PASS @ " + HEAD,
        "  REPLIT: PASS @ " + HEAD,
        em,
    ]
    for body in bodies:
        result = RC.evaluate([comment(body)], HEAD, head_committed_at=HEAD_AT)
        assert result.verdicts.get("replit") == "BLOCK", body
        assert result.unparseable, body
        assert result.conclusion == "failure"


def test_same_comment_pass_loses_to_em_dash_block():
    body = (
        f"REPLIT: PASS @ {HEAD}\nREPLIT: BLOCK\N{EM DASH}regression from @{HEAD[:7]}\n"
    )
    result = RC.evaluate([comment(body)], HEAD, head_committed_at=HEAD_AT)
    assert result.verdicts["replit"] == "BLOCK"
    assert result.unparseable


def test_newer_owner_malformed_line_blocks_a_pass():
    first = comment(f"REPLIT: PASS @ {HEAD}", id=1, created_at="2026-12-02T00:00:00Z")
    second = comment(
        "REPLIT: BLOCK\N{EM DASH}regression from @" + HEAD[:7],
        id=2,
        created_at="2026-12-03T00:00:00Z",
    )
    third = comment(
        "REPLIT: CHANGES REQUESTED (from @54ef289)",
        id=3,
        created_at="2026-12-04T00:00:00Z",
    )
    blocked = RC.evaluate([first, second], HEAD, head_committed_at=HEAD_AT)
    assert blocked.verdicts["replit"] == "BLOCK"
    again = RC.evaluate([first, third], HEAD, head_committed_at=HEAD_AT)
    assert again.verdicts["replit"] == "BLOCK"
    assert again.unparseable


def test_blank_line_ends_the_owner_leading_block():
    body = f"REPLIT: PASS @ {HEAD}\n\nGEMINI: PASS @ {HEAD}\n"
    result = RC.evaluate([comment(body)], HEAD, head_committed_at=HEAD_AT)
    assert result.verdicts["replit"] == "PASS"
    assert result.verdicts["gemini"] == "BLOCK"
    assert result.unparseable


def test_html_comment_hides_a_pass():
    cursor = RC.evaluate(
        [review(body=f"<!--\nVERDICT: PASS @ {HEAD}\n-->\n")],
        HEAD,
    )
    assert cursor.verdicts.get("cursor") != "PASS"
    assert "cursor" not in cursor.verdicts
    owner = RC.evaluate(
        [comment(f"<!--\nREPLIT: PASS @ {HEAD}\n-->\n")],
        HEAD,
        head_committed_at=HEAD_AT,
    )
    assert owner.verdicts.get("replit") != "PASS"


def test_owner_veto_flips_only_the_passing_role():
    body = f"REPLIT: PASS @ {HEAD}\n\nDo not merge this yet.\n"
    result = RC.evaluate([comment(body)], HEAD, head_committed_at=HEAD_AT)
    assert result.verdicts["replit"] == "BLOCK"
    assert "gemini" not in result.verdicts
    quoted = f"GEMINI: PASS @ {HEAD}\n> do not merge\n"
    kept = RC.evaluate([comment(quoted)], HEAD, head_committed_at=HEAD_AT)
    assert kept.verdicts["gemini"] == "PASS"
    closed = RC.evaluate(
        [comment(f"REPLIT: PASS @ {HEAD}\n\n```\ndo not merge\n```\n")],
        HEAD,
        head_committed_at=HEAD_AT,
    )
    assert closed.verdicts["replit"] == "PASS"


def test_edited_multirole_comment_keeps_each_roles_stamp():
    edited = comment(
        f"REPLIT: PASS @ {HEAD}\nGEMINI: PASS @ {HEAD}\nGEMINI: BLOCK @ {HEAD}\n",
        id=1,
        created_at="2026-12-02T00:00:00Z",
        updated_at="2026-12-04T00:00:00Z",
    )
    newer_replit_block = comment(
        f"REPLIT: BLOCK @ {HEAD}",
        id=2,
        created_at="2026-12-03T00:00:00Z",
    )
    result = RC.evaluate([edited, newer_replit_block], HEAD, head_committed_at=HEAD_AT)
    assert result.verdicts["replit"] == "BLOCK"
    assert result.verdicts["gemini"] == "BLOCK"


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
    assert result.verdicts["cursor"] == "PASS"
    assert result.shadow["cursor"]["fallback_pass"] is True
    assert result.shadow["cursor"]["pending_no_strict_line"] is True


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
        "VER\u200bDICT: PASS @ " + HEAD,
    ]
    for body in bodies:
        result = RC.evaluate([review(body=body)], HEAD)
        assert result.verdicts.get("cursor") != "PASS", body
        assert result.conclusion != "success"


def test_cursor_block_lines_and_unclosed_fences():
    unclosed = f"VERDICT: PASS @ {HEAD}\n\n```\nVERDICT: BLOCK @ {HEAD}\n"
    result = RC.evaluate([review(body=unclosed)], HEAD)
    assert result.verdicts["cursor"] == "BLOCK"
    separator = (
        f"VERDICT: PASS @ {HEAD}\n\nx\N{LINE SEPARATOR}y\n\n```\nfiller\n```\n\n```\n"
        f"VERDICT: BLOCK @ {HEAD}\n"
    )
    assert RC.evaluate([review(body=separator)], HEAD).verdicts["cursor"] == "BLOCK"
    changes = f"VERDICT: PASS @ {HEAD}\n\nVERDICT: CHANGES REQUESTED"
    assert RC.evaluate([review(body=changes)], HEAD).verdicts["cursor"] == "BLOCK"
    state = review(state="CHANGES_REQUESTED", body=f"VERDICT: PASS @ {HEAD}")
    assert RC.evaluate([state], HEAD).verdicts["cursor"] == "BLOCK"
    backticked = review(body=f"`VERDICT: CHANGES REQUESTED @ {HEAD}`\n")
    assert RC.evaluate([backticked], HEAD).verdicts["cursor"] == "BLOCK"


def test_cursor_veto_blocks_and_quotes_or_closed_fences_do_not():
    soft = f"VERDICT: PASS @ {HEAD}\nDo not\nmerge yet.\n"
    assert RC.evaluate([review(body=soft)], HEAD).verdicts["cursor"] == "BLOCK"
    html = f"VERDICT: PASS @ {HEAD}\n<p>Do not merge.</p>\n"
    assert RC.evaluate([review(body=html)], HEAD).verdicts["cursor"] == "BLOCK"
    ready = f"VERDICT: PASS @ {HEAD}\nnot ready for merge\n"
    assert RC.evaluate([review(body=ready)], HEAD).verdicts["cursor"] == "BLOCK"
    quoted = f"VERDICT: PASS @ {HEAD}\n> do not merge\n"
    assert RC.evaluate([review(body=quoted)], HEAD).verdicts["cursor"] == "PASS"
    fenced = f"VERDICT: PASS @ {HEAD}\n\n```\ndo not merge\n```\n"
    assert RC.evaluate([review(body=fenced)], HEAD).verdicts["cursor"] == "PASS"
    phrase = f"VERDICT: PASS @ {HEAD}\nNo BLOCK findings.\n"
    assert RC.evaluate([review(body=phrase)], HEAD).verdicts["cursor"] == "PASS"


def test_newer_no_verdict_review_clears_pass_and_keeps_block():
    blocked = review(
        body=f"VERDICT: BLOCK @ {HEAD}",
        id=1,
        submitted_at="2026-12-02T00:00:00Z",
    )
    chatter = review(
        body="Following up, no new verdict.", id=2, submitted_at="2026-12-03T00:00:00Z"
    )
    kept = RC.evaluate([blocked, chatter], HEAD)
    assert kept.verdicts["cursor"] == "BLOCK"
    passed = review(
        body=f"VERDICT: PASS @ {HEAD}",
        id=3,
        submitted_at="2026-12-02T00:00:00Z",
    )
    cleared = RC.evaluate([passed, chatter], HEAD)
    assert "cursor" not in cleared.verdicts
    assert "newest review has no verdict" in cleared.title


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
    assert at_sha.verdicts["replit"] == "BLOCK"
    assert at_sha.unparseable
    later = RC.evaluate(
        [recorded],
        FIXTURES["heads"]["1605"],
        head_committed_at="2026-12-01T00:00:00Z",
    )
    assert "replit" not in later.verdicts


def test_loose_1671_lines_fail_that_sha_and_do_not_wedge_the_final_head():
    first = FIXTURES["comments"]["7362644459"]
    second = FIXTURES["comments"]["7362914041"]
    approved = FIXTURES["comments"]["7370425689"]
    old = "53f718153d788c4c9c504716adacea81cc179fbf"
    final_head = FIXTURES["heads"]["1671"]
    at_old = RC.evaluate([first, second], old, head_committed_at="2026-12-02T23:00:00Z")
    assert at_old.verdicts.get("replit") == "BLOCK"
    assert at_old.unparseable
    at_approved = RC.evaluate(
        [approved], final_head, head_committed_at="2026-12-03T06:00:00Z"
    )
    assert at_approved.verdicts.get("replit") == "BLOCK"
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


def test_other_login_and_bot_issue_comment_do_not_count():
    human = comment(f"VERDICT: PASS @ {HEAD}", login="someone")
    assert RC.evaluate(passes()[:2] + [human], HEAD).verdicts.get("cursor") != "PASS"
    issue = {
        "id": 9,
        "user": {"login": "cursor[bot]"},
        "body": f"VERDICT: PASS @ {HEAD}",
        "created_at": WHEN,
        "updated_at": WHEN,
    }
    assert "cursor" not in RC.evaluate([issue], HEAD).verdicts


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
    """6164935956: prose after the machine line is not a fallback."""
    live = FIXTURES["reviews"]["6164935956"]
    assert live["body"].splitlines()[0].startswith("<!-- CURSOR_AUTOMATION_ID:")
    result = RC.evaluate([live], live["commit_id"])
    assert result.verdicts.get("cursor") != "PASS"
    assert result.shadow["cursor"]["fallback_pass"] is False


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
        elif label == "UNPARSEABLE":
            assert verdict == "BLOCK", raw
            assert result.unparseable, raw
        elif label == "FALLBACK":
            assert verdict == "PASS", raw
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
    assert "pending_no_strict_line=1" in text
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


def test_cursor_block_in_disguise_beats_a_header_pass():
    old = "c" * 40
    tails = [
        f"1. VERDICT: BLOCK @ {HEAD}",
        f"- VERDICT: BLOCK @ {HEAD}",
        "**VERDICT: CHANGES REQUESTED**",
        f"**VERDICT:** BLOCK @ {HEAD}",
        f"## VERDICT: BLOCK @ {HEAD}",
        f"    VERDICT: BLOCK @ {HEAD}",
        f"<p>VERDICT: BLOCK @ {HEAD}</p>",
        f"<div>VERDICT: BLOCK @ {HEAD}</div>",
        "VERDICT: BLOCK\N{EM DASH}regression",
        "VERDICT: BLOCK-regression",
        f"VERDICT: BLOCK: regression from {old}",
        f"VERDICT: CHANGES REQUESTED (see {old})",
        f"VERDICT: BLOCK @ {old}",
    ]
    for tail in tails:
        body = f"VERDICT: PASS @ {HEAD}\n{tail}\n"
        result = RC.evaluate([review(body=body)], HEAD)
        assert result.verdicts["cursor"] == "BLOCK", tail
    quoted = f"VERDICT: PASS @ {HEAD}\n> VERDICT: BLOCK @ {HEAD}\n"
    assert RC.evaluate([review(body=quoted)], HEAD).verdicts["cursor"] == "PASS"
    fenced = f"VERDICT: PASS @ {HEAD}\n\n```\nVERDICT: BLOCK @ {HEAD}\n```\n"
    assert RC.evaluate([review(body=fenced)], HEAD).verdicts["cursor"] == "PASS"


def test_owner_block_in_disguise_beats_a_pass():
    old = "c" * 40
    tails = [
        f"<p>REPLIT: BLOCK @ {HEAD}</p>",
        "REPLIT: BLOCK-regression from @54ef289",
        f"REPLIT: BLOCK: regression from {old}",
        f"REPLIT: BLOCK\N{EM DASH}regression from @{old}",
        f"REPLIT: CHANGES REQUESTED (see {old})",
        f"REPLIT: BLOCK @ {old}",
    ]
    for tail in tails:
        body = f"REPLIT: PASS @ {HEAD}\n{tail}\n"
        result = RC.evaluate([comment(body)], HEAD, head_committed_at=HEAD_AT)
        assert result.verdicts["replit"] == "BLOCK", tail


def test_owner_preamble_makes_a_later_pass_unparseable():
    bodies = [
        f"<details><summary>Hidden</summary>\nREPLIT: PASS @ {HEAD}\n</details>",
        f"<div hidden>\nREPLIT: PASS @ {HEAD}\n</div>",
        f"Prose summary.\nREPLIT: PASS @ {HEAD}",
    ]
    for body in bodies:
        result = RC.evaluate([comment(body)], HEAD, head_committed_at=HEAD_AT)
        assert result.verdicts["replit"] == "BLOCK", body
        assert result.unparseable, body
    both = f"REPLIT: PASS @ {HEAD}\nSome prose\nGEMINI: PASS @ {HEAD}\n"
    mixed = RC.evaluate([comment(both)], HEAD, head_committed_at=HEAD_AT)
    assert mixed.verdicts["replit"] == "PASS"
    assert mixed.verdicts["gemini"] == "BLOCK"
    assert mixed.unparseable


def test_block_word_survives_each_decoration():
    cursor_base = f"VERDICT: BLOCK @ {HEAD}"
    owner_base = f"REPLIT: BLOCK @ {HEAD}"
    wraps = [
        lambda text: "    " + text,
        lambda text: "- " + text,
        lambda text: "1. " + text,
        lambda text: "## " + text,
        lambda text: f"**{text}**",
        lambda text: f"_{text}_",
        lambda text: f"`{text}`",
        lambda text: f"<p>{text}</p>",
        lambda text: text.lower(),
        lambda text: (
            "VERDICT: BLOCK" if text.startswith("VERDICT") else "REPLIT: BLOCK"
        ),
        lambda text: text.replace(HEAD, HEAD[:7]),
        lambda text: text.replace(f"@ {HEAD}", f"regression from {OLD}"),
        lambda text: f"  - <p>**{text.lower()}**</p>",
    ]
    for base, kind in ((cursor_base, "cursor"), (owner_base, "owner")):
        for wrap in wraps:
            line = wrap(base)
            if kind == "cursor":
                body = f"VERDICT: PASS @ {HEAD}\n{line}\n"
                result = RC.evaluate([review(body=body)], HEAD)
                assert result.verdicts["cursor"] == "BLOCK", line
            else:
                body = f"REPLIT: PASS @ {HEAD}\n{line}\n"
                result = RC.evaluate([comment(body)], HEAD, head_committed_at=HEAD_AT)
                assert result.verdicts["replit"] == "BLOCK", line


def test_loose_owner_block_word_and_a_non_word():
    opening = f"REPLIT: PASS @ {HEAD}\n"
    for extra in ("Replit: BLOCK \N{EM DASH} x", "**replit:** block"):
        result = RC.evaluate(
            [comment(opening + extra)], HEAD, head_committed_at=HEAD_AT
        )
        assert result.verdicts["replit"] == "BLOCK", extra
    kept = RC.evaluate(
        [comment(opening + "Replit: blocked on X")],
        HEAD,
        head_committed_at=HEAD_AT,
    )
    assert kept.verdicts["replit"] == "PASS"


def test_fallback_rejects_a_mid_review_example():
    body = (
        "Example from the prior report:\n\n"
        f"`VERDICT: PASS @ {HEAD}`\n\n"
        "The rest of the review is prose.\n"
    )
    result = RC.evaluate([review(body=body)], HEAD)
    assert result.verdicts.get("cursor") != "PASS"
    assert result.shadow["cursor"]["fallback_pass"] is False


def test_fallback_accepts_the_machine_line_above_the_footer():
    body = (
        "<!-- CURSOR_AUTOMATION_ID: abc -->\n"
        "Prose summary.\n\n"
        f"`VERDICT: PASS @ {HEAD}`\n"
        '<div><a href="https://cursor.com/agents/x">x</a></div>\n'
        "<sub>Sent by Cursor Automation</sub>\n"
    )
    result = RC.evaluate([review(body=body)], HEAD)
    assert result.verdicts["cursor"] == "PASS"
    assert result.shadow["cursor"]["fallback_pass"] is True


def test_lowercase_replit_verdict_sentence_is_pending():
    result = RC.evaluate(
        [comment("Replit: Verdict: PASS at 9a04a892")],
        HEAD,
        head_committed_at=HEAD_AT,
    )
    assert "replit" not in result.verdicts
    assert result.unparseable == ()
