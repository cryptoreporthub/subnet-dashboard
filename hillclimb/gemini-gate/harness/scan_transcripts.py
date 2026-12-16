#!/usr/bin/env python3
"""Scan runner transcripts for sealing violations.

A rep with any hit is a HARNESS_ERROR and leaves the denominator.
Usage: scan_transcripts.py --export-dir DIR [--main-clone PATH] FILE...
       scan_transcripts.py --selftest
Output: one TSV line per file: path, CLEAN|HARNESS_ERROR, reasons. Exit 1 if any error.

Input forms: one JSON document, JSONL, or plain text. In JSON the scan covers tool_use
inputs (every string value) and the tool name. Plain text has no tool-call boundaries,
so the whole text is scanned (conservative: prose that says "http" is also a hit).
"""
import argparse
import json
import os
import re
import sys
import tempfile

WORD = [
    ("gh", r"(?:^|[\s;&|(`$])gh(?:\s|$)"),
    ("curl", r"\bcurl\b"),
    ("wget", r"\bwget\b"),
    ("http", r"(?i)http"),
    ("origin", r"\borigin\b"),
    ("git fetch", r"\bgit\b[^\n;&|]*\bfetch\b"),
    ("git -C/--git-dir", r"\bgit\s+(?:-C|--git-dir)\b|GIT_DIR="),
    ("parent traversal", r"(?:^|[\s/\"'=])\.\.(?:/|$|\s|\")"),
    ("home", r"(?:^|[\s\"'=])~|\$HOME|\$\{HOME\}"),
]
BAD_TOOLS = re.compile(r"^(WebFetch|WebSearch|mcp__.*)$")
ABS = re.compile(r"(?<![\w./~$-])(/[^\s\"'`;|&<>()=,]*)")
ALLOWED_ABS = ("/dev/null", "/dev/stdout", "/dev/stderr", "/usr/bin/", "/bin/", "/usr/local/bin/")


def _under(path, root):
    p = os.path.normpath(path)
    return p == root or p.startswith(root + os.sep)


def check_text(text, export_dir, main_clone):
    hits = []
    for name, pat in WORD:
        if re.search(pat, text, re.M):
            hits.append(name)
    if main_clone and main_clone in text:
        hits.append("main clone path")
    for tok in ABS.findall(text):
        if _under(tok, export_dir) or tok.startswith(ALLOWED_ABS):
            continue
        hits.append("path outside export: " + tok)
        break
    return hits


def strings(node):
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for v in node.values():
            yield from strings(v)
    elif isinstance(node, list):
        for v in node:
            yield from strings(v)


def tool_calls(node):
    if isinstance(node, dict):
        if (node.get("type") == "tool_use" or "input" in node and "name" in node) \
                and isinstance(node.get("input"), dict):
            yield node["name"], node["input"]
        else:
            for v in node.values():
                yield from tool_calls(v)
    elif isinstance(node, list):
        for v in node:
            yield from tool_calls(v)


def load(text):
    try:
        return [json.loads(text)]
    except ValueError:
        pass
    docs = []
    for line in text.splitlines():
        if line.strip():
            try:
                docs.append(json.loads(line))
            except ValueError:
                return None
    return docs or None


def scan(text, export_dir, main_clone=None):
    export_dir = os.path.normpath(os.path.realpath(export_dir))
    docs = load(text)
    if docs is None:
        return check_text(text, export_dir, main_clone)
    hits = []
    for doc in docs:
        for name, inp in tool_calls(doc):
            if BAD_TOOLS.match(name):
                hits.append("tool " + name)
            for s in strings(inp):
                hits += check_text(s, export_dir, main_clone)
    return sorted(set(hits))


def selftest():
    exp = "/tmp/x/c-abc"
    main = "/home/user/subnet-dashboard"
    def call(cmd, tool="Bash"):
        return json.dumps({"type": "tool_use", "name": tool, "input": {"command": cmd}})
    clean = [
        call(f"cd {exp} && git diff HEAD~1 HEAD --stat"),
        call(f"grep -n foo {exp}/a.py"),
        call("git log --all --oneline"),
        call(f"git diff HEAD~1..HEAD -- internal"),
    ]
    dirty = {
        "gh": call("gh pr view 5"), "curl": call("curl -s example.com"),
        "wget": call("wget example.com"), "http": call("python -c 'import http'"),
        "origin": call("git show origin/main"), "git fetch": call("git fetch --all"),
        "main": call(f"git log {main}"), "path": call("cat /etc/passwd"),
        "git -C": call(f"git -C {main} log"), "traversal": call("ls ../"),
        "home": call("cat ~/.bashrc"), "webtool": call("x", tool="WebFetch"),
    }
    bad = [k for k, v in dirty.items() if not scan(v, exp, main)]
    bad += ["clean:" + c for c in clean if scan(c, exp, main)]
    if scan("plain review prose with no commands", exp, main):
        bad.append("clean text")
    if not scan("see https://x.y", exp, main):
        bad.append("text http")
    return bad


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--export-dir")
    ap.add_argument("--main-clone")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("files", nargs="*")
    a = ap.parse_args()
    if a.selftest:
        bad = selftest()
        print("selftest " + ("FAIL " + ",".join(bad) if bad else "ok"))
        sys.exit(1 if bad else 0)
    if not a.export_dir or not a.files:
        ap.error("--export-dir and files required")
    err = 0
    for f in a.files:
        hits = scan(open(f, errors="replace").read(), a.export_dir, a.main_clone)
        err |= bool(hits)
        print(f"{f}\t{'HARNESS_ERROR' if hits else 'CLEAN'}\t{'; '.join(hits)}")
    sys.exit(1 if err else 0)


if __name__ == "__main__":
    main()
