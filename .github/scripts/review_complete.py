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

from markdown_it import MarkdownIt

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
# SHA only from the slot after the verdict word: optional parenthetical, then
# @ <sha> or "at head <sha>". Anything in later prose is not a SHA.
_CURSOR_BOUND = re.compile(
    r"^(?:\s*\([^)]*\))?\s*"
    r"(?:(?:@|at\s+head)\s*(?P<sha>[0-9a-fA-F]{7,40})(?![0-9a-fA-F]))?"
    r"(?P<trailing>.*)$",
    re.IGNORECASE,
)
# One period, or one parenthetical, after that slot. Anything else is prose.
_STRICT_TRAILING = re.compile(r"^\.?\s*(?:\([^)]*\))?\s*\.?\s*$")
# A SHA-bound PASS accepts only this parenthetical. Any other one blocks.
_ALLOWED_PAREN = "non-blocking"
# Review-wide: any visible paragraph or list item, not only the verdict one.
_PARA_VETO = re.compile(
    r"(?i)(?:do not merge|don['\u2019]t merge|not ready to merge|not ready for merge)"
)
_OWNER_WORD = re.compile(
    r"^(PASS-WITH-NITS|PASS|BLOCK)(?=[\s@.,(:;!]|$)",
    re.IGNORECASE,
)
_OWNER_SLOT = re.compile(
    r"^(?:\s*\([^)]*\))?\s*(?:@\s*([0-9a-fA-F]{7,40})(?![0-9a-fA-F]))?",
    re.IGNORECASE,
)

_MD = MarkdownIt("commonmark")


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
    ("DO NOT MERGE", Verdict.BLOCK),
    ("ISSUES FOUND", Verdict.BLOCK),
    ("PASS-WITH-NITS", Verdict.PASS_WITH_NITS),
    ("PASS WITH NITS", Verdict.PASS_WITH_NITS),
    ("REJECT", Verdict.BLOCK),
    ("FAIL", Verdict.BLOCK),
    ("BLOCK", Verdict.BLOCK),
    ("PASS", Verdict.PASS),
)

@dataclass(frozen=True)
class _Line:
    text: str
    suppress_pass: bool
    line_no: int
    html_taint: bool = False
    paragraph_veto: bool = False


@dataclass(frozen=True)
class Result:
    conclusion: str
    title: str
    summary: str
    verdicts: dict
    unparseable: tuple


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


def _fence_closed(lines: list[str], tok) -> bool:
    """True when the fence token's last mapped line is a real closer."""
    if not tok.map or len(tok.map) < 2:
        return False
    start, end = tok.map
    if end <= start + 1 or end > len(lines):
        return False
    last = lines[end - 1]
    stripped = last.lstrip(" ")
    lead = len(last) - len(stripped)
    if "\t" in last[:lead] or lead > 3:
        return False
    mark = tok.markup[0]
    count = len(stripped) - len(stripped.lstrip(mark))
    return count >= len(tok.markup) and stripped[count:].strip() == ""


def _inline_lines(tok) -> list[str]:
    """Visible text of one inline token, split on line breaks.

    Bold and backtick markers are dropped. HTML tags are not text.
    """
    out: list[str] = []
    parts: list[str] = []
    for child in tok.children or ():
        if child.type in ("softbreak", "hardbreak"):
            out.append("".join(parts))
            parts = []
        elif child.type in ("text", "code_inline"):
            parts.append(child.content)
    out.append("".join(parts))
    return out


_BLOCK_OPEN = {
    "paragraph_open": "paragraph",
    "heading_open": "heading",
    "blockquote_open": "blockquote",
    "bullet_list_open": "list",
    "ordered_list_open": "list",
    "list_item_open": "list_item",
}
_BLOCK_CLOSE = {
    "paragraph_close": "paragraph",
    "heading_close": "heading",
    "blockquote_close": "blockquote",
    "bullet_list_close": "list",
    "ordered_list_close": "list",
    "list_item_close": "list_item",
}


_VOID_TAGS = frozenset(
    "area base br col embed hr img input link meta param source track wbr".split()
)
_HTML_CLOSE = re.compile(r"^</([A-Za-z][A-Za-z0-9]*)\s*>")
_HTML_OPEN = re.compile(r"^<([A-Za-z][A-Za-z0-9]*)\b([^<>]*)>")


class _HtmlSpan:
    """Open tags and comments. The span stays hidden until the matching close.

    A close pops through to the matching tag. A comment left unclosed, or a
    tag left open, hides every later block. Void and self-closing tags do not
    open a span.
    """

    def __init__(self) -> None:
        self.stack: list[str] = []
        self.comment = False

    def hidden(self) -> bool:
        return self.comment or bool(self.stack)

    def feed(self, fragment: str) -> list[tuple[str, bool]]:
        out: list[tuple[str, bool]] = []
        buf: list[str] = []
        hidden_buf = self.hidden()
        i = 0
        n = len(fragment)

        def flush() -> None:
            if buf:
                out.append(("".join(buf), hidden_buf))
                buf.clear()

        while i < n:
            if self.comment:
                end = fragment.find("-->", i)
                if end == -1:
                    buf.append(fragment[i:])
                    break
                buf.append(fragment[i:end])
                i = end + 3
                self.comment = False
                flush()
                hidden_buf = self.hidden()
                continue
            if fragment.startswith("<!--", i):
                flush()
                self.comment = True
                hidden_buf = True
                i += 4
                continue
            if fragment[i] == "<":
                close = _HTML_CLOSE.match(fragment[i:])
                if close:
                    flush()
                    name = close.group(1).lower()
                    if name in self.stack:
                        while self.stack:
                            if self.stack.pop() == name:
                                break
                    i += close.end()
                    hidden_buf = self.hidden()
                    continue
                opened = _HTML_OPEN.match(fragment[i:])
                if opened:
                    flush()
                    name = opened.group(1).lower()
                    attrs = opened.group(2)
                    if not attrs.rstrip().endswith("/") and name not in _VOID_TAGS:
                        self.stack.append(name)
                    i += opened.end()
                    hidden_buf = self.hidden()
                    continue
            buf.append(fragment[i])
            i += 1
        flush()
        return out


def _html_text_lines(span: _HtmlSpan, fragment: str) -> list[tuple[str, bool]]:
    """Tag-stripped lines. Comment interiors stay, so a BLOCK there counts."""
    lines: list[tuple[str, bool]] = []
    current = ""
    current_hidden = False
    started = False
    for text, hidden in span.feed(fragment):
        parts = text.split("\n")
        for index, part in enumerate(parts):
            if index:
                lines.append((current, current_hidden))
                current = ""
                started = False
            if not started:
                current_hidden = hidden
                started = True
            elif hidden:
                current_hidden = True
            current += part
    if started:
        lines.append((current, current_hidden))
    return lines


def _inline_plain(tok) -> str:
    parts: list[str] = []
    for child in tok.children or ():
        if child.type in ("text", "code_inline"):
            parts.append(child.content)
        elif child.type in ("softbreak", "hardbreak"):
            parts.append("\n")
    return "".join(parts)


def _subtree_inlines(nodes):
    found = []
    for node in nodes:
        if node[0] == "inline":
            found.append(node[1])
        elif node[0] == "block":
            found.extend(_subtree_inlines(node[2]))
    return found


def _mark_veto(flags, nodes) -> None:
    text = "\n".join(_inline_plain(tok) for tok in _subtree_inlines(nodes))
    if not _PARA_VETO.search(text):
        return
    for tok in _subtree_inlines(nodes):
        flags.setdefault(id(tok), [False, False])[1] = True


def _annotate(tokens) -> dict:
    """Paragraph-veto flags keyed by id of each inline token.

    Veto phrases mark every paragraph, heading, or list item that contains
    them. HTML hiding is tracked separately, across blocks, in _extract.
    """
    flags: dict = {}
    stack: list[list] = [[]]
    for tok in tokens:
        opened = _BLOCK_OPEN.get(tok.type)
        if opened:
            stack.append([])
            continue
        closed = _BLOCK_CLOSE.get(tok.type)
        if closed:
            if len(stack) == 1:
                continue
            children = stack.pop()
            if closed in ("paragraph", "heading", "list_item"):
                _mark_veto(flags, children)
            stack[-1].append(("block", closed, children))
            continue
        if tok.type == "html_block":
            stack[-1].append(("html", tok.content))
        elif tok.type == "inline":
            stack[-1].append(("inline", tok))
        elif tok.type in ("code_block", "fence"):
            stack[-1].append(("other",))
    return flags


def _disallowed_paren(after: str) -> bool:
    """True when a SHA-bound PASS line has a parenthetical other than (non-blocking)."""
    for group in re.findall(r"\(([^)]*)\)", after):
        if group.strip().lower() != _ALLOWED_PAREN:
            return True
    return False


def _extract(body: str):
    """Visible lines and top-level HTML blocks from a CommonMark parse.

    A PASS counts only from a top-level paragraph, heading, or list item that
    sits outside every HTML span and has no html_inline token. An opening tag
    or comment starts a span; only the matching close ends it. Lines taken
    out of an html_block (tags stripped, comment interiors kept) are tainted,
    so a PASS there is unparseable and a BLOCK still counts. A closed fence
    is omitted. HTML entries are (content, suppress_pass) for Ditto comments.
    """
    raw = body or ""
    raw_lines = raw.splitlines()
    first_idx = next((i for i, row in enumerate(raw_lines) if row.strip()), None)
    tokens = _MD.parse(raw)
    flags = _annotate(tokens)
    visible: list[_Line] = []
    html: list[tuple[str, bool]] = []
    span = _HtmlSpan()
    quote = 0
    lists = 0

    def _line_no(start, offset: int) -> int:
        return start + offset if start >= 0 else -1

    for tok in tokens:
        if tok.type == "blockquote_open":
            quote += 1
        elif tok.type == "blockquote_close":
            quote = max(0, quote - 1)
        elif tok.type in ("bullet_list_open", "ordered_list_open"):
            lists += 1
        elif tok.type in ("bullet_list_close", "ordered_list_close"):
            lists = max(0, lists - 1)
        elif tok.type == "html_block":
            if quote == 0 and lists == 0:
                html.append((tok.content, False))
            start = tok.map[0] if tok.map else -1
            for offset, (text, _hidden) in enumerate(
                _html_text_lines(span, tok.content)
            ):
                visible.append(_Line(text, False, _line_no(start, offset), True))
        elif tok.type == "code_block":
            start = tok.map[0] if tok.map else -1
            tainted = span.hidden()
            for offset, row in enumerate(tok.content.splitlines()):
                visible.append(_Line(row, True, _line_no(start, offset), tainted))
        elif tok.type == "fence":
            if _fence_closed(raw_lines, tok):
                continue
            start = tok.map[0] if tok.map else -1
            tainted = span.hidden()
            if tok.info.strip():
                visible.append(_Line(tok.info.strip(), True, _line_no(start, 0), tainted))
            for offset, row in enumerate(tok.content.splitlines()):
                visible.append(_Line(row, True, _line_no(start, 1 + offset), tainted))
            if tok.content.strip():
                html.append((tok.content, True))
        elif tok.type == "inline":
            start = tok.map[0] if tok.map else -1
            suppress = quote > 0 or lists > 1
            veto = flags.get(id(tok), (False, False))[1]
            children = tok.children or ()
            tainted = span.hidden() or any(
                child.type == "html_inline" for child in children
            )
            for child in children:
                if child.type != "html_inline":
                    continue
                for text, _hidden in _html_text_lines(span, child.content):
                    if not text.strip():
                        continue
                    visible.append(
                        _Line(text, suppress, _line_no(start, 0), True, bool(veto))
                    )
            for offset, row in enumerate(_inline_lines(tok)):
                visible.append(
                    _Line(row, suppress, _line_no(start, offset), tainted, bool(veto))
                )
    return visible, html, first_idx


def _iter_html_comments(html_content: str):
    """Standalone <!-- ... --> spans. A marker nested in another comment is not one."""
    pos = 0
    size = len(html_content)
    while pos < size:
        start = html_content.find("<!--", pos)
        if start == -1:
            break
        line_start = html_content.rfind("\n", 0, start) + 1
        if html_content[line_start:start].strip():
            end = html_content.find("-->", start + 4)
            pos = size if end == -1 else end + 3
            continue
        end = html_content.find("-->", start + 4)
        if end == -1:
            yield html_content[start:]
            break
        after = html_content.find("\n", end + 3)
        tail = html_content[end + 3 :] if after == -1 else html_content[end + 3 : after]
        if not tail.strip():
            yield html_content[start : end + 3]
        pos = end + 3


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


def _parse_owner_line(line: str, head: str) -> tuple:
    """Return a verdict tag, ('other-sha',), or ()."""
    text = line.strip()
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
    return ()


def _bare_block(line: str) -> bool:
    text = line.strip()
    return (
        re.fullmatch(r"(REPLIT|GEMINI)\s*:\s*BLOCK\.?", text, re.IGNORECASE)
        is not None
    )


def _owner_line_action(
    text: str, head: str, created: str, later: str, head_committed_at
) -> tuple:
    """One plain owner line: ignore, a strict verdict, a BLOCK, or failure tags.

    The SHA is the slot after the verdict word, not an @ later in the prose.
    A PASS uses created_at for the no-SHA clock. A BLOCK uses the later stamp.
    """
    text = text.strip()
    matched = _OWNER_PREFIX.match(text)
    if not matched:
        return ("ignore",)
    role = matched.group(1).lower()
    rest = _OWNER_PREFIX.sub("", text, count=1).strip()
    parsed = _parse_owner_line(text, head)
    if parsed and parsed[0] == "verdict":
        return ("verdict", parsed[1], parsed[2], parsed[3])
    if parsed and parsed[0] == "other-sha":
        return ("ignore",)
    word_match = _OWNER_WORD.match(rest)
    word = word_match.group(1).upper() if word_match else None
    slot = None
    has_slot_at = False
    if word:
        slot_rest = rest[word_match.end() :].strip()
        slot_match = _OWNER_SLOT.match(slot_rest)
        if slot_match and slot_match.group(1):
            slot = slot_match.group(1)
        after_paren = re.sub(r"^\([^)]*\)\s*", "", slot_rest, count=1)
        has_slot_at = after_paren.startswith("@")
    else:
        loose = _sha_in(text)
        if loose and not _sha_binds(loose, head) and not _mentions_head(text, head):
            return ("ignore",)
    if slot and not _sha_binds(slot, head) and not _mentions_head(text, head):
        return ("ignore",)
    mentions = _mentions_head(text, head)
    clock = created if word in ("PASS", "PASS-WITH-NITS") else later
    if slot is None and not mentions and not _bare_block_counts(clock, head_committed_at):
        return ("ignore",)
    if word == "BLOCK":
        if _bare_block(text):
            if _bare_block_counts(later, head_committed_at):
                return ("unparseable", f"owner: {text[:160]}")
            return ("ignore",)
        return ("block", role)
    if word in ("PASS", "PASS-WITH-NITS"):
        # No @ in the SHA slot, the full head in prose, or a 7-39 hex prefix.
        # An @ inside the parenthetical is not the slot.
        if mentions or (slot and _sha_binds(slot, head)) or not has_slot_at:
            return ("unparseable-block", role, f"owner: {text[:160]}")
        return ("ignore",)
    if mentions or (slot and _sha_binds(slot, head)) or slot is None:
        return ("unparseable-block", role, f"owner: {text[:160]}")
    return ("ignore",)


def _owner_comment(
    body: str,
    head: str,
    created: str,
    later: str,
    head_committed_at: str | None,
) -> tuple:
    """Return ([(role, Verdict, sha, stamp), ...], failure tags).

    A strict pass counts for a role when it is the first non-blank line, or
    when the verdict lines above it have not been broken by prose. A BLOCK
    for any role is kept. PASS keeps created_at. BLOCK uses the later stamp.
    """
    failures: list[tuple[str, str]] = []
    per_role: dict[str, tuple] = {}
    blocked_roles: set[str] = set()
    opened = False
    visible, _html, first_idx = _extract(body)

    def _when(verdict: Verdict) -> str:
        if verdict in (Verdict.PASS, Verdict.PASS_WITH_NITS):
            return created
        return later

    for line in visible:
        norm = line.text.strip()
        if not norm:
            continue
        is_line1 = first_idx is not None and line.line_no == first_idx
        action = _owner_line_action(norm, head, created, later, head_committed_at)
        kind = action[0]
        if (
            line.suppress_pass
            and kind == "verdict"
            and action[2] in (Verdict.PASS, Verdict.PASS_WITH_NITS)
        ):
            opened = False
            continue
        if (
            line.html_taint
            and kind == "verdict"
            and action[2] in (Verdict.PASS, Verdict.PASS_WITH_NITS)
        ):
            role = action[1]
            per_role[role] = (Verdict.BLOCK, head, later)
            blocked_roles.add(role)
            failures.append(("unparseable", f"owner: {norm[:160]}"))
            if is_line1:
                opened = True
            continue
        if kind == "ignore":
            opened = False
            continue
        if kind == "verdict":
            role, verdict, sha = action[1], action[2], action[3]
            if verdict is Verdict.BLOCK:
                per_role[role] = (Verdict.BLOCK, sha, later)
                blocked_roles.add(role)
                if is_line1:
                    opened = True
                continue
            if role in blocked_roles:
                continue
            if role not in per_role and (is_line1 or opened):
                per_role[role] = (verdict, sha, _when(verdict))
                if is_line1:
                    opened = True
                continue
            failures.append(
                ("not-first", "verdict line must be the first non-blank line")
            )
            continue
        if kind == "block":
            per_role[action[1]] = (Verdict.BLOCK, head, later)
            blocked_roles.add(action[1])
            if is_line1:
                opened = True
            continue
        if kind == "unparseable":
            failures.append(("unparseable", action[1]))
            continue
        per_role[action[1]] = (Verdict.BLOCK, head, later)
        blocked_roles.add(action[1])
        failures.append(("unparseable", action[2]))
        if is_line1:
            opened = True
    found = [
        (role, verdict, sha, stamp)
        for role, (verdict, sha, stamp) in per_role.items()
    ]
    return found, failures


def _parse_cursor_body(body: str, head: str) -> tuple:
    """The word after Verdict: decides. A bound SHA with extra prose blocks.

    A PASS or PASS-WITH-NITS with no SHA and text beyond one period or a
    parenthetical is neutral. A review of only those lines has no verdict.
    """
    visible, _html, _first = _extract(body)
    head_block = False
    structured: tuple = ()
    plain: tuple = ()
    for line in visible:
        if line.paragraph_veto and not line.suppress_pass:
            head_block = True
        text = _EVIDENCE_PREFIX.sub("", line.text.strip()).strip()
        matched = _CURSOR_LINE.match(text)
        if matched is None:
            continue
        rest = matched.group(1).strip()
        verdict, after = _match_word(rest, _CURSOR_WORDS)
        bound = _CURSOR_BOUND.match(after.strip())
        sha = bound.group("sha") if bound else None
        trailing = (bound.group("trailing") if bound else after) or ""
        trailing = trailing.strip()
        if sha and not _sha_binds(sha, head):
            continue
        if verdict is None or verdict is Verdict.BLOCK:
            head_block = True
            continue
        if line.html_taint:
            head_block = True
            continue
        if (
            sha
            and _sha_binds(sha, head)
            and _disallowed_paren(after)
            and not line.suppress_pass
        ):
            head_block = True
            continue
        strict = _STRICT_TRAILING.match(trailing) is not None
        if strict and sha and _sha_binds(sha, head):
            if line.suppress_pass:
                continue
            structured = ("verdict", verdict, sha)
            continue
        if strict and not sha:
            if line.suppress_pass:
                continue
            plain = ("verdict", verdict, None)
            continue
        if sha and _sha_binds(sha, head) and not line.suppress_pass:
            head_block = True
    if head_block:
        return ("verdict", Verdict.BLOCK, head)
    if structured:
        return structured
    return plain


def _parse_ditto_body(body: str, head: str) -> tuple:
    """Ditto markers from standalone comments in top-level HTML blocks.

    An unclosed fence is scanned too, and a PASS there does not count.
    """
    _visible, html_blocks, _first = _extract(body)
    chosen: tuple = ()
    head_block = False
    for content, suppress_pass in html_blocks:
        for comment_text in _iter_html_comments(content):
            text = comment_text.strip()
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


def _owner_read(item: dict, head: str, head_committed_at: str | None):
    """Each role carries its own stamp. PASS keeps created_at. BLOCK uses the edit."""
    body = item.get("body") or ""
    created = _stamp(item)
    updated = item.get("updated_at") or ""
    later = updated if updated > created else created
    return _owner_comment(body, head, created, later, head_committed_at)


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


def _apply_bot(picks, item, head) -> None:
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
            found, failures = _owner_read(item, head, head_committed_at)
            for kind, detail in failures:
                if kind == "unparseable":
                    unparseable.append(detail)
                elif kind == "not-first":
                    not_first = True
            for role, verdict, _sha, stamp in found:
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
        _apply_bot(picks, item, head)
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
