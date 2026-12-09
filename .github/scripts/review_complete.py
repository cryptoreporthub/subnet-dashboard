#!/usr/bin/env python3
"""Read-only review-complete evaluator.

`evaluate` is pure. The CLI only reads GitHub and prints a dry-run table.
Check-run writes belong to a later change.

A PASS is an exact upper-case header line. A BLOCK is a loose word.
"""

from __future__ import annotations

import argparse
import enum
import html
import json
import re
import subprocess
import sys
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import quote

ROLES = ("replit", "gemini", "cursor", "ditto")
OWNER_LOGIN = "cryptoreporthub"
CURSOR_LOGIN = "cursor[bot]"
DITTO_LOGIN = "ditto-code[bot]"
OWNER_APP_ALLOWLIST = frozenset({"antigravity-for-github"})

_HEX = "0123456789abcdef"
_EPOCH = datetime.min.replace(tzinfo=timezone.utc)
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
_STALE = re.compile(
    r"\A\s*<details>\s*<summary>Stale comment</summary>", re.DOTALL
)
_FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$", re.ASCII)
_LEAD = re.compile(
    r"^(?:[-*+]\s+|\d+[.)]\s+|#{1,6}\s*)",
    re.ASCII,
)
_OWNER_PASS = re.compile(
    r"^(REPLIT|GEMINI): (PASS-WITH-NITS|PASS) @ ([0-9A-Fa-f]{40})$",
    re.ASCII,
)
_OWNER_STRICT_BLOCK = re.compile(
    r"^(REPLIT|GEMINI):\s*BLOCK\s*@\s*([0-9A-Fa-f]{7,40})$",
    re.ASCII,
)
_EXACT_OWNER = re.compile(r"^(REPLIT|GEMINI):", re.ASCII)
_BLOCK_WORDS = (
    "CHANGES REQUESTED|DO NOT MERGE|ISSUES FOUND|REQUEST CHANGES|"
    "NOT READY|REJECT|FAILED|MODIFY|REVISE|FAIL|BLOCK"
)
_LOOSE_OWNER = re.compile(
    rf"^(?:REPLIT|GEMINI)\s*:\s*(?:{_BLOCK_WORDS})\b",
    re.ASCII | re.IGNORECASE,
)
_LOOSE_OWNER_ROLE = re.compile(
    rf"^(REPLIT|GEMINI)\s*:\s*(?:{_BLOCK_WORDS})\b",
    re.ASCII | re.IGNORECASE,
)
_LOOSE_CURSOR = re.compile(
    rf"(?:^|[^A-Z])VERDICT\s*:\s*(?:{_BLOCK_WORDS})\b",
    re.ASCII | re.IGNORECASE,
)
_SLOT_CURSOR = re.compile(
    r"^VERDICT\s*:\s*"
    r"(PASS-WITH-NITS|PASS|CHANGES[ \t]+REQUESTED|DO[ \t]+NOT[ \t]+MERGE|"
    r"ISSUES[ \t]+FOUND|REQUEST[ \t]+CHANGES|NOT[ \t]+READY|REJECT|FAILED|"
    r"MODIFY|REVISE|FAIL|BLOCK)\b"
    r"[ \t]+@[ \t]*"
    r"([0-9A-Fa-f]{7,40})(?![0-9A-Fa-f])",
    re.ASCII | re.IGNORECASE,
)
_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_URL = re.compile(r"https?://\S+", re.ASCII | re.IGNORECASE)
_HTML_TAG = re.compile(r"<[^>\n]+>")
_TAG_OPEN = re.compile(r"<(?=[A-Za-z/!])")
_LOOKALIKE = str.maketrans(
    {
        "А": "A",
        "В": "B",
        "Е": "E",
        "К": "K",
        "М": "M",
        "Н": "H",
        "О": "O",
        "Р": "P",
        "С": "C",
        "Т": "T",
        "Х": "X",
        "а": "a",
        "е": "e",
        "о": "o",
        "р": "p",
        "с": "c",
        "х": "x",
        "у": "y",
        "Α": "A",
        "Β": "B",
        "Ε": "E",
        "Ζ": "Z",
        "Η": "H",
        "Ι": "I",
        "Κ": "K",
        "Μ": "M",
        "Ν": "N",
        "Ο": "O",
        "Ρ": "P",
        "Τ": "T",
        "Υ": "Y",
        "Χ": "X",
        "ο": "o",
        "ν": "v",
    }
)
_PREFIX_SPAN = re.compile(r"^([^:@(\s]+)\s*:\s*([^:@(\s]+)")
_SLOT = re.compile(
    r"^(?:REPLIT|GEMINI)\s*:\s*"
    r"(PASS-WITH-NITS|PASS|CHANGES[ \t]+REQUESTED|DO[ \t]+NOT[ \t]+MERGE|"
    r"ISSUES[ \t]+FOUND|REQUEST[ \t]+CHANGES|NOT[ \t]+READY|REJECT|FAILED|"
    r"MODIFY|REVISE|FAIL|BLOCK|APPROVED|APPROVE)\b"
    r"[ \t]+@[ \t]*"
    r"([0-9A-Fa-f]{7,40})(?![0-9A-Fa-f])",
    re.ASCII | re.IGNORECASE,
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
_CURSOR_FALLBACK = re.compile(
    r"^(`?)VERDICT: (PASS-WITH-NITS|PASS) @ ([0-9A-Fa-f]{40})\1$",
    re.ASCII,
)
_DITTO_MARKER = re.compile(
    r"^<!--\s*ditto-review-verdict:v1:([A-Za-z_]+)"
    r"(?::([0-9A-Fa-f]{7,40}))?\s*-->$",
    re.ASCII | re.IGNORECASE,
)
_PARA_VETO = re.compile(
    r"(?i)(?:do\s+not\s+merge|don['\u2019]t\s+merge|"
    r"not\s+ready\s+(?:to|for)\s+merge)",
    re.ASCII,
)


class Verdict(enum.Enum):
    PASS = "PASS"
    PASS_WITH_NITS = "PASS-WITH-NITS"
    BLOCK = "BLOCK"


_WORD = {
    "PASS": Verdict.PASS,
    "PASS-WITH-NITS": Verdict.PASS_WITH_NITS,
    "BLOCK": Verdict.BLOCK,
}


@dataclass(frozen=True)
class Result:
    conclusion: str
    title: str
    summary: str
    verdicts: dict
    unparseable: tuple
    shadow: dict | None = None


@dataclass
class _Pick:
    stamp: datetime
    item_id: int
    verdict: Verdict | None
    fallback: bool = False
    unparseable: tuple = ()


@dataclass
class _Seen:
    stamp: datetime
    item_id: int
    strict: bool
    fallback: bool = False


@dataclass
class _Hit:
    pass_verdict: Verdict | None = None
    pass_stamp: datetime | None = None
    block: bool = False
    block_stamp: datetime | None = None
    strict: bool = False
    touched: bool = False
    unparseable: list | None = None

    def __post_init__(self) -> None:
        if self.unparseable is None:
            self.unparseable = []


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


def _later(item: dict) -> datetime:
    created = _created(item)
    updated = _parse_time(item.get("updated_at"))
    stamps = [stamp for stamp in (created, updated) if stamp is not None]
    return max(stamps) if stamps else _EPOCH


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


def _join_split_tags(lines: list[str]) -> list[str]:
    """Join a split HTML tag only. A lone `<`, `a<b`, or `<3` stays text."""
    joined: list[str] = []
    skip = False
    for index, line in enumerate(lines):
        if skip:
            skip = False
            cut = line.find(">")
            joined.append("" if cut < 0 else line[cut + 1:])
            continue
        opener = _TAG_OPEN.search(line)
        if (
            opener
            and ">" not in line[opener.start():]
            and index + 1 < len(lines)
            and ">" in lines[index + 1]
        ):
            joined.append(line[: opener.start()])
            skip = True
            continue
        joined.append(line)
    return joined


def _fold_prefix(text: str) -> str:
    """Drop leftover look-alike letters so BERDICT still reads VERDICT."""
    span = _PREFIX_SPAN.match(text)
    if not span:
        return text
    prefix, word = span.group(1), span.group(2)
    rest = text[span.end():]
    folded_prefix = prefix
    compact = "".join(char for char in prefix.upper() if char.isalpha())
    for name in ("VERDICT", "REPLIT", "GEMINI"):
        if compact == name:
            break
        mapped = compact.replace("B", "V", 1) if name == "VERDICT" else compact
        stripped = compact.lstrip("B") if name == "VERDICT" else compact
        if stripped == name or mapped == name:
            folded_prefix = name
            break
        if len(compact) == len(name) + 1:
            for index in range(len(compact)):
                if compact[:index] + compact[index + 1:] == name:
                    folded_prefix = name
                    break
        if folded_prefix == name:
            break
    names = {
        "CHANGESREQUESTED": "CHANGES REQUESTED",
        "DONOTMERGE": "DO NOT MERGE",
        "ISSUESFOUND": "ISSUES FOUND",
        "REQUESTCHANGES": "REQUEST CHANGES",
        "NOTREADY": "NOT READY",
        "REJECT": "REJECT",
        "FAILED": "FAILED",
        "MODIFY": "MODIFY",
        "REVISE": "REVISE",
        "BLOCK": "BLOCK",
        "FAIL": "FAIL",
    }
    letters = "".join(
        char for char in word.upper() if char.isascii() and char.isalpha()
    )
    folded_word = word
    for candidate, spaced in names.items():
        if letters == candidate:
            folded_word = spaced
            break
    return f"{folded_prefix}: {folded_word}{rest}"


def _unescape_outside_code(text: str) -> str:
    """One html.unescape pass. Backtick code spans stay encoded."""
    parts: list[str] = []
    index = 0
    while index < len(text):
        start = text.find("`", index)
        if start < 0:
            parts.append(html.unescape(text[index:]))
            break
        parts.append(html.unescape(text[index:start]))
        end = text.find("`", start + 1)
        if end < 0:
            parts.append(html.unescape(text[start:]))
            break
        parts.append(text[start:end + 1])
        index = end + 1
    return "".join(parts)


def _normalise(line: str, *, unescape: bool = True) -> str:
    """Drop the wrappers a BLOCK line hides behind. Never used for a PASS."""
    text = unicodedata.normalize("NFKC", line)
    cleaned: list[str] = []
    for char in text:
        category = unicodedata.category(char)
        if category == "Cf":
            continue
        if category == "Zs" or char.isspace():
            cleaned.append(" ")
            continue
        cleaned.append(char)
    text = "".join(cleaned)
    if unescape:
        text = _unescape_outside_code(text)
    text = text.replace("<!--", " ").replace("-->", " ")
    text = _HTML_TAG.sub(" ", text)
    text = _LINK.sub(r"\1", text)
    text = _URL.sub(" ", text)
    stripped: list[str] = []
    for index, char in enumerate(text):
        if char in "*`~":
            continue
        if char == "_":
            before = index > 0 and text[index - 1].isalnum()
            after = index + 1 < len(text) and text[index + 1].isalnum()
            if not (before and after):
                continue
        stripped.append(char)
    text = "".join(stripped)
    previous = None
    while text != previous:
        previous = text
        text = text.strip(" >")
        text = _LEAD.sub("", text)
    text = " ".join(text.split())
    span = _PREFIX_SPAN.match(text)
    if span:
        prefix = span.group(1).translate(_LOOKALIKE)
        word = span.group(2).translate(_LOOKALIKE)
        text = f"{prefix}: {word}{text[span.end():]}"
    return _fold_prefix(text)


def _strict_owner_line(line: str) -> bool:
    return bool(_OWNER_PASS.match(line) or _OWNER_STRICT_BLOCK.match(line))


def _leading_indexes(lines: list[str]) -> set[int]:
    """Strict owner lines from raw line 1. A blank or any other line ends the block."""
    indexes: set[int] = set()
    for index, line in enumerate(lines):
        if line.strip(" \t") == "" or not _strict_owner_line(line):
            break
        indexes.add(index)
    return indexes


def _binds_head(token: str | None, head: str) -> bool:
    if not token:
        return False
    folded = token.lower()
    if not 7 <= len(folded) <= 40 or any(char not in _HEX for char in folded):
        return False
    return head.lower().startswith(folded)


def _is_head(token: str | None, head: str) -> bool:
    return bool(token) and len(token) == 40 and token.lower() == head.lower()


def _slot_sha(unwrapped: str, cursor: bool = False) -> str | None:
    match = _SLOT_CURSOR.search(unwrapped) if cursor else _SLOT.search(unwrapped)
    return match.group(2) if match else None


def _off_head(normal: str, raw: str, head: str, *, cursor: bool = False) -> bool:
    """True when the slot SHA names another commit and the line does not name head."""
    slot = _slot_sha(normal, cursor=cursor)
    if not slot:
        return False
    if _binds_head(slot, head):
        return False
    if any(_binds_head(token, head) for token in _HEX_TOKEN.findall(raw)):
        return False
    if any(_binds_head(token, head) for token in _HEX_TOKEN.findall(normal)):
        return False
    return True


def _line_has_sha(raw: str, unwrapped: str, head: str) -> bool:
    slot = _slot_sha(unwrapped)
    if slot:
        return _binds_head(slot, head)
    return any(_binds_head(token, head) for token in _HEX_TOKEN.findall(raw))


def _block_normals(line: str) -> tuple[str, ...]:
    encoded = _normalise(line, unescape=False)
    decoded = _normalise(line, unescape=True)
    if encoded == decoded:
        return (encoded,)
    return (encoded, decoded)


def _veto_hit(
    raw_lines: list[str], joined: list[str], regions: list[str | None]
) -> bool:
    for lines in (raw_lines, joined):
        for unescape in (False, True):
            kept = [
                _normalise(line, unescape=unescape)
                for line, region in zip(lines, regions)
                if region not in {"closed", "quote"}
            ]
            if _PARA_VETO.search("\n".join(kept)):
                return True
    return False


def _detail(role: str, line: str) -> str:
    text = line.strip()
    if len(text) > 160:
        text = text[:160]
    return f"{role}: {text}"


def _hit(hits: dict[str, _Hit], role: str) -> _Hit:
    if role not in hits:
        hits[role] = _Hit()
    return hits[role]


def _owner_read(item: dict, head: str, head_at: datetime | None) -> list[tuple]:
    raw_lines = _raw_lines(item.get("body") or "")
    joined = _join_split_tags(raw_lines)
    regions = _regions(raw_lines)
    comments = _comment_open_before(raw_lines)
    leading = _leading_indexes(raw_lines)
    created = _created(item)
    later = _later(item)
    hits: dict[str, _Hit] = {}
    for index, raw in enumerate(raw_lines):
        if index >= len(regions) or regions[index] in {"closed", "quote"}:
            continue
        raw_pass = _OWNER_PASS.match(raw)
        if raw_pass and _is_head(raw_pass.group(3), head):
            eligible = (
                index in leading
                and regions[index] != "unclosed"
                and not comments[index]
            )
            if eligible:
                if _after(created, head_at):
                    role = raw_pass.group(1).lower()
                    hit = _hit(hits, role)
                    hit.pass_verdict = _WORD[raw_pass.group(2)]
                    hit.pass_stamp = created or _EPOCH
                    hit.strict = True
                    hit.touched = True
                continue
        forms = [raw]
        if index < len(joined) and joined[index] != raw:
            forms.append(joined[index])
        found = False
        for line in forms:
            if found:
                break
            for normal in _block_normals(line):
                if _off_head(normal, line, head):
                    continue
                if ">" in normal:
                    normal = _normalise(normal.replace(">", " "))
                loose = _LOOSE_OWNER.match(normal)
                exact = _EXACT_OWNER.match(normal)
                if loose:
                    if _line_has_sha(line, normal, head) or _after(later, head_at):
                        named = _LOOSE_OWNER_ROLE.match(normal) or exact
                        role = named.group(1).lower() if named else "replit"
                        hit = _hit(hits, role)
                        hit.block = True
                        hit.block_stamp = later
                        hit.touched = True
                        if _OWNER_STRICT_BLOCK.match(line):
                            hit.strict = True
                        elif exact:
                            hit.unparseable.append(_detail(role, line))
                        found = True
                    break
                if not exact:
                    continue
                if not _line_has_sha(line, normal, head) and not _after(
                    later, head_at
                ):
                    continue
                role = exact.group(1).lower()
                hit = _hit(hits, role)
                hit.block = True
                hit.block_stamp = later
                hit.touched = True
                hit.unparseable.append(_detail(role, line))
                found = True
                break
    if _veto_hit(raw_lines, joined, regions):
        for hit in hits.values():
            if hit.pass_verdict is not None:
                hit.block = True
                hit.block_stamp = later
    found = []
    for role, hit in hits.items():
        if not hit.touched:
            continue
        if hit.block:
            found.append(
                (
                    role,
                    Verdict.BLOCK,
                    hit.block_stamp or later,
                    hit.strict,
                    tuple(hit.unparseable or ()),
                )
            )
        elif hit.pass_verdict is not None:
            found.append(
                (role, hit.pass_verdict, hit.pass_stamp or _EPOCH, True, ())
            )
    return found


def _header_index(lines: list[str]) -> int | None:
    """First non-blank line after any run of leading automation headers."""
    for index, line in enumerate(lines):
        if line.strip(" \t") == "":
            continue
        if _CURSOR_HEADER.match(line):
            continue
        return index
    return None


def _parse_cursor(body: str, head: str) -> tuple[Verdict | None, bool, bool]:
    raw_lines = _raw_lines(body)
    joined = _join_split_tags(raw_lines)
    regions = _regions(raw_lines)
    comments = _comment_open_before(raw_lines)
    header_at = _header_index(raw_lines)
    header: Verdict | None = None
    fallback: Verdict | None = None
    blocked = False
    for index, raw in enumerate(raw_lines):
        if index >= len(regions) or regions[index] in {"closed", "quote"}:
            continue
        forms = [raw]
        if index < len(joined) and joined[index] != raw:
            forms.append(joined[index])
        for line in forms:
            for normal in _block_normals(line):
                if _off_head(normal, line, head, cursor=True):
                    continue
                if _LOOSE_CURSOR.search(normal):
                    blocked = True
        if comments[index] or regions[index] == "unclosed":
            continue
        if index == header_at:
            passed = _CURSOR_PASS.match(raw)
            if passed and _is_head(passed.group(2), head):
                header = _WORD[passed.group(1)]
        wrapped = _CURSOR_FALLBACK.match(raw)
        if (
            wrapped
            and wrapped.group(1) == "`"
            and _is_head(wrapped.group(3), head)
            and fallback is None
        ):
            fallback = _WORD[wrapped.group(2)]
    veto = _veto_hit(raw_lines, joined, regions)
    has_strict = header is not None or blocked
    if blocked or veto:
        return Verdict.BLOCK, has_strict, False
    if header is not None:
        return header, True, False
    return None, False, fallback is not None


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


def _note_seen(
    seen: dict,
    role: str,
    stamp: datetime,
    item_id: int,
    strict: bool,
    fallback: bool = False,
) -> None:
    current = seen.get(role)
    if current is None or (stamp, item_id) >= (current.stamp, current.item_id):
        seen[role] = _Seen(stamp, item_id, strict, fallback)


def _set_pick(
    picks: dict,
    role: str,
    stamp: datetime,
    item_id: int,
    verdict: Verdict | None,
    *,
    fallback: bool = False,
    unparseable: tuple = (),
) -> None:
    current = picks.get(role)
    new = _Pick(stamp, item_id, verdict, fallback, unparseable)
    if current is None or stamp > current.stamp:
        picks[role] = new
        return
    if stamp < current.stamp:
        return
    if verdict is Verdict.BLOCK and current.verdict is not Verdict.BLOCK:
        picks[role] = new
        return
    if current.verdict is Verdict.BLOCK and verdict is not Verdict.BLOCK:
        return
    if item_id >= current.item_id:
        picks[role] = new


def _set_none(picks: dict, role: str, stamp: datetime, item_id: int) -> None:
    current = picks.get(role)
    if current is None:
        picks[role] = _Pick(stamp, item_id, None)
        return
    if stamp < current.stamp or (
        stamp == current.stamp and item_id < current.item_id
    ):
        return
    if current.verdict is Verdict.BLOCK:
        return
    picks[role] = _Pick(stamp, item_id, None)


def _apply_bot(picks: dict, seen: dict, item: dict, head: str) -> None:
    login = _login(item)
    role = "cursor" if login == CURSOR_LOGIN else "ditto"
    body = item.get("body") or ""
    state = (item.get("state") or "").upper()
    stamp = _created(item) or _EPOCH
    item_id = int(item.get("id") or 0)
    if role == "cursor":
        verdict, strict, fallback = _parse_cursor(body, head)
    else:
        verdict, strict, fallback = _parse_ditto(body, head)
    if state == "CHANGES_REQUESTED":
        verdict = Verdict.BLOCK
        fallback = False
    _note_seen(seen, role, stamp, item_id, strict, fallback)
    if verdict is None:
        _set_none(picks, role, stamp, item_id)
        return
    _set_pick(
        picks,
        role,
        stamp,
        item_id,
        verdict,
        fallback=fallback,
        unparseable=(),
    )


def evaluate(
    items: list[dict], head_sha: str, head_committed_at: str | None = None
) -> Result:
    """Newest head-bound verdict per reviewer. Fail closed on a bad owner line."""
    head = (head_sha or "").strip()
    head_at = _parse_time(head_committed_at)
    picks: dict[str, _Pick] = {}
    seen: dict[str, _Seen] = {}
    for item in items or []:
        if (item.get("state") or "").upper() == "DISMISSED":
            continue
        login = _login(item)
        body = item.get("body") or ""
        if login == OWNER_LOGIN:
            if "commit_id" in item or not _owner_allowed(item):
                continue
            item_id = int(item.get("id") or 0)
            for role, verdict, stamp, strict, unparseable in _owner_read(
                item, head, head_at
            ):
                _note_seen(seen, role, _later(item), item_id, strict)
                _set_pick(
                    picks,
                    role,
                    stamp,
                    item_id,
                    verdict,
                    unparseable=unparseable,
                )
            continue
        if login not in {CURSOR_LOGIN, DITTO_LOGIN}:
            continue
        commit_id = item.get("commit_id")
        state = (item.get("state") or "").upper()
        if (
            commit_id
            and _commit_is_head(commit_id, head)
            and state == "CHANGES_REQUESTED"
        ):
            _apply_bot(picks, seen, item, head)
            continue
        if _stale(body):
            continue
        if not commit_id or not _commit_is_head(commit_id, head):
            continue
        if not body.strip() and state in {"APPROVED", "COMMENTED"}:
            continue
        _apply_bot(picks, seen, item, head)
    return _finish(head, picks, seen)


def _finish(head: str, picks: dict[str, _Pick], seen: dict[str, _Seen]) -> Result:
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
    unparseable: list[str] = []
    for role in ROLES:
        pick = active.get(role)
        if pick and pick.verdict is Verdict.BLOCK:
            unparseable.extend(pick.unparseable)
    shadow = {}
    for role in ROLES:
        pick = picks.get(role)
        item = seen.get(role)
        shadow[role] = {
            "pending_no_review": item is None,
            "pending_no_strict_line": item is not None and not item.strict,
            "unparseable": bool(
                pick and pick.verdict is Verdict.BLOCK and pick.unparseable
            ),
            "fallback_pass": bool(role == "cursor" and item and item.fallback),
        }
    reasons = [f"{role}: newest review has no verdict" for role in cleared]
    parts: list[str] = []
    if unparseable:
        parts.append("unparseable verdict line")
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
    return Result(
        conclusion, title, "\n".join(lines), verdicts, tuple(unparseable), shadow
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


def format_report(rows: list[dict]) -> tuple[str, int]:
    header = (
        "pr\tstate\tmerged_at\thead\tconclusion\ttitle\t"
        "replit\tgemini\tcursor\tditto\tunparseable"
    )
    lines = [header]
    unparseable_n = 0
    waiting_gemini = 0
    no_ditto = 0
    counts = {"success": 0, "failure": 0, "in_progress": 0}
    nits = 0
    role_counts = {
        role: {
            "pass": 0,
            "pass_with_nits": 0,
            "block": 0,
            "pending_no_review": 0,
            "pending_no_strict_line": 0,
            "unparseable": 0,
            "fallback_pass": 0,
        }
        for role in ROLES
    }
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
            if info.get("pending_no_review"):
                bucket["pending_no_review"] += 1
            if info.get("pending_no_strict_line"):
                bucket["pending_no_strict_line"] += 1
            if info.get("unparseable"):
                bucket["unparseable"] += 1
            if info.get("fallback_pass"):
                bucket["fallback_pass"] += 1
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
    lines.append(f"# gate unparseable-replit-cursor-ditto={unparseable_n}")
    lines.append(f"# all_four_pass={all_four}/{total} ({percent}%)")
    lines.append(f"# pass_with_nits={nits}")
    for role in ROLES:
        bucket = role_counts[role]
        line = (
            f"# role={role} pass={bucket['pass']} "
            f"pass_with_nits={bucket['pass_with_nits']} block={bucket['block']} "
            f"pending_no_review={bucket['pending_no_review']} "
            f"pending_no_strict_line={bucket['pending_no_strict_line']} "
            f"unparseable={bucket['unparseable']}"
        )
        if role == "cursor":
            line += f" fallback_pass={bucket['fallback_pass']}"
        lines.append(line)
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
