#!/usr/bin/env python3
"""Read-only review-complete evaluator.

`evaluate` is pure. The CLI only reads GitHub and prints a dry-run table.
Check-run writes belong to a later change.

PASS and BLOCK are exact lines on line 1. Everything else is PENDING.
"""

from __future__ import annotations

import argparse
import enum
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import quote

ROLES = ("replit", "gemini", "cursor", "ditto")
OWNER_LOGIN = "cryptoreporthub"
CURSOR_LOGIN = "cursor[bot]"
DITTO_LOGIN = "ditto-code[bot]"
OWNER_APP_ALLOWLIST = frozenset({"antigravity-for-github"})
PENDING_REASONS = (
    "no_review",
    "no_strict_line",
    "unparseable",
    "superseded",
)

_HEX = "0123456789abcdef"
_EPOCH = datetime.min.replace(tzinfo=timezone.utc)
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
_STALE = re.compile(
    r"\A\s*<details>\s*<summary>Stale comment</summary>", re.DOTALL
)
_FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$", re.ASCII)
_HEADING = re.compile(r"^#{1,6}\s+")
_BLOCK_ALTS = (
    "CHANGES REQUESTED|REQUEST CHANGES|DO NOT MERGE|NOT READY|"
    "ISSUES FOUND|REJECT|FAILED|MODIFY|REVISE|FAIL|BLOCK"
)
_OWNER_PASS = re.compile(
    r"^(REPLIT|GEMINI): (PASS-WITH-NITS|PASS) @ ([0-9A-Fa-f]{40})$",
    re.ASCII,
)
_OWNER_BLOCK = re.compile(
    rf"^(REPLIT|GEMINI): ({_BLOCK_ALTS}) @ ([0-9A-Fa-f]{{7,40}})$",
    re.ASCII,
)
_OWNER_SLOT = re.compile(
    r"^(?:REPLIT|GEMINI):(?:(?!from\s*@)[^@\n])*@[ \t]*"
    r"([0-9A-Fa-f]{7,40})(?![0-9A-Fa-f])",
    re.ASCII,
)
_HEX_TOKEN = re.compile(
    r"(?<![0-9A-Fa-f])[0-9A-Fa-f]{7,40}(?![0-9A-Fa-f])", re.ASCII
)
_CURSOR_HEADER = re.compile(
    r"^<!--\s*CURSOR_AUTOMATION_ID:[^>\n]*-->$",
    re.ASCII,
)
_CURSOR_PASS = re.compile(
    r"^VERDICT: (PASS-WITH-NITS|PASS) @ ([0-9A-Fa-f]{40})$",
    re.ASCII,
)
_CURSOR_BLOCK = re.compile(
    rf"^VERDICT: ({_BLOCK_ALTS}) @ ([0-9A-Fa-f]{{7,40}})$",
    re.ASCII,
)
_CURSOR_SLOT = re.compile(
    r"^VERDICT:.*@[ \t]*([0-9A-Fa-f]{7,40})(?![0-9A-Fa-f])",
    re.ASCII,
)
_CURSOR_FALLBACK = re.compile(
    r"^(`?)VERDICT: (PASS-WITH-NITS|PASS) @ ([0-9A-Fa-f]{40})\1$",
    re.ASCII,
)
_DITTO_MARKER = re.compile(
    r"^<!--\s*ditto-review-verdict:v1:([A-Za-z_]+)"
    r"(?::([0-9A-Fa-f]{7,40}))?\s*-->$",
    re.ASCII | re.IGNORECASE,
)
_LETTER_RUNS = re.compile(r"[a-z]+")
_WORD_TO_ROLE = {"replit": "replit", "gemini": "gemini", "verdict": "cursor"}


class Verdict(enum.Enum):
    PASS = "PASS"
    PASS_WITH_NITS = "PASS-WITH-NITS"
    BLOCK = "BLOCK"


_WORD = {
    "PASS": Verdict.PASS,
    "PASS-WITH-NITS": Verdict.PASS_WITH_NITS,
}


@dataclass(frozen=True)
class Result:
    conclusion: str
    title: str
    summary: str
    verdicts: dict
    unparseable: tuple
    shadow: dict | None = None
    compliance: dict = field(default_factory=dict)


@dataclass
class _Cand:
    stamp: datetime
    item_id: int
    verdict: Verdict | None
    named: bool = True
    fallback: bool = False


def _parse_time(value) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _created(item: dict) -> datetime | None:
    return _parse_time(item.get("created_at") or item.get("submitted_at"))


def _edited(item: dict) -> bool:
    created = _created(item)
    updated = _parse_time(item.get("updated_at"))
    if created is None or updated is None:
        return False
    return updated > created


def _after(stamp: datetime | None, head_at: datetime | None) -> bool:
    """True when the stamp is strictly after the head, or the head time is unknown."""
    if head_at is None:
        return True
    if stamp is None:
        return False
    return stamp > head_at


def _raw_lines(body: str) -> list[str]:
    text = (body or "").removeprefix("\ufeff")
    return [line.rstrip(" \t") for line in re.split(r"\r\n|\r|\n", text)]


def _regions(lines: list[str]) -> list[str | None]:
    """closed fence, unclosed fence, quote, or ordinary."""
    kind: list[str | None] = [None] * len(lines)
    index = 0
    while index < len(lines):
        opened = _FENCE_OPEN.match(lines[index])
        if opened:
            marker, info = opened.group(1), opened.group(2)
            if not (marker[0] == "`" and "`" in info):
                length = len(marker)
                closer = re.compile(
                    rf"^ {{0,3}}{re.escape(marker[0])}{{{length},}}[ \t]*$"
                )
                end = next(
                    (
                        cursor
                        for cursor in range(index + 1, len(lines))
                        if closer.match(lines[cursor])
                    ),
                    None,
                )
                if end is None:
                    for cursor in range(index, len(lines)):
                        kind[cursor] = "unclosed"
                    break
                for cursor in range(index, end + 1):
                    kind[cursor] = "closed"
                index = end + 1
                continue
        if re.match(r"^ {0,3}>", lines[index]):
            kind[index] = "quote"
        index += 1
    return kind


def _comment_open_before(lines: list[str]) -> list[bool]:
    """True when column 0 of the line already sits inside <!-- ... -->."""
    inside = False
    flags: list[bool] = []
    for line in lines:
        flags.append(inside)
        cursor = 0
        while cursor < len(line):
            if inside:
                end = line.find("-->", cursor)
                if end < 0:
                    break
                inside = False
                cursor = end + 3
            else:
                begin = line.find("<!--", cursor)
                if begin < 0:
                    break
                inside = True
                cursor = begin + 4
    return flags


def _line_roles(line: str) -> tuple[str, ...]:
    """Whole-word role names on line 1. Runs of ASCII a-z after lowercasing."""
    found = []
    seen = set()
    for run in _LETTER_RUNS.findall(line.lower()):
        role = _WORD_TO_ROLE.get(run)
        if role and role not in seen:
            seen.add(role)
            found.append(role)
    return tuple(found)


def _skip_html_comment(lines: list[str], index: int) -> int:
    line = lines[index]
    if "-->" in line:
        return index + 1
    cursor = index + 1
    while cursor < len(lines) and "-->" not in lines[cursor]:
        cursor += 1
    if cursor < len(lines):
        cursor += 1
    return cursor


def _reset_line(lines: list[str]) -> str | None:
    """First line after leading HTML comments, blanks, and role-less headings."""
    index = 0
    while index < len(lines):
        raw = lines[index]
        if raw.strip(" \t") == "":
            index += 1
            continue
        stripped = raw.lstrip(" \t")
        if stripped.startswith("<!--"):
            index = _skip_html_comment(lines, index)
            continue
        if _HEADING.match(raw) and not _line_roles(raw):
            index += 1
            continue
        return raw
    return None


def _binds_head(token: str | None, head: str) -> bool:
    if not token:
        return False
    folded = token.lower()
    if not 7 <= len(folded) <= 40 or any(char not in _HEX for char in folded):
        return False
    return head.lower().startswith(folded)


def _is_head(token: str | None, head: str) -> bool:
    return bool(token) and len(token) == 40 and token.lower() == head.lower()


def _line_names_head(line: str, head: str) -> bool:
    return any(_binds_head(token, head) for token in _HEX_TOKEN.findall(line))


def _owner_off_head(line: str, head: str) -> bool:
    match = _OWNER_SLOT.match(line)
    if not match:
        return False
    if _binds_head(match.group(1), head):
        return False
    return not _line_names_head(line, head)


def _cursor_off_head(line: str, head: str) -> bool:
    match = _CURSOR_SLOT.match(line)
    if not match:
        return False
    if _binds_head(match.group(1), head):
        return False
    return not _line_names_head(line, head)


def _hidden(index: int, regions: list[str | None], comments: list[bool]) -> bool:
    if index >= len(regions) or index >= len(comments):
        return True
    if regions[index] in {"closed", "quote", "unclosed"}:
        return True
    return comments[index]


def _strict_owner(line: str, head: str) -> tuple[str, Verdict] | None:
    passed = _OWNER_PASS.match(line)
    if passed and _is_head(passed.group(3), head):
        return passed.group(1).lower(), _WORD[passed.group(2)]
    blocked = _OWNER_BLOCK.match(line)
    if blocked and _binds_head(blocked.group(3), head):
        return blocked.group(1).lower(), Verdict.BLOCK
    return None


def _header_index(lines: list[str]) -> int | None:
    """First non-blank line after any run of leading automation headers."""
    for index, line in enumerate(lines):
        if line.strip(" \t") == "":
            continue
        if _CURSOR_HEADER.match(line):
            continue
        return index
    return None


def _parse_ditto(body: str, head: str) -> tuple[Verdict | None, bool, bool]:
    lines = _raw_lines(body)
    regions = _regions(lines)
    comments = _comment_open_before(lines)
    passed = False
    blocked = False
    for index, line in enumerate(lines):
        if regions[index] in {"closed", "quote"} or comments[index]:
            continue
        match = _DITTO_MARKER.match(line)
        if not match:
            continue
        action = match.group(1).upper()
        sha = match.group(2)
        if action == "APPROVE":
            if regions[index] != "unclosed" and _is_head(sha, head):
                passed = True
            continue
        if sha is None or _binds_head(sha, head):
            blocked = True
    if blocked:
        return Verdict.BLOCK, True, False
    if passed:
        return Verdict.PASS, True, False
    return None, False, False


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


def _commit_is_head(commit_id: str | None, head: str) -> bool:
    if not commit_id or not head:
        return False
    return commit_id.lower() == head.lower()


def _cr_roles(login: str) -> tuple[str, ...]:
    if login == CURSOR_LOGIN:
        return ("cursor",)
    if login == DITTO_LOGIN:
        return ("ditto",)
    if login == OWNER_LOGIN:
        return ("replit", "gemini")
    return ()


def _add(
    cands: dict[str, list[_Cand]],
    role: str,
    stamp: datetime,
    item_id: int,
    verdict: Verdict | None,
    *,
    named: bool = True,
    fallback: bool = False,
) -> None:
    cands[role].append(_Cand(stamp, item_id, verdict, named, fallback))


def _note_compliance(counts: dict, role: str, named: bool, strict: bool) -> None:
    bucket = counts[role]
    if named:
        bucket["named"] += 1
        if strict:
            bucket["strict"] += 1


def _cursor_fallback(lines: list[str], head: str) -> bool:
    for raw in lines:
        wrapped = _CURSOR_FALLBACK.match(raw)
        if (
            wrapped
            and wrapped.group(1) == "`"
            and _is_head(wrapped.group(3), head)
        ):
            return True
    return False


def _owner_read(
    item: dict,
    head: str,
    head_at: datetime | None,
    cands: dict[str, list[_Cand]],
    compliance: dict,
) -> None:
    raw_lines = _raw_lines(item.get("body") or "")
    regions = _regions(raw_lines)
    comments = _comment_open_before(raw_lines)
    created = _created(item) or _EPOCH
    item_id = int(item.get("id") or 0)
    reset = _reset_line(raw_lines)
    named = _line_roles(reset) if reset else ()
    named = tuple(role for role in named if role in {"replit", "gemini"})
    if reset and _owner_off_head(reset, head):
        for role in named:
            _note_compliance(compliance, role, True, False)
        return
    slots = [0]
    if raw_lines and _strict_owner(raw_lines[0], head) is not None and len(raw_lines) > 1:
        slots.append(1)
    found: dict[str, Verdict] = {}
    edited_pass: set[str] = set()
    first_role: str | None = None
    for index in slots:
        if index >= len(raw_lines) or _hidden(index, regions, comments):
            continue
        parsed = _strict_owner(raw_lines[index], head)
        if parsed is None:
            continue
        role, verdict = parsed
        if index == 0:
            first_role = role
        elif role == first_role:
            continue
        if verdict in {Verdict.PASS, Verdict.PASS_WITH_NITS} and _edited(item):
            edited_pass.add(role)
            continue
        found[role] = verdict
    if not named and not found and not edited_pass:
        return
    for role in set(named) | set(found) | edited_pass:
        verdict = found.get(role)
        sha_bound = role in found or role in edited_pass
        if not sha_bound and not _after(created, head_at):
            _note_compliance(compliance, role, role in named, False)
            continue
        _note_compliance(compliance, role, True, verdict is not None)
        _add(cands, role, created, item_id, verdict, named=True)


def _cursor_read(
    item: dict,
    head: str,
    head_at: datetime | None,
    cands: dict[str, list[_Cand]],
    compliance: dict,
    notes: dict,
    *,
    review: bool,
) -> None:
    body = item.get("body") or ""
    raw_lines = _raw_lines(body)
    regions = _regions(raw_lines)
    comments = _comment_open_before(raw_lines)
    created = _created(item) or _EPOCH
    item_id = int(item.get("id") or 0)
    fallback = _cursor_fallback(raw_lines, head)
    header_at = _header_index(raw_lines)
    header = raw_lines[header_at] if header_at is not None else ""
    if header and _cursor_off_head(header, head):
        _note_compliance(compliance, "cursor", True, False)
        return
    verdict: Verdict | None = None
    strict = False
    sha_bound = False
    if header_at is not None and not _hidden(header_at, regions, comments):
        passed = _CURSOR_PASS.match(header)
        blocked = _CURSOR_BLOCK.match(header)
        if passed and _is_head(passed.group(2), head):
            sha_bound = True
            if _edited(item):
                verdict = None
                strict = False
            else:
                verdict = _WORD[passed.group(1)]
                strict = True
        elif blocked and _binds_head(blocked.group(2), head):
            verdict = Verdict.BLOCK
            strict = True
    reset = _reset_line(raw_lines)
    named = "cursor" in _line_roles(reset or "") or strict
    if review:
        _note_compliance(compliance, "cursor", named, strict)
        _add(
            cands,
            "cursor",
            created,
            item_id,
            verdict,
            named=named,
            fallback=fallback,
        )
        return
    timed = _after(created, head_at) or sha_bound
    if not named or not timed:
        if fallback:
            notes["cursor_fallback"] = True
        return
    _note_compliance(compliance, "cursor", True, strict)
    _add(
        cands,
        "cursor",
        created,
        item_id,
        verdict,
        named=True,
        fallback=fallback,
    )


def _ditto_read(
    item: dict,
    head: str,
    cands: dict[str, list[_Cand]],
    compliance: dict,
) -> None:
    body = item.get("body") or ""
    created = _created(item) or _EPOCH
    item_id = int(item.get("id") or 0)
    verdict, strict, _fallback = _parse_ditto(body, head)
    _note_compliance(compliance, "ditto", strict or verdict is not None, strict)
    _add(cands, "ditto", created, item_id, verdict, named=strict)


def evaluate(
    items: list[dict], head_sha: str, head_committed_at: str | None = None
) -> Result:
    """Newest created_at item per role. Strict PASS/BLOCK on line 1; else PENDING."""
    head = (head_sha or "").strip()
    head_at = _parse_time(head_committed_at)
    cands: dict[str, list[_Cand]] = {role: [] for role in ROLES}
    sticky: set[str] = set()
    posted = {role: False for role in ROLES}
    owner_posted = False
    cursor_posted = False
    ditto_posted = False
    compliance = {role: {"named": 0, "strict": 0} for role in ROLES}
    notes = {"cursor_fallback": False}
    for item in items or []:
        if (item.get("state") or "").upper() == "DISMISSED":
            continue
        login = _login(item)
        body = item.get("body") or ""
        commit_id = item.get("commit_id")
        state = (item.get("state") or "").upper()
        if (
            commit_id
            and _commit_is_head(commit_id, head)
            and state == "CHANGES_REQUESTED"
        ):
            for role in _cr_roles(login):
                sticky.add(role)
                posted[role] = True
                if role in {"replit", "gemini"}:
                    owner_posted = True
                if role == "cursor":
                    cursor_posted = True
                if role == "ditto":
                    ditto_posted = True
            continue
        if login == OWNER_LOGIN:
            if "commit_id" in item or not _owner_allowed(item):
                continue
            owner_posted = True
            posted["replit"] = True
            posted["gemini"] = True
            _owner_read(item, head, head_at, cands, compliance)
            continue
        if login == CURSOR_LOGIN:
            if commit_id:
                if not _commit_is_head(commit_id, head):
                    continue
                if _stale(body):
                    continue
                if not body.strip() and state in {"APPROVED", "COMMENTED"}:
                    continue
                cursor_posted = True
                posted["cursor"] = True
                _cursor_read(
                    item, head, head_at, cands, compliance, notes, review=True
                )
                continue
            cursor_posted = True
            posted["cursor"] = True
            _cursor_read(
                item, head, head_at, cands, compliance, notes, review=False
            )
            continue
        if login != DITTO_LOGIN:
            continue
        if not commit_id or not _commit_is_head(commit_id, head):
            continue
        if _stale(body):
            continue
        if not body.strip() and state in {"APPROVED", "COMMENTED"}:
            continue
        ditto_posted = True
        posted["ditto"] = True
        _ditto_read(item, head, cands, compliance)
    return _finish(
        head,
        cands,
        sticky,
        posted,
        owner_posted,
        cursor_posted,
        ditto_posted,
        compliance,
        notes,
    )


def _latest(cands: list[_Cand]) -> _Cand | None:
    if not cands:
        return None
    return max(cands, key=lambda item: (item.stamp, item.item_id))


def _latest_verdict(cands: list[_Cand]) -> _Cand | None:
    marked = [item for item in cands if item.verdict is not None]
    if not marked:
        return None
    return max(marked, key=lambda item: (item.stamp, item.item_id))


def _pending_reason(
    role: str,
    cands: list[_Cand],
    sticky: set[str],
    posted: dict[str, bool],
    owner_posted: bool,
    cursor_posted: bool,
    ditto_posted: bool,
) -> str | None:
    if role in sticky:
        return None
    latest = _latest(cands)
    if latest is not None and latest.verdict is not None:
        return None
    if latest is not None:
        earlier = any(
            item.verdict is not None
            and (item.stamp, item.item_id) < (latest.stamp, latest.item_id)
            for item in cands
        )
        if earlier:
            return "superseded"
        if latest.named:
            return "unparseable"
        return "no_strict_line"
    if role in {"replit", "gemini"} and owner_posted:
        return "no_strict_line"
    if role == "cursor" and cursor_posted:
        return "no_strict_line"
    if role == "ditto" and ditto_posted:
        return "no_strict_line"
    if posted[role]:
        return "no_strict_line"
    return "no_review"


def _finish(
    head: str,
    cands: dict[str, list[_Cand]],
    sticky: set[str],
    posted: dict[str, bool],
    owner_posted: bool,
    cursor_posted: bool,
    ditto_posted: bool,
    compliance: dict,
    notes: dict,
) -> Result:
    verdicts: dict[str, str] = {}
    shadow: dict = {}
    for role in ROLES:
        fallback = any(item.fallback for item in cands[role])
        if role == "cursor" and notes.get("cursor_fallback"):
            fallback = True
        if role in sticky:
            verdicts[role] = Verdict.BLOCK.value
            reason = None
        else:
            latest = _latest(cands[role])
            prior = _latest_verdict(cands[role])
            if latest is not None and latest.verdict is not None:
                verdicts[role] = latest.verdict.value
                reason = None
            elif (
                role == "ditto"
                and prior is not None
                and prior.verdict is Verdict.BLOCK
            ):
                verdicts[role] = Verdict.BLOCK.value
                reason = None
            else:
                reason = _pending_reason(
                    role,
                    cands[role],
                    sticky,
                    posted,
                    owner_posted,
                    cursor_posted,
                    ditto_posted,
                )
            if latest is not None:
                fallback = latest.fallback or fallback
        shadow[role] = {
            "pending_reason": reason,
            "fallback_pass": bool(role == "cursor" and fallback),
        }
    blocking = [role for role in ROLES if verdicts.get(role) == Verdict.BLOCK.value]
    waiting = [role for role in ROLES if role not in verdicts]
    nits = [
        role
        for role in ROLES
        if verdicts.get(role) == Verdict.PASS_WITH_NITS.value
    ]
    if blocking:
        conclusion = "failure"
        title = "blocking: " + ", ".join(blocking)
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
    return Result(
        conclusion,
        title,
        "\n".join(lines),
        verdicts,
        (),
        shadow,
        compliance,
    )


def github_fetch(path: str):
    try:
        proc = subprocess.run(
            ["gh", "api", "--paginate", "--slurp", path],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"gh api timed out for {path}") from exc
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"gh api failed for {path}")
    try:
        pages = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"gh api returned invalid JSON for {path}") from exc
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
            if not isinstance(page, dict):
                continue
            total = page.get("total_count") or 0
            if page.get("incomplete_results") is True or total > 1000:
                raise RuntimeError(
                    "GitHub search results are incomplete or exceed 1000"
                )
            items.extend(page.get("items") or [])
        return items
    if len(pages) == 1:
        return pages[0]
    return pages


def _earliest_check_suite(repo: str, sha: str, fetch) -> str | None:
    payload = fetch(f"repos/{repo}/commits/{sha}/check-suites?per_page=100")
    suites: list = []
    if isinstance(payload, dict):
        suites = list(payload.get("check_suites") or [])
    elif isinstance(payload, list):
        for page in payload:
            if isinstance(page, dict) and "check_suites" in page:
                suites.extend(page.get("check_suites") or [])
            elif isinstance(page, dict):
                suites.append(page)
    earliest = None
    for suite in suites or []:
        stamp = _parse_time((suite or {}).get("created_at"))
        if stamp is None:
            continue
        if earliest is None or stamp < earliest:
            earliest = stamp
    if earliest is None:
        return None
    return earliest.isoformat().replace("+00:00", "Z")


def _head_time(repo: str, sha: str, fetch) -> str | None:
    """min(committer date, earliest check-suite created_at). Committer date if none."""
    committer = _committer_date(repo, sha, fetch)
    suite = _earliest_check_suite(repo, sha, fetch)
    stamps = [stamp for stamp in (_parse_time(committer), _parse_time(suite)) if stamp]
    if not stamps:
        return committer
    earliest = min(stamps)
    return earliest.isoformat().replace("+00:00", "Z")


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
    result = evaluate(items, sha, head_committed_at=_head_time(repo, sha, fetch))
    return {
        "pr": number,
        "state": "merged" if pr.get("merged_at") else pr.get("state"),
        "merged_at": pr.get("merged_at") or "",
        "head": pr["head"]["sha"],
        "result": result,
        "items": items,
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
    if not isinstance(since, str) or _DAY.fullmatch(since) is None:
        raise RuntimeError("--merged-since must be YYYY-MM-DD")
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


def _reason(result: Result, role: str) -> str:
    info = (result.shadow or {}).get(role) or {}
    value = info.get("pending_reason")
    return value or ""


def format_report(rows: list[dict]) -> tuple[str, int]:
    header = (
        "pr\tstate\tmerged_at\thead\tconclusion\ttitle\t"
        "replit\tgemini\tcursor\tditto\t"
        "replit_pending\tgemini_pending\tcursor_pending\tditto_pending"
    )
    lines = [header]
    waiting_gemini = 0
    no_ditto = 0
    counts = {"success": 0, "failure": 0, "in_progress": 0}
    nits = 0
    unparseable_owner = 0
    role_counts = {
        role: {
            "pass": 0,
            "pass_with_nits": 0,
            "block": 0,
            "fallback_pass": 0,
            **{reason: 0 for reason in PENDING_REASONS},
            "named": 0,
            "strict": 0,
        }
        for role in ROLES
    }
    for row in rows:
        result: Result = row["result"]
        verdicts = result.verdicts
        if _waiting_on(result.title, "gemini"):
            waiting_gemini += 1
        if "ditto" not in verdicts:
            no_ditto += 1
        counts[result.conclusion] = counts.get(result.conclusion, 0) + 1
        shadow = result.shadow or {}
        for role in ROLES:
            verdict = verdicts.get(role)
            bucket = role_counts[role]
            if verdict == "PASS":
                bucket["pass"] += 1
            elif verdict == "PASS-WITH-NITS":
                bucket["pass_with_nits"] += 1
                nits += 1
            elif verdict == "BLOCK":
                bucket["block"] += 1
            info = shadow.get(role) or {}
            reason = info.get("pending_reason")
            if reason in PENDING_REASONS:
                bucket[reason] += 1
            if role in {"replit", "gemini"} and reason == "unparseable":
                unparseable_owner += 1
            if info.get("fallback_pass"):
                bucket["fallback_pass"] += 1
            stats = (result.compliance or {}).get(role) or {}
            bucket["named"] += int(stats.get("named") or 0)
            bucket["strict"] += int(stats.get("strict") or 0)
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
                    _reason(result, "replit"),
                    _reason(result, "gemini"),
                    _reason(result, "cursor"),
                    _reason(result, "ditto"),
                ]
            )
        )
    total = len(rows)
    all_four = counts.get("success", 0)
    percent = 0 if total == 0 else round(100 * all_four / total)
    lines.append(
        f"# rows={total} success={counts.get('success', 0)} "
        f"failure={counts.get('failure', 0)} in_progress={counts.get('in_progress', 0)}"
    )
    lines.append(
        f"# waiting_on_gemini_in_title={waiting_gemini} no_ditto_verdict={no_ditto}"
    )
    lines.append(f"# gate unparseable-owner={unparseable_owner}")
    lines.append(f"# all_four_pass={all_four}/{total} ({percent}%)")
    lines.append(f"# pass_with_nits={nits}")
    for role in ROLES:
        bucket = role_counts[role]
        line = (
            f"# role={role} pass={bucket['pass']} "
            f"pass_with_nits={bucket['pass_with_nits']} block={bucket['block']} "
            f"pending_no_review={bucket['no_review']} "
            f"pending_no_strict_line={bucket['no_strict_line']} "
            f"pending_unparseable={bucket['unparseable']} "
            f"pending_superseded={bucket['superseded']}"
        )
        if role == "cursor":
            line += f" fallback_pass={bucket['fallback_pass']}"
        lines.append(line)
        named = bucket["named"]
        strict = bucket["strict"]
        ratio = "n/a" if named == 0 else f"{strict}/{named}"
        lines.append(
            f"# compliance={role} strict={strict} named={named} ratio={ratio}"
        )
    return "\n".join(lines) + "\n", unparseable_owner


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
    report, _unparseable_n = format_report(rows)
    sys.stdout.write(report)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)
