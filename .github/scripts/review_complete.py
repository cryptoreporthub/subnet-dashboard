#!/usr/bin/env python3
"""Read-only review-complete evaluator.

`evaluate` is pure. The CLI only reads GitHub and prints a dry-run table.
Check-run writes belong to a later change.
"""

from __future__ import annotations

import argparse
import enum
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from urllib.parse import quote

ROLES = ("replit", "gemini", "cursor", "ditto")
OWNER_LOGIN = "cryptoreporthub"
CURSOR_LOGIN = "cursor[bot]"
DITTO_LOGIN = "ditto-code[bot]"
OWNER_APP_ALLOWLIST = frozenset({"antigravity-for-github"})

_HEX = "0123456789abcdef"
_FENCE = "```"
_STALE = re.compile(r"\A\s*<details>\s*<summary>Stale comment</summary>", re.DOTALL)
_ROLE_LINE = re.compile(r"(?i)^(REPLIT|GEMINI)\s*:\s*(.*)$")
_VERDICT_PREFIX = re.compile(r"(?i)^verdict\s*:\s*")
_SHA = re.compile(r"(?<![0-9a-fA-F])([0-9a-fA-F]{7,40})(?![0-9a-fA-F])")
_AT_TOKEN = re.compile(r"@\s*([^\s]+)")
_CURSOR_LINE = re.compile(r"(?i)^VERDICT\s*:\s*(.*)$")
_EVIDENCE_PREFIX = re.compile(r"(?i)^verdict evidence line:\s*")
_DITTO_MARKER = re.compile(
    r"^<!--\s*ditto-review-verdict:v1:([A-Za-z_]+):([0-9a-fA-F]{7,40})\s*-->$"
)
# After the verdict word, a Cursor line may carry an optional parenthetical,
# an optional @ SHA, and a trailing period. A sentence after that is not a line.
_CURSOR_TAIL = re.compile(
    r"^(?:\s*\([^)]*\))?\s*(?:@\s*(?P<sha>[0-9a-fA-F]{7,40})(?![0-9a-fA-F]))?\s*\.?\s*(?:\([^)]*\))?\s*\.?\s*$"
)


class Verdict(enum.Enum):
    PASS = "PASS"
    PASS_WITH_NITS = "PASS-WITH-NITS"
    BLOCK = "BLOCK"


# Historical Replit/Gemini words, longest first. The pinned line is
# PASS | PASS-WITH-NITS | BLOCK. The other rows are words already posted
# on this repo. CHECK STATUS CORRECTION and other prose are not in the table,
# so they are not verdicts and cannot override a real one.
_OWNER_WORDS: tuple[tuple[str, Verdict], ...] = (
    ("PASS-WITH-NITS", Verdict.PASS_WITH_NITS),
    ("PASS-WITH-NIT", Verdict.PASS_WITH_NITS),
    ("PASS WITH NITS", Verdict.PASS_WITH_NITS),
    ("PASS WITH NIT", Verdict.PASS_WITH_NITS),
    ("APPROVED WITH NITS", Verdict.PASS_WITH_NITS),
    ("CHANGES REQUESTED", Verdict.BLOCK),
    ("ISSUES FOUND", Verdict.BLOCK),
    ("PASS / ACCEPT", Verdict.PASS),
    ("APPROVED", Verdict.PASS),
    ("ACCEPT", Verdict.PASS),
    ("BLOCK", Verdict.BLOCK),
    ("REVISE", Verdict.BLOCK),
    ("MODIFY", Verdict.BLOCK),
    ("PASS", Verdict.PASS),
    ("FAIL", Verdict.BLOCK),
)

_CURSOR_WORDS: tuple[tuple[str, Verdict], ...] = (
    ("CHANGES REQUESTED", Verdict.BLOCK),
    ("ISSUES FOUND", Verdict.BLOCK),
    ("PASS-WITH-NITS", Verdict.PASS_WITH_NITS),
    ("PASS WITH NITS", Verdict.PASS_WITH_NITS),
    ("PASS", Verdict.PASS),
    ("FAIL", Verdict.BLOCK),
    ("BLOCK", Verdict.BLOCK),
)

_DITTO_ACTIONS = {
    "APPROVE": Verdict.PASS,
    "REQUEST_CHANGES": Verdict.BLOCK,
}


@dataclass(frozen=True)
class Result:
    conclusion: str
    title: str
    summary: str
    verdicts: dict
    unparseable: tuple


def _strip_md(text: str) -> str:
    cleaned = text.strip().replace("**", "").replace("__", "").replace("`", "")
    cleaned = cleaned.strip()
    while cleaned and cleaned[0] in "#*_":
        cleaned = cleaned[1:].strip()
    while cleaned and cleaned[-1] in "*_":
        cleaned = cleaned[:-1].strip()
    return cleaned


def _sha_binds(token: str | None, head: str) -> bool:
    if not token:
        return False
    folded = token.lower()
    if not 7 <= len(folded) <= 40:
        return False
    if any(char not in _HEX for char in folded):
        return False
    return head.lower().startswith(folded)


def _commit_is_head(commit_id: str | None, head: str) -> bool:
    return bool(commit_id) and commit_id.lower() == head.lower()


def _match_word(
    text: str, table: tuple[tuple[str, Verdict], ...]
) -> tuple[Verdict | None, str]:
    rest = _VERDICT_PREFIX.sub("", text.strip(), count=1).strip()
    for phrase, verdict in table:
        if rest[: len(phrase)].upper() != phrase.upper():
            continue
        nxt = rest[len(phrase) : len(phrase) + 1]
        if nxt.isalpha():
            continue
        return verdict, rest[len(phrase) :]
    return None, rest


def _malformed_at_token(rest: str) -> bool:
    for token in _AT_TOKEN.findall(rest):
        token = token.strip("`.,;:)]")
        if re.fullmatch(r"[0-9a-fA-F]{1,6}", token):
            return True
        if re.fullmatch(r"[0-9A-Za-z]{7,}", token) and not re.fullmatch(
            r"[0-9a-fA-F]{7,40}", token
        ):
            return True
    return False


def _visible_lines(body: str) -> list[str]:
    visible: list[str] = []
    fenced = False
    for line in (body or "").splitlines():
        stripped = line.strip()
        if stripped.startswith(_FENCE):
            fenced = not fenced
            continue
        if fenced or stripped.startswith(">"):
            continue
        if stripped:
            visible.append(line)
    return visible


def _first_nonblank(body: str) -> str | None:
    for line in (body or "").splitlines():
        if line.strip():
            return line
    return None


def _parse_owner_line(line: str, head: str) -> tuple:
    """Return ('verdict', role, Verdict, sha), ('unparseable', detail), or ()."""
    matched = _ROLE_LINE.match(_strip_md(line))
    if not matched:
        return ()
    role = matched.group(1).lower()
    verdict, rest = _match_word(matched.group(2), _OWNER_WORDS)
    if verdict is None:
        return ()
    if _malformed_at_token(rest):
        return ("unparseable", f"{role}: malformed sha in {line.strip()[:160]}")
    sha_match = _SHA.search(rest)
    sha = sha_match.group(1) if sha_match else None
    if sha and not _sha_binds(sha, head):
        return ()
    if not sha:
        return ()
    return ("verdict", role, verdict, sha)


def _owner_comment(body: str, head: str) -> tuple:
    """Return (role, Verdict, sha) or None, plus failure tags for this body."""
    first = _first_nonblank(body)
    failures: list[tuple[str, str]] = []
    found = None
    if (
        first
        and not first.strip().startswith(_FENCE)
        and not first.strip().startswith(">")
    ):
        parsed = _parse_owner_line(first, head)
        if parsed and parsed[0] == "unparseable":
            failures.append(("unparseable", parsed[1]))
        elif parsed and parsed[0] == "verdict":
            found = parsed[1:]
    skipped_first = False
    first_norm = _strip_md(first) if first else None
    for line in _visible_lines(body):
        if (
            not skipped_first
            and first_norm is not None
            and _strip_md(line) == first_norm
        ):
            skipped_first = True
            continue
        parsed = _parse_owner_line(line, head)
        # A mapped word that does not bind still proves the line is a verdict
        # attempt. Re-parse without the head filter by checking the role prefix
        # and the word, so an old-SHA line on line 2 still fails.
        if parsed:
            failures.append(
                ("not-first", "verdict line must be the first non-blank line")
            )
            if parsed[0] == "unparseable":
                failures.append(parsed)
            continue
        if _later_owner_attempt(line):
            failures.append(
                ("not-first", "verdict line must be the first non-blank line")
            )
    return found, failures


def _later_owner_attempt(line: str) -> bool:
    matched = _ROLE_LINE.match(_strip_md(line))
    if not matched:
        return False
    verdict, _rest = _match_word(matched.group(2), _OWNER_WORDS)
    return verdict is not None


def _normalize_cursor_line(line: str) -> str | None:
    text = line.strip()
    text = re.sub(r"^[-*]\s+", "", text)
    text = text.lstrip("#").strip()
    text = text.replace("**", "").replace("`", "")
    text = _EVIDENCE_PREFIX.sub("", text).strip()
    if not _CURSOR_LINE.match(text):
        return None
    return text


def _parse_cursor_body(body: str, head: str) -> tuple:
    """Last whole-line verdict wins. Return a tag tuple or ()."""
    chosen = ()
    for line in _visible_lines(body):
        normalized = _normalize_cursor_line(line)
        if normalized is None:
            continue
        rest = _CURSOR_LINE.match(normalized).group(1).strip()
        verdict, after = _match_word(rest, _CURSOR_WORDS)
        tail = _CURSOR_TAIL.match(after.strip())
        if verdict is None or tail is None:
            if re.fullmatch(r"(?i)\S+(\s+@\s+\S+)?\.?", rest) and len(rest) <= 80:
                chosen = ("unparseable", f"cursor: {normalized.strip()[:160]}")
            continue
        sha = tail.group("sha")
        if sha and not _sha_binds(sha, head):
            chosen = ("other-sha",)
            continue
        chosen = ("verdict", verdict, sha)
    return chosen


def _parse_ditto_body(body: str, head: str) -> tuple:
    chosen = ()
    for line in _visible_lines(body):
        text = line.strip()
        if "ditto-review-progress:" in text:
            continue
        matched = _DITTO_MARKER.match(text)
        if matched is None:
            if "ditto-review-verdict:" in text:
                chosen = ("unparseable", f"ditto: {text[:160]}")
            continue
        action = matched.group(1).upper()
        sha = matched.group(2)
        verdict = _DITTO_ACTIONS.get(action)
        if verdict is None:
            chosen = ("unknown",)
            continue
        if not _sha_binds(sha, head):
            chosen = ("other-sha",)
            continue
        chosen = ("verdict", verdict, sha)
    return chosen


def _stamp(item: dict) -> str:
    return item.get("created_at") or item.get("submitted_at") or ""


def _login(item: dict) -> str:
    user = item.get("user") or {}
    return (user.get("login") or "").lower()


def _app_slug(item: dict) -> str | None:
    app = item.get("performed_via_github_app")
    if not isinstance(app, dict):
        return None
    slug = app.get("slug")
    return slug if isinstance(slug, str) else None


def _owner_allowed(item: dict) -> bool:
    slug = _app_slug(item)
    return slug is None or slug in OWNER_APP_ALLOWLIST


def _stale(body: str) -> bool:
    return _STALE.search(body or "") is not None


@dataclass
class _Pick:
    stamp: str
    item_id: int
    verdict: Verdict


def _apply_bot(picks, unparseable, item, head) -> None:
    login = _login(item)
    body = item.get("body") or ""
    state = (item.get("state") or "").upper()
    stamp = _stamp(item)
    item_id = int(item.get("id") or 0)
    role = "cursor" if login == CURSOR_LOGIN else "ditto"
    if login == CURSOR_LOGIN:
        parsed = _parse_cursor_body(body, head)
    else:
        parsed = _parse_ditto_body(body, head)
    if parsed and parsed[0] == "unparseable":
        unparseable.append(parsed[1])
        return
    if parsed and parsed[0] == "verdict":
        verdict = parsed[1]
        if role == "ditto" and (
            state == "CHANGES_REQUESTED" or verdict is Verdict.BLOCK
        ):
            verdict = Verdict.BLOCK
        current = picks.get(role)
        if current is None or (stamp, item_id) >= (current.stamp, current.item_id):
            picks[role] = _Pick(stamp, item_id, verdict)
        return
    if state == "CHANGES_REQUESTED":
        current = picks.get(role)
        if current is None or (stamp, item_id) >= (current.stamp, current.item_id):
            picks[role] = _Pick(stamp, item_id, Verdict.BLOCK)


def evaluate(items: list[dict], head_sha: str) -> Result:
    """Newest head-bound verdict per reviewer. Fail closed on a bad verdict line."""
    head = (head_sha or "").strip()
    picks: dict[str, _Pick] = {}
    unparseable: list[str] = []
    not_first = False

    def consider(role: str, stamp: str, item_id: int, verdict: Verdict) -> None:
        current = picks.get(role)
        if current is None or (stamp, item_id) >= (current.stamp, current.item_id):
            picks[role] = _Pick(stamp, item_id, verdict)

    for item in items or []:
        if (item.get("state") or "").upper() == "DISMISSED":
            continue
        login = _login(item)
        body = item.get("body") or ""
        if login == OWNER_LOGIN:
            if not _owner_allowed(item):
                continue
            found, failures = _owner_comment(body, head)
            for kind, detail in failures:
                if kind == "unparseable":
                    unparseable.append(detail)
                elif kind == "not-first":
                    not_first = True
            if found:
                role, verdict, _sha = found
                consider(role, _stamp(item), int(item.get("id") or 0), verdict)
            continue
        if login not in {CURSOR_LOGIN, DITTO_LOGIN}:
            continue
        if not _commit_is_head(item.get("commit_id"), head) or _stale(body):
            continue
        state = (item.get("state") or "").upper()
        if not body.strip() and state in {"APPROVED", "COMMENTED"}:
            continue
        _apply_bot(picks, unparseable, item, head)
    return _finish(head, picks, unparseable, not_first)


def _finish(
    head: str, picks: dict[str, _Pick], unparseable: list[str], not_first: bool
) -> Result:
    verdicts = {role: pick.verdict.value for role, pick in picks.items()}
    blocking = [
        role
        for role in ROLES
        if picks.get(role) and picks[role].verdict is Verdict.BLOCK
    ]
    waiting = [role for role in ROLES if role not in picks]
    nits = [
        role
        for role in ROLES
        if picks.get(role) and picks[role].verdict is Verdict.PASS_WITH_NITS
    ]
    parts: list[str] = []
    if unparseable:
        parts.append("unparseable verdict line")
    if not_first:
        parts.append("verdict line must be the first non-blank line")
    if blocking:
        parts.append("blocking: " + ", ".join(blocking))
    if parts:
        conclusion = "failure"
        title = "; ".join(parts)
    elif waiting:
        conclusion = "in_progress"
        title = "waiting on: " + ", ".join(waiting)
    else:
        conclusion = "success"
        title = "review-complete"
    lines = [f"head={head}"]
    for role in ROLES:
        lines.append(f"{role}={verdicts.get(role, '-')}")
    if nits:
        lines.append("nits: " + ", ".join(nits))
    for detail in unparseable:
        lines.append(f"unparseable: {detail}")
    return Result(conclusion, title, "\n".join(lines), verdicts, tuple(unparseable))


def github_fetch(path: str):
    proc = subprocess.run(
        ["gh", "api", "--paginate", "--slurp", path],
        check=False,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"gh api failed for {path}")
    pages = json.loads(proc.stdout)
    if not isinstance(pages, list):
        return pages
    if pages and isinstance(pages[0], list):
        flat: list = []
        for page in pages:
            flat.extend(page)
        return flat
    if pages and isinstance(pages[0], dict) and "items" in pages[0]:
        items: list = []
        for page in pages:
            items.extend(page.get("items") or [])
        return items
    if len(pages) == 1:
        return pages[0]
    return pages


def _pull(repo: str, number: int, fetch) -> dict:
    pr = fetch(f"repos/{repo}/pulls/{number}")
    comments = fetch(f"repos/{repo}/issues/{number}/comments?per_page=100")
    reviews = fetch(f"repos/{repo}/pulls/{number}/reviews?per_page=100")
    items = list(comments or []) + list(reviews or [])
    result = evaluate(items, pr["head"]["sha"])
    return {
        "pr": number,
        "state": "merged" if pr.get("merged_at") else pr.get("state"),
        "merged_at": pr.get("merged_at") or "",
        "head": pr["head"]["sha"],
        "result": result,
    }


def _rows_for(repo: str, numbers: list[int], fetch) -> list[dict]:
    return [_pull(repo, number, fetch) for number in numbers]


def _open_ready_numbers(repo: str, fetch) -> list[int]:
    pulls = fetch(f"repos/{repo}/pulls?state=open&per_page=100")
    numbers = []
    for pr in pulls or []:
        if pr.get("draft"):
            continue
        if (pr.get("base") or {}).get("ref") != "main":
            continue
        numbers.append(pr["number"])
    return sorted(numbers)


def _merged_numbers(repo: str, since: str, fetch) -> list[int]:
    query = quote(f"repo:{repo} is:pr is:merged merged:>={since}")
    items = fetch(f"search/issues?q={query}&per_page=100")
    return sorted({item["number"] for item in items})


def format_report(rows: list[dict]) -> tuple[str, int, int]:
    header = "pr\tstate\tmerged_at\thead\tconclusion\ttitle\treplit\tgemini\tcursor\tditto\tunparseable"
    lines = [header]
    false_success = 0
    unparseable_n = 0
    waiting_gemini = 0
    no_ditto = 0
    counts = {"success": 0, "failure": 0, "in_progress": 0}
    extras: list[str] = []
    for row in rows:
        result: Result = row["result"]
        verdicts = result.verdicts
        if result.conclusion == "success" and any(
            value == Verdict.BLOCK.value for value in verdicts.values()
        ):
            false_success += 1
        unparseable_n += len(result.unparseable)
        if "gemini" in result.title:
            waiting_gemini += 1
        if "ditto" not in verdicts:
            no_ditto += 1
        counts[result.conclusion] = counts.get(result.conclusion, 0) + 1
        lines.append(
            "\t".join(
                [
                    str(row["pr"]),
                    row["state"],
                    row["merged_at"],
                    row["head"],
                    result.conclusion,
                    result.title,
                    verdicts.get("replit", "-"),
                    verdicts.get("gemini", "-"),
                    verdicts.get("cursor", "-"),
                    verdicts.get("ditto", "-"),
                    str(len(result.unparseable)),
                ]
            )
        )
        for detail in result.unparseable:
            extras.append(f"UNPARSEABLE pr={row['pr']} {detail}")
    lines.extend(extras)
    lines.append(
        f"# rows={len(rows)} success={counts.get('success', 0)} failure={counts.get('failure', 0)} in_progress={counts.get('in_progress', 0)}"
    )
    lines.append(
        f"# waiting_on_gemini_in_title={waiting_gemini} no_ditto_verdict={no_ditto}"
    )
    lines.append(f"# gate blocking-verdict-at-head-as-success={false_success}")
    lines.append(f"# gate unparseable-replit-cursor-ditto={unparseable_n}")
    return "\n".join(lines) + "\n", false_success, unparseable_n


def main(argv: list[str] | None = None, fetch=None) -> int:
    parser = argparse.ArgumentParser(
        description="Dry-run the review-complete evaluator. No writes."
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--pr", type=int)
    parser.add_argument("--all-open", action="store_true")
    parser.add_argument("--merged-since")
    parser.add_argument("--repo", default="cryptoreporthub/subnet-dashboard")
    args = parser.parse_args(argv)
    modes = [args.pr is not None, args.all_open, bool(args.merged_since)]
    if not args.dry_run:
        print(
            "refusing to run without --dry-run; this command does not write check-runs",
            file=sys.stderr,
        )
        return 2
    if sum(modes) != 1:
        print("pass exactly one of --pr, --all-open, --merged-since", file=sys.stderr)
        return 2
    fetch = fetch or github_fetch
    if args.pr is not None:
        numbers = [args.pr]
    elif args.all_open:
        numbers = _open_ready_numbers(args.repo, fetch)
    else:
        numbers = _merged_numbers(args.repo, args.merged_since, fetch)
    rows = _rows_for(args.repo, numbers, fetch)
    report, false_success, unparseable_n = format_report(rows)
    sys.stdout.write(report)
    if false_success or unparseable_n:
        return 1
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)
