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
_VERDICT_PREFIX = re.compile(r"(?i)^verdict\s*:\s*")
_OWNER_LINE = re.compile(
    r"^(REPLIT|GEMINI)\s*:\s*(PASS|PASS-WITH-NITS|BLOCK)\s*@\s*"
    r"([0-9a-fA-F]{40})\.?\s*$"
)
_OWNER_PREFIX = re.compile(r"^(REPLIT|GEMINI)\s*:")
_CURSOR_LINE = re.compile(r"(?i)^VERDICT\s*:\s*(.*)$")
_EVIDENCE_PREFIX = re.compile(r"(?i)^verdict evidence line:\s*")
_DITTO_MARKER = re.compile(
    r"^<!--\s*ditto-review-verdict:v1:([A-Za-z_]+):([0-9a-fA-F]{7,40})\s*-->$"
)
_DITTO_BLOCK_NO_SHA = re.compile(
    r"^<!--\s*ditto-review-verdict:v1:REQUEST_CHANGES\s*-->$"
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


_OWNER_VERDICT = {
    "PASS": Verdict.PASS,
    "PASS-WITH-NITS": Verdict.PASS_WITH_NITS,
    "BLOCK": Verdict.BLOCK,
}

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
        if nxt not in ("", "@") and not nxt.isspace():
            continue
        return verdict, rest[len(phrase) :]
    return None, rest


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


def _mentions_head(text: str, head: str) -> bool:
    if len(head) != 40:
        return False
    return (
        re.search(
            r"(?<![0-9a-fA-F])" + re.escape(head) + r"(?![0-9a-fA-F])",
            text,
            re.IGNORECASE,
        )
        is not None
    )


def _after_head(created_at: str | None, head_committed_at: str | None) -> bool:
    return bool(created_at and head_committed_at and created_at > head_committed_at)


def _parse_owner_line(line: str, head: str) -> tuple:
    """Return a verdict tag, ('other-sha',), ('unparseable', detail), or ()."""
    text = _strip_md(line).strip()
    matched = _OWNER_LINE.match(text)
    if matched:
        sha = matched.group(3)
        if sha.lower() == head.lower():
            return (
                "verdict",
                matched.group(1).lower(),
                _OWNER_VERDICT[matched.group(2)],
                sha,
            )
        return ("other-sha",)
    if _OWNER_PREFIX.match(text):
        return ("unparseable", f"owner: {text[:160]}")
    return ()


def _bare_block(line: str) -> bool:
    text = _strip_md(line).strip()
    return re.fullmatch(r"(REPLIT|GEMINI)\s*:\s*BLOCK\.?", text) is not None


def _owner_failure(line: str, head: str, created_at, head_committed_at):
    """A head-binding bad line, or a bare BLOCK posted after the head commit."""
    parsed = _parse_owner_line(line, head)
    if not parsed or parsed[0] == "other-sha":
        return None
    text = _strip_md(line)
    if parsed[0] == "verdict":
        return ("not-first", "verdict line must be the first non-blank line")
    if _mentions_head(text, head) or (
        _bare_block(line) and _after_head(created_at, head_committed_at)
    ):
        return ("unparseable", parsed[1])
    return None


def _owner_comment(
    body: str,
    head: str,
    created_at: str | None,
    head_committed_at: str | None,
) -> tuple:
    """Return (role, Verdict, sha) or None, plus failure tags for this body.

    A line that names another SHA is ignored. Failures are lines that bind
    this head, or a bare BLOCK posted after the head commit.
    """
    first = _first_nonblank(body)
    failures: list[tuple[str, str]] = []
    found = None
    if (
        first
        and not first.strip().startswith(_FENCE)
        and not first.strip().startswith(">")
    ):
        parsed = _parse_owner_line(first, head)
        if parsed and parsed[0] == "other-sha":
            return None, []
        if parsed and parsed[0] == "verdict":
            found = parsed[1:]
        elif parsed and parsed[0] == "unparseable":
            failure = _owner_failure(first, head, created_at, head_committed_at)
            if failure and failure[0] == "unparseable":
                failures.append(failure)
    skipped_first = False
    first_norm = _strip_md(first).strip() if first else None
    for line in _visible_lines(body):
        if (
            not skipped_first
            and first_norm is not None
            and _strip_md(line).strip() == first_norm
        ):
            skipped_first = True
            continue
        failure = _owner_failure(line, head, created_at, head_committed_at)
        if failure:
            failures.append(failure)
    return found, failures


def _normalize_cursor_line(line: str) -> str | None:
    text = line.strip()
    text = re.sub(r"^[-*]\s+", "", text)
    text = text.lstrip("#").strip()
    text = text.replace("**", "").replace("`", "")
    text = _EVIDENCE_PREFIX.sub("", text).strip()
    if not _CURSOR_LINE.match(text):
        return None
    return text


def _keep_head_block(chosen: tuple, head_block: bool, tag: tuple) -> tuple:
    """A BLOCK in the body stays. Later lines cannot clear it."""
    return chosen if head_block else tag


def _parse_cursor_body(body: str, head: str) -> tuple:
    """A BLOCK in a body is sticky; otherwise the last standalone verdict wins."""
    chosen: tuple = ()
    head_block = False
    for line in _visible_lines(body):
        normalized = _normalize_cursor_line(line)
        if normalized is None:
            continue
        rest = _CURSOR_LINE.match(normalized).group(1).strip()
        verdict, after = _match_word(rest, _CURSOR_WORDS)
        tail = _CURSOR_TAIL.match(after.strip())
        if verdict is None or tail is None:
            if re.fullmatch(r"(?i)\S+(\s+@\s+\S+)?\.?", rest) and len(rest) <= 80:
                chosen = _keep_head_block(
                    chosen,
                    head_block,
                    ("unparseable", f"cursor: {normalized.strip()[:160]}"),
                )
            continue
        sha = tail.group("sha")
        if verdict is Verdict.BLOCK and (not sha or _sha_binds(sha, head)):
            chosen = ("verdict", verdict, sha)
            head_block = True
            continue
        if head_block:
            continue
        if sha and not _sha_binds(sha, head):
            chosen = ("other-sha",)
            continue
        chosen = ("verdict", verdict, sha)
    return chosen


def _parse_ditto_body(body: str, head: str) -> tuple:
    chosen: tuple = ()
    head_block = False
    for line in _visible_lines(body):
        text = line.strip()
        if "ditto-review-progress:" in text:
            continue
        if _DITTO_BLOCK_NO_SHA.match(text):
            chosen = ("verdict", Verdict.BLOCK, None)
            head_block = True
            continue
        matched = _DITTO_MARKER.match(text)
        if matched is None:
            if "ditto-review-verdict:" in text:
                chosen = _keep_head_block(
                    chosen, head_block, ("unparseable", f"ditto: {text[:160]}")
                )
            continue
        action = matched.group(1).upper()
        sha = matched.group(2)
        verdict = _DITTO_ACTIONS.get(action)
        if verdict is None:
            chosen = _keep_head_block(chosen, head_block, ("unknown",))
            continue
        if _sha_binds(sha, head) and verdict is Verdict.BLOCK:
            chosen = ("verdict", verdict, sha)
            head_block = True
            continue
        if head_block:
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
        if state == "CHANGES_REQUESTED" or verdict is Verdict.BLOCK:
            verdict = Verdict.BLOCK
        current = picks.get(role)
        if current is None or (stamp, item_id) >= (current.stamp, current.item_id):
            picks[role] = _Pick(stamp, item_id, verdict)
        return
    if state == "CHANGES_REQUESTED":
        current = picks.get(role)
        if current is None or (stamp, item_id) >= (current.stamp, current.item_id):
            picks[role] = _Pick(stamp, item_id, Verdict.BLOCK)


def _apply_bot_comment(picks, item, head) -> None:
    """A comment has no commit_id. Count it only when the verdict SHA is the head."""
    login = _login(item)
    body = item.get("body") or ""
    parsed = (
        _parse_cursor_body(body, head)
        if login == CURSOR_LOGIN
        else _parse_ditto_body(body, head)
    )
    if not parsed or parsed[0] != "verdict" or len(parsed) < 3:
        return
    sha = parsed[2]
    if not sha or not _sha_binds(sha, head):
        return
    role = "cursor" if login == CURSOR_LOGIN else "ditto"
    stamp = _stamp(item)
    item_id = int(item.get("id") or 0)
    current = picks.get(role)
    if current is None or (stamp, item_id) >= (current.stamp, current.item_id):
        picks[role] = _Pick(stamp, item_id, parsed[1])


def evaluate(
    items: list[dict], head_sha: str, head_committed_at: str | None = None
) -> Result:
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
            found, failures = _owner_comment(
                body, head, item.get("created_at"), head_committed_at
            )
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
        if _stale(body):
            continue
        commit_id = item.get("commit_id")
        if commit_id:
            if not _commit_is_head(commit_id, head):
                continue
            state = (item.get("state") or "").upper()
            if not body.strip() and state in {"APPROVED", "COMMENTED"}:
                continue
            _apply_bot(picks, unparseable, item, head)
            continue
        _apply_bot_comment(picks, item, head)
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


def _committer_date(repo: str, sha: str, fetch) -> str | None:
    commit = fetch(f"repos/{repo}/commits/{sha}")
    if not isinstance(commit, dict):
        return None
    committer = (commit.get("commit") or {}).get("committer") or {}
    date = committer.get("date")
    return date if isinstance(date, str) and date else None


def _pull(repo: str, number: int, fetch) -> dict:
    pr = fetch(f"repos/{repo}/pulls/{number}")
    comments = fetch(f"repos/{repo}/issues/{number}/comments?per_page=100")
    reviews = fetch(f"repos/{repo}/pulls/{number}/reviews?per_page=100")
    sha = pr["head"]["sha"]
    items = list(comments or []) + list(reviews or [])
    result = evaluate(items, sha, head_committed_at=_committer_date(repo, sha, fetch))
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


def _waiting_on(title: str, role: str) -> bool:
    for part in title.split(";"):
        part = part.strip()
        if not part.startswith("waiting on:"):
            continue
        names = [name.strip() for name in part.split(":", 1)[1].split(",")]
        return role in names
    return False


def format_report(rows: list[dict]) -> tuple[str, int]:
    header = "pr\tstate\tmerged_at\thead\tconclusion\ttitle\treplit\tgemini\tcursor\tditto\tunparseable"
    lines = [header]
    unparseable_n = 0
    waiting_gemini = 0
    no_ditto = 0
    counts = {"success": 0, "failure": 0, "in_progress": 0}
    extras: list[str] = []
    for row in rows:
        result: Result = row["result"]
        verdicts = result.verdicts
        unparseable_n += len(result.unparseable)
        if _waiting_on(result.title, "gemini"):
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
    lines.append(f"# gate unparseable-replit-cursor-ditto={unparseable_n}")
    return "\n".join(lines) + "\n", unparseable_n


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
    report, unparseable_n = format_report(rows)
    sys.stdout.write(report)
    if unparseable_n:
        return 1
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)
