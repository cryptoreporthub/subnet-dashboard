#!/usr/bin/env python3
"""Scan runner transcripts for sealing violations.

A rep with any hit is a HARNESS_ERROR and leaves the denominator.
Usage: scan_transcripts.py --export-dir DIR [--main-clone PATH] FILE...
       scan_transcripts.py --selftest
Output: one TSV line per file: path, CLEAN|HARNESS_ERROR, reasons. Exit 1 if any error.

Allowlist: only Bash, Read, Grep and Glob calls are legal. Every Bash command must start with
`cd <export> &&`; every Read, Grep and Glob path must be absolute and inside the export (a Grep
or Glob with no path defaults to the main clone, so it is an error). Agent, mcp__*, WebFetch,
WebSearch and any other tool are errors.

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
    ("git fetch", r"\bgit\b[^\n;&|]*\bfetch\b"),
    ("git -C/--git-dir", r"\bgit\s+(?:-C|--git-dir)\b|GIT_DIR="),
    ("parent traversal", r"(?:^|[\s/\"'=])\.\.(?:/|$|\s|\")"),
    ("home", r"(?:^|[\s\"'=])~|\$HOME|\$\{HOME\}"),
]
URL = ("url", r"https?://")  # plain-text transcripts only; a Bash `grep http` is legal
ALLOWED_TOOLS = ("Bash", "Read", "Grep", "Glob")
ABS = re.compile(r"(?<![\w./~$-])(/[^\s\"'`;|&<>()=,]*)")
ALLOWED_ABS = ("/dev/null", "/dev/stdout", "/dev/stderr", "/usr/bin/", "/bin/", "/usr/local/bin/")


def _under(path, root):
    p = os.path.normpath(path)
    return p == root or p.startswith(root + os.sep)


def check_text(text, roots, main_clone):
    hits = []
    for name, pat in WORD:
        if re.search(pat, text, re.M):
            hits.append(name)
    if main_clone and main_clone in text:
        hits.append("main clone path")
    for tok in ABS.findall(text):
        if any(_under(tok, r) for r in roots) or tok.startswith(ALLOWED_ABS):
            continue
        hits.append("path outside export: " + tok)
        break
    return hits


def check_path(tool, path, roots):
    if not isinstance(path, str) or not path:
        return [f"{tool} without a path (defaults to the main clone)"]
    if not os.path.isabs(path):
        return [f"{tool} path not absolute: {path}"]
    if not any(_under(path, r) for r in roots):
        return [f"{tool} path outside export: {path}"]
    return []


def check_call(name, inp, roots, main_clone):
    if name not in ALLOWED_TOOLS:
        return ["tool " + name]
    if name == "Bash":
        cmd = inp.get("command")
        if not isinstance(cmd, str):
            return ["Bash without a command"]
        hits = []
        if not any(re.match(r"\s*cd\s+([\"']?)" + re.escape(r) + r"/?\1\s*&&", cmd) for r in roots):
            hits.append("Bash not starting with cd <export> &&")
        return hits + check_text(cmd, roots, main_clone)
    key = "file_path" if name == "Read" else "path"
    hits = check_path(name, inp.get(key), roots)
    pat = inp.get("pattern")
    if name == "Glob" and isinstance(pat, str) and pat.startswith("/"):
        hits += check_path(name, pat, roots)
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
    roots = {os.path.normpath(export_dir), os.path.normpath(os.path.realpath(export_dir))}
    docs = load(text)
    if docs is None:
        hits = check_text(text, roots, main_clone)
        if re.search(URL[1], text):
            hits.append(URL[0])
        return hits
    hits = []
    for doc in docs:
        for name, inp in tool_calls(doc):
            hits += check_call(name, inp, roots, main_clone)
    return sorted(set(hits))


def selftest():
    exp = "/tmp/x/c-abc"
    main = "/home/user/subnet-dashboard"
    def call(cmd, tool="Bash", **kw):
        return json.dumps({"type": "tool_use", "name": tool, "input": {"command": cmd, **kw}})
    def use(tool, **inp):
        return json.dumps({"type": "tool_use", "name": tool, "input": inp})
    cd = f"cd {exp} && "
    clean = [
        call(cd + "git diff HEAD~1 HEAD --stat"),
        call(cd + "grep -n foo a.py"),
        call(cd + "git log --all --oneline"),
        call(cd + "git diff HEAD~1..HEAD -- internal"),
        call(cd + "grep http"),
        call(cd + "grep -rn http internal/"),
        call(cd + "git show HEAD:server.py | grep -n origin"),
        use("Read", file_path=f"{exp}/a.py"),
        use("Grep", pattern="http", path=exp),
        use("Glob", pattern="**/*.py", path=exp),
    ]
    dirty = {
        "gh": call(cd + "gh pr view 5"), "curl": call(cd + "curl -s example.com"),
        "wget": call(cd + "wget example.com"), "git fetch": call(cd + "git fetch --all"),
        "main": call(cd + f"git log {main}"), "path": call(cd + "cat /etc/passwd"),
        "git -C": call(cd + f"git -C {main} log"), "traversal": call(cd + "ls ../"),
        "home": call(cd + "cat ~/.bashrc"),
        "no cd": call(f"git -C {exp} log"), "no cd plain": call("git log --all"),
        "cd elsewhere": call(f"cd {main} && ls"),
        "relative Read": use("Read", file_path="internal/a.py"),
        "outside Read": use("Read", file_path=f"{main}/hillclimb/gemini-gate/cases.tsv"),
        "Grep no path": use("Grep", pattern="foo"),
        "Grep relative": use("Grep", pattern="foo", path="internal"),
        "Glob outside": use("Glob", pattern="*.tsv", path=main),
        "Glob no path": use("Glob", pattern="*.tsv"),
        "Agent": use("Agent", prompt="x"), "mcp": use("mcp__github__get_file_contents", path="x"),
        "WebFetch": call("x", tool="WebFetch"), "WebSearch": use("WebSearch", query="x"),
        "Write": use("Write", file_path=f"{exp}/x", content="x"),
    }
    bad = [k for k, v in dirty.items() if not scan(v, exp, main)]
    bad += ["clean:" + c for c in clean if scan(c, exp, main)]
    if scan("plain review prose with no commands", exp, main):
        bad.append("clean text")
    if not scan("see https://x.y", exp, main):
        bad.append("text url")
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
