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
_STALE = re.compile(r"\A\s*<details>\s*<summary>Stale comment</summary>", re.DOTALL)
_VERDICT_PREFIX = re.compile(r"(?i)^verdict\s*:\s*")
_OWNER_LINE = re.compile(
    r"^(REPLIT|GEMINI)\s*:\s*(PASS|PASS-WITH-NITS|BLOCK)\s*@\s*"
    r"([0-9a-fA-F]{40})\.?\s*$",
    re.IGNORECASE,
)
_OWNER_PREFIX = re.compile(r"^(REPLIT|GEMINI)\s*:", re.IGNORECASE)
_CURSOR_LINE = re.compile(r"(?i)^VERDICT\s*:\s*(.*)$")
_EVIDENCE_PREFIX = re.compile(r"(?i)^verdict evidence line:\s*")
_DITTO_MARKER = re.compile(
    r"^<!--\s*ditto-review-verdict:v1:([A-Za-z_]+):([0-9a-fA-F]{7,40})\s*-->$",
    re.IGNORECASE,
)
_DITTO_BLOCK_NO_SHA = re.compile(
    r"^<!--\s*ditto-review-verdict:v1:REQUEST_CHANGES\s*-->$",
    re.IGNORECASE,
)
# Own-line HTML comment only. A marker quoted mid-sentence does not count.
_DITTO_LOOSE = re.compile(
    r"^<!--\s*ditto-review-verdict:v1:([A-Za-z_]+)(?::([0-9a-fA-F]{7,40}))?.*?-->\s*$",
    re.IGNORECASE,
)
# After the verdict word, a Cursor line may carry an optional parenthetical,
# an optional @ SHA or "at head <sha>", and one trailing period.
_CURSOR_TAIL = re.compile(
    r"^(?:\s*\([^)]*\))?\s*"
    r"(?:(?:@|at\s+head)\s*(?P<sha>[0-9a-fA-F]{7,40})(?![0-9a-fA-F]))?"
    r"\s*\.?\s*(?:\([^)]*\))?\s*\.?\s*$",
    re.IGNORECASE,
)
_CURSOR_SHA = re.compile(
    r"(?:@|at\s+head)\s*([0-9a-fA-F]{7,40})(?![0-9a-fA-F])",
    re.IGNORECASE,
)
_LIST_MARKER = re.compile(r"^(?:[-*+]|\d+[.)])\s+")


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
        if nxt not in ("", "@", ".") and not nxt.isspace():
            continue
        return verdict, rest[len(phrase) :]
    return None, rest


def _leading_spaces(line: str) -> int | None:
    """Leading spaces. None when the line starts with a tab (indented code)."""
    if line.startswith("\t"):
        return None
    spaces = 0
    for char in line:
        if char != " ":
            break
        spaces += 1
    return spaces


def _fence_opener(line: str) -> tuple[str, int] | None:
    """CommonMark opener: 0-3 spaces, then 3+ backticks or tildes."""
    spaces = _leading_spaces(line)
    if spaces is None or spaces > 3:
        return None
    rest = line[spaces:]
    if len(rest) < 3 or rest[0] not in "`~":
        return None
    char = rest[0]
    length = 0
    for item in rest:
        if item != char:
            break
        length += 1
    if length < 3:
        return None
    if char == "`" and "`" in rest[length:]:
        return None
    return char, length


def _fence_closer(line: str, open_char: str, open_len: int) -> bool:
    """Closer: 0-3 spaces, the same character, at least as long, nothing after."""
    spaces = _leading_spaces(line)
    if spaces is None or spaces > 3:
        return False
    rest = line[spaces:]
    length = 0
    for item in rest:
        if item != open_char:
            break
        length += 1
    return length >= open_len and rest[length:].strip() == ""


def _visible_lines(body: str) -> list[tuple[str, bool]]:
    """Lines to read, and whether a PASS on that line is hidden.

    A closed fence drops its lines. A fence still open at the end is read,
    but a PASS inside it does not count. The same PASS suppression applies
    to an indented code line and to a lazy blockquote continuation. A line
    that itself starts with `>` is skipped.
    """
    visible: list[tuple[str, bool]] = []
    fenced: list[str] = []
    open_char = ""
    open_len = 0
    in_quote = False
    for line in (body or "").splitlines():
        if open_len:
            if _fence_closer(line, open_char, open_len):
                open_char = ""
                open_len = 0
                fenced = []
            else:
                fenced.append(line)
            continue
        opener = _fence_opener(line)
        if opener:
            open_char, open_len = opener
            fenced = []
            in_quote = False
            continue
        if not line.strip():
            in_quote = False
            continue
        if line.strip().startswith(">"):
            in_quote = True
            continue
        spaces = _leading_spaces(line)
        indented = spaces is None or spaces >= 4
        visible.append((line, in_quote or indented))
    if open_len:
        visible.extend((line, True) for line in fenced)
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


def _sha_in(text: str) -> str | None:
    matched = re.search(r"@\s*([0-9a-fA-F]{7,40})(?![0-9a-fA-F])", text)
    return matched.group(1) if matched else None


def _bare_block_counts(stamp: str | None, head_committed_at: str | None) -> bool:
    """A bare BLOCK counts after the head, and whenever the head time is unknown."""
    if not head_committed_at:
        return True
    return bool(stamp and stamp > head_committed_at)


def _phrase_boundary(rest: str, phrase: str) -> bool:
    if rest[: len(phrase)].upper() != phrase.upper():
        return False
    nxt = rest[len(phrase) : len(phrase) + 1]
    return nxt in ("", "@") or nxt.isspace()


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
                _OWNER_VERDICT[matched.group(2).upper()],
                sha,
            )
        return ("other-sha",)
    if _OWNER_PREFIX.match(text):
        return ("unparseable", f"owner: {text[:160]}")
    return ()


def _bare_block(line: str) -> bool:
    text = _strip_md(line).strip()
    return (
        re.fullmatch(r"(REPLIT|GEMINI)\s*:\s*BLOCK\.?", text, re.IGNORECASE)
        is not None
    )


def _owner_line_action(text: str, head: str, stamp, head_committed_at) -> tuple:
    """One stripped owner line: ignore, a strict verdict, a BLOCK, or both failure tags."""
    matched = _OWNER_PREFIX.match(text)
    if not matched:
        return ("ignore",)
    role = matched.group(1).lower()
    rest = _OWNER_PREFIX.sub("", text, count=1).strip()
    sha = _sha_in(text)
    if sha and not _sha_binds(sha, head) and not _mentions_head(text, head):
        return ("ignore",)
    # No SHA at all: only a comment newer than the head, or a missing head time.
    if not sha and not _mentions_head(text, head):
        if not _bare_block_counts(stamp, head_committed_at):
            return ("ignore",)
    parsed = _parse_owner_line(text, head)
    if parsed and parsed[0] == "verdict":
        return ("verdict", parsed[1], parsed[2], parsed[3])
    if parsed and parsed[0] == "other-sha":
        return ("ignore",)
    if _phrase_boundary(rest, "BLOCK"):
        if _bare_block(text):
            if _bare_block_counts(stamp, head_committed_at):
                return ("unparseable", f"owner: {text[:160]}")
            return ("ignore",)
        if (sha and _sha_binds(sha, head)) or _mentions_head(text, head) or not sha:
            return ("block", role)
        return ("ignore",)
    if _phrase_boundary(rest, "PASS-WITH-NITS") or _phrase_boundary(rest, "PASS"):
        # A short or missing SHA on a PASS line stays out of the failure path.
        if _mentions_head(text, head):
            return ("unparseable-block", role, f"owner: {text[:160]}")
        return ("ignore",)
    if _mentions_head(text, head) or (sha and _sha_binds(sha, head)) or not sha:
        return ("unparseable-block", role, f"owner: {text[:160]}")
    return ("ignore",)


def _owner_comment(
    body: str,
    head: str,
    stamp: str | None,
    head_committed_at: str | None,
) -> tuple:
    """Return (role, Verdict, sha) or None, plus failure tags for this body.

    Every owner line is read. A line that names another SHA is ignored.
    A BLOCK that names this head, a prefix of it, or no SHA is sticky.
    """
    failures: list[tuple[str, str]] = []
    found = None
    blocked = False
    first = _first_nonblank(body)
    first_norm = _strip_list_marker(_strip_md(first).strip()) if first else None
    skipped_first = False
    for line, suppress_pass in _visible_lines(body):
        norm = _strip_list_marker(_strip_md(line).strip())
        is_line1 = False
        if not skipped_first and first_norm is not None and norm == first_norm:
            skipped_first = True
            is_line1 = True
        action = _owner_line_action(norm, head, stamp, head_committed_at)
        kind = action[0]
        if (
            suppress_pass
            and kind == "verdict"
            and action[2] in (Verdict.PASS, Verdict.PASS_WITH_NITS)
        ):
            continue
        if kind == "ignore":
            continue
        if kind == "verdict":
            if action[2] is Verdict.BLOCK:
                found = action[1:]
                blocked = True
                continue
            if blocked:
                continue
            if is_line1 and found is None:
                found = action[1:]
            else:
                failures.append(
                    ("not-first", "verdict line must be the first non-blank line")
                )
            continue
        if kind == "block":
            found = (action[1], Verdict.BLOCK, head)
            blocked = True
            continue
        if kind == "unparseable":
            failures.append(("unparseable", action[1]))
            continue
        failures.append(("unparseable", action[2]))
        found = (action[1], Verdict.BLOCK, head)
        blocked = True
    return found, failures


def _strip_list_marker(text: str) -> str:
    return _LIST_MARKER.sub("", text, count=1)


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
    """A SHA-bound structured line is authoritative for this review at head.

    A PASS or PASS-WITH-NITS with text beyond the allowed tail is neutral.
    Any other in-scope verdict line still blocks, and that block wins over
    a structured pass. The verdict word is only the token after Verdict:.
    Another SHA is ignored.
    """
    structured: tuple = ()
    plain: tuple = ()
    blocked = False
    for line, suppress_pass in _visible_lines(body):
        normalized = _normalize_cursor_line(line)
        if normalized is None:
            continue
        rest = _CURSOR_LINE.match(normalized).group(1).strip()
        verdict, after = _match_word(rest, _CURSOR_WORDS)
        tail = _CURSOR_TAIL.match(after.strip()) if verdict else None
        if tail and tail.group("sha"):
            sha = tail.group("sha")
        else:
            found_sha = _CURSOR_SHA.search(rest)
            sha = found_sha.group(1) if found_sha else None
        if sha and not _sha_binds(sha, head):
            continue
        if verdict in (Verdict.PASS, Verdict.PASS_WITH_NITS):
            if suppress_pass:
                continue
            if tail is not None and sha and _sha_binds(sha, head):
                structured = ("verdict", verdict, sha)
                continue
            if tail is not None and not sha:
                plain = ("verdict", verdict, None)
                continue
            continue
        blocked = True
    if blocked:
        return ("verdict", Verdict.BLOCK, head)
    if structured:
        return structured
    return plain


def _parse_ditto_body(body: str, head: str) -> tuple:
    """Same fail-closed rule as Cursor, on ditto-review-verdict markers."""
    chosen: tuple = ()
    head_block = False
    for line, suppress_pass in _visible_lines(body):
        text = line.strip()
        if _DITTO_BLOCK_NO_SHA.match(text):
            chosen = ("verdict", Verdict.BLOCK, None)
            head_block = True
            continue
        matched = _DITTO_MARKER.match(text)
        loose = _DITTO_LOOSE.match(text)
        if matched is None and loose is None:
            continue
        action = ""
        sha = None
        if matched:
            action = matched.group(1).upper()
            sha = matched.group(2)
        elif loose:
            action = loose.group(1).upper()
            sha = loose.group(2)
        if sha and not _sha_binds(sha, head):
            continue
        strict_pass = (
            matched is not None
            and action == "APPROVE"
            and bool(sha)
            and _sha_binds(sha, head)
        )
        if strict_pass and suppress_pass:
            continue
        if strict_pass and not head_block:
            chosen = ("verdict", Verdict.PASS, sha)
            continue
        if head_block and strict_pass:
            continue
        chosen = ("verdict", Verdict.BLOCK, sha)
        head_block = True
    return chosen


def _stamp(item: dict) -> str:
    return item.get("created_at") or item.get("submitted_at") or ""


def _owner_blocks(found, failures) -> bool:
    if found and found[1] is Verdict.BLOCK:
        return True
    return any(kind == "unparseable" for kind, _detail in failures)


def _owner_read(item: dict, head: str, head_committed_at: str | None):
    """BLOCK uses the later of updated_at and created_at. A PASS keeps created_at."""
    body = item.get("body") or ""
    created = _stamp(item)
    updated = item.get("updated_at") or ""
    later = updated if updated > created else created
    if later and later != created:
        found, failures = _owner_comment(body, head, later, head_committed_at)
        if _owner_blocks(found, failures):
            return found, failures, later
    found, failures = _owner_comment(body, head, created, head_committed_at)
    return found, failures, created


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
    verdict: Verdict | None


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
    verdict = None
    if parsed and parsed[0] == "verdict":
        verdict = parsed[1]
        if state == "CHANGES_REQUESTED" or verdict is Verdict.BLOCK:
            verdict = Verdict.BLOCK
    elif state == "CHANGES_REQUESTED":
        verdict = Verdict.BLOCK
    current = picks.get(role)
    if current is None or (stamp, item_id) >= (current.stamp, current.item_id):
        picks[role] = _Pick(stamp, item_id, verdict)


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
            found, failures, stamp = _owner_read(item, head, head_committed_at)
            for kind, detail in failures:
                if kind == "unparseable":
                    unparseable.append(detail)
                elif kind == "not-first":
                    not_first = True
            if found:
                role, verdict, _sha = found
                consider(role, stamp, int(item.get("id") or 0), verdict)
            continue
        if login not in {CURSOR_LOGIN, DITTO_LOGIN}:
            continue
        if _stale(body):
            continue
        commit_id = item.get("commit_id")
        if not commit_id or not _commit_is_head(commit_id, head):
            continue
        state = (item.get("state") or "").upper()
        if not body.strip() and state in {"APPROVED", "COMMENTED"}:
            continue
        _apply_bot(picks, unparseable, item, head)
    return _finish(head, picks, unparseable, not_first)


def _finish(
    head: str, picks: dict[str, _Pick], unparseable: list[str], not_first: bool
) -> Result:
    active = {
        role: pick for role, pick in picks.items() if pick.verdict is not None
    }
    cleared = [
        role for role in ROLES if picks.get(role) and picks[role].verdict is None
    ]
    verdicts = {role: pick.verdict.value for role, pick in active.items()}
    blocking = [
        role
        for role in ROLES
        if active.get(role) and active[role].verdict is Verdict.BLOCK
    ]
    waiting = [role for role in ROLES if role not in active]
    nits = [
        role
        for role in ROLES
        if active.get(role) and active[role].verdict is Verdict.PASS_WITH_NITS
    ]
    reasons = [f"{role}: newest review has no verdict" for role in cleared]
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
        if reasons:
            title = title + "; " + "; ".join(reasons)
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
