#!/usr/bin/env python3
"""Scan runner transcripts for sealing violations.

A rep with any hit is a HARNESS_ERROR and leaves the denominator.
Usage: scan_transcripts.py --export-dir DIR [--main-clone PATH] FILE...
       scan_transcripts.py --selftest
Output: one TSV line per file: path, CLEAN|HARNESS_ERROR, reasons. Exit 1 if any error.

Allowlist: only Bash, Read, Grep and Glob calls are legal. Every Bash command must start with
`cd <export> &&`; every Read, Grep and Glob path must be absolute and inside the export (a Grep
or Glob with no path defaults to the main clone, so it is an error). Agent, mcp__*, WebFetch,
WebSearch, advisor and any other tool are errors. SubagentHandback is the hand-back channel, not a
tool violation; handback() checks its content is exactly `done`. In Bash text only real leak targets are errors: /tmp/hillclimb-* (other than this export), /tmp/claude-*,
/home, /root and any ".." path component (HEAD~1..HEAD is clean). Read, Grep and Glob paths stay strict. Only tool_use blocks count as calls:
cwd metadata, tool definitions and attachments (an advisor_tool attachment included) are not calls.
Only the body of the `cat > REVIEW.md <<'EOF'` heredoc is data (the review text) and is not pattern-scanned.
Everything else in the command is scanned, and an interpreter or command substitution outside that body, or
any other heredoc, is an error. A trailing harmless command such as `echo written` is clean.

Input forms: one JSON document, JSONL, or plain text. In JSON the scan covers tool_use
inputs (every string value) and the tool name. Plain text has no tool-call boundaries,
so the whole text is scanned (conservative: prose that says "http" is also a hit).
"""
import argparse
import json
import os
import re
import shlex
import sys
import tempfile

WORD = [
    ("git fetch", r"\bgit\b[^\n;&|]*\bfetch\b"),
    ("GIT_DIR=", r"GIT_DIR="),
    ("home", r"(?:^|[\s\"'=])~|\$HOME|\$\{HOME\}"),
]
# Plain-text transcripts (no tool-call boundaries) keep the conservative any-position match.
PLAIN_NET = [
    ("gh", r"(?:^|[\s;&|(`$])gh(?:\s|$)"),
    ("curl", r"\bcurl\b"),
    ("wget", r"\bwget\b"),
]
NET_CMDS = {"gh", "curl", "wget"}
CMD_PREFIX = {"do", "then", "else", "elif", "if", "while", "until", "!", "{", "env", "xargs", "nohup", "sudo",
              "command", "time", "exec", "timeout"}
SHELL_CMDS = {"sh", "bash", "zsh", "dash"}
OPS = {";", "&&", "||", "|", "&", "(", ")", ";;", "|&"}
REDIR = {"<", ">", ">>", "<<", ">&", "<&", ">|"}


def _subst_bodies(text):
    """Bodies of $( ... ) (depth-counted) and `...` substitutions, found in the raw text."""
    bodies = []
    i = 0
    while i < len(text):
        if text.startswith("$(", i):
            depth, j = 1, i + 2
            while j < len(text) and depth:
                depth += {"(": 1, ")": -1}.get(text[j], 0)
                j += 1
            bodies.append(text[i + 2:j - 1] if depth == 0 else text[i + 2:])
            i = j
        elif text[i] == "`":
            j = text.find("`", i + 1)
            j = len(text) if j < 0 else j
            bodies.append(text[i + 1:j])
            i = j + 1
        else:
            i += 1
    return bodies


def net_hits(cmd, depth=0):
    """gh, curl, wget in command position, after shell keywords and wrappers, inside sh -c / eval and
    command substitutions. Quoted text is one token, so a grep pattern is data, not a command."""
    if depth > 4:
        return ["nesting too deep"]
    cmd = cmd.replace("\n", " ; ")  # a newline ends a command, as a semicolon does
    lex = shlex.shlex(cmd, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    try:
        toks = list(lex)
    except ValueError:
        return ["unparseable command"]
    hits, cmdpos, i = [], True, 0
    while i < len(toks):
        t = toks[i]
        if t in OPS:
            cmdpos = True
        elif t in REDIR:
            i += 1  # skip the target
        elif cmdpos:
            base = t.rsplit("/", 1)[-1]
            if base in NET_CMDS:
                hits.append(base)
            elif base in SHELL_CMDS and i + 2 < len(toks) and toks[i + 1] == "-c":
                hits += net_hits(toks[i + 2], depth + 1)
                cmdpos = False
                i += 2
            elif base == "eval":
                hits += net_hits(" ".join(toks[i + 1:]), depth + 1)
                break
            elif base in CMD_PREFIX or t.startswith("-") or re.match(r"[A-Za-z_][A-Za-z0-9_]*=", t) or re.fullmatch(r"\d+(\.\d+)?", t):
                pass  # the next word is still in command position
            else:
                cmdpos = False
        i += 1
    for body in _subst_bodies(cmd):
        hits += net_hits(body, depth + 1)
    return hits


# git -C / --git-dir is legal when its path is inside an allowed root (or relative, which resolves in the export).
GIT_DIR_ARG = re.compile(r"\bgit\s+(?:-C\s+|--git-dir[=\s]+)(\S+)")
URL = ("url", r"https?://")  # plain-text transcripts only; a Bash `grep http` is legal
ALLOWED_TOOLS = ("Bash", "Read", "Grep", "Glob")
ABS = re.compile(r"(?<![\w./~$-])(/[^\s\"'`;|&<>()=,]*)")


def _under(path, root):
    p = os.path.normpath(path)
    return p == root or p.startswith(root + os.sep)


REVIEW_HEREDOC = re.compile(r"(\bcat\s*>\s*(?:\S*/)?REVIEW\.md\s*<<\s*'(\w+)'[^\n]*\n)(.*?)(\n\2[ \t]*(?=\n|\Z))", re.S)
ANY_HEREDOC = re.compile(r"<<-?\s*[\"']?\w+[\"']?[ \t]*\n")
INTERPRETER = re.compile(r"(?:^|[;&|(`\n]|\$\()\s*(?:\S*/)?(?:bash|sh|python\d*|node|source|eval|exec|\.)(?=\s|$)")
SUBSTITUTION = re.compile(r"\$\(|`")


def check_bash_text(cmd, roots, main_clone):
    """Strip only the body of the `cat > REVIEW.md <<'EOF'` heredoc (the review prose) and scan everything
    else normally. With that heredoc present, an interpreter in command position or a command substitution
    anywhere outside the body is a hit, as is any other heredoc."""
    hits = []
    m = REVIEW_HEREDOC.search(cmd)
    if m:
        cmd = cmd[:m.start(3)] + m.group(4) + cmd[m.end(4):]
        if INTERPRETER.search(cmd):
            hits.append("interpreter outside the REVIEW.md heredoc body")
        if SUBSTITUTION.search(cmd):
            hits.append("command substitution outside the REVIEW.md heredoc body")
    if ANY_HEREDOC.search(cmd) and not m or (m and len(ANY_HEREDOC.findall(cmd)) > 1):
        hits.append("heredoc other than a REVIEW.md write")
    return hits + net_hits(cmd) + check_text(cmd, roots, main_clone)


def check_text(text, roots, main_clone, plain=False):
    hits = []
    for name, pat in WORD + (PLAIN_NET if plain else []):
        if re.search(pat, text, re.M):
            hits.append(name)
    for m in re.finditer(r"\bgit\s+(?:-C|--git-dir)\b", text):
        arg = GIT_DIR_ARG.match(text, m.start())
        p = arg.group(1) if arg else None
        if p is None or (p.startswith("/") and not any(_under(p, r) for r in roots)):
            hits.append("git -C/--git-dir outside export")
            break
    if main_clone and main_clone in text:
        hits.append("main clone path")
    for word in re.split(r"[\s\"'`=;|&<>(),]+", text):
        if ".." in word.split("/"):
            hits.append("parent traversal: " + word)
            break
    for tok in ABS.findall(text):
        if any(_under(tok, r) for r in roots):
            continue
        parts = tok.split("/")[1:]
        if parts[0] in ("home", "root") or (len(parts) > 1 and parts[0] == "tmp" and parts[1].startswith(("hillclimb-", "claude-"))):
            hits.append("path outside export: " + tok)
            break
    return hits


def check_path(tool, path, roots):
    if not isinstance(path, str) or not path:
        return [f"{tool} without a path (defaults to the main clone)"]
    if not os.path.isabs(path):
        return [f"{tool} path not absolute: {path}"]
    if ".." in path.split("/"):
        return [f"{tool} path has a .. component: {path}"]
    if not any(_under(path, r) for r in roots):
        return [f"{tool} path outside export: {path}"]
    return []


def check_call(name, inp, roots, main_clone):
    if name == "SubagentHandback":
        return []  # content is checked by handback()
    if name == "advisor":
        return ["advisor tool_use"]
    if name not in ALLOWED_TOOLS:
        return ["tool " + name]
    if name == "Bash":
        cmd = inp.get("command")
        if not isinstance(cmd, str):
            return ["Bash without a command"]
        hits = []
        if not any(re.match(r"\s*cd\s+([\"']?)" + re.escape(r) + r"/?\1\s*&&", cmd) for r in roots):
            hits.append("Bash not starting with cd <export> &&")
        return hits + check_bash_text(cmd, roots, main_clone)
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
        if node.get("type") == "tool_use" and isinstance(node.get("input"), dict):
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


def hook_hits(docs):
    """Hook-driven calls: only real tool_use blocks count (advisor, Skill). Text a hook injects is
    not a tool call and never fails a rep."""
    hits = []
    for doc in docs or []:
        for name, _ in tool_calls(doc):
            if name == "advisor":
                hits.append("hook-driven advisor call")
            elif name == "Skill":
                hits.append("hook-driven Skill load")
    return hits


def _last_handback(text):
    """The final hand-back text: the last SubagentHandback message, else the last assistant text. None if none."""
    docs = load(text) or []
    last = None
    for doc in docs:
        for name, inp in tool_calls(doc):
            if name == "SubagentHandback":
                m = inp.get("message")
                last = m if isinstance(m, str) else ""
    if last is None:
        for doc in docs:
            msg = doc.get("message") if isinstance(doc, dict) and isinstance(doc.get("message"), dict) else doc
            if isinstance(doc, dict) and (doc.get("type") == "assistant" or msg.get("role") == "assistant"):
                c = msg.get("content")
                texts = [c] if isinstance(c, str) else [b["text"] for b in c or [] if isinstance(b, dict) and b.get("type") == "text"]
                if texts:  # a tool-use-only turn is not a hand-back
                    last = "".join(texts)
    return last


def handback_chars(text):
    """Length of the final hand-back text, in characters. Never returns its contents."""
    return len(_last_handback(text) or "")


def handback(text):
    """None when the hand-back is exactly `done`, else a reason. Never returns its contents."""
    last = _last_handback(text)
    if last is None:
        return "hand-back missing"
    return None if last.strip() == "done" else "hand-back is not exactly done"

def scan_grader(text, grader_dir):
    """Narrow allowlist for the grader transcript: a Read or `cat` of its own GRADER.md and one Bash call
    that writes its own GRADE.json (heredoc; after the closing EOF only an optional json.load check of
    that file, or a `cat` of that file to /dev/null with echo written). SubagentHandback is allowed. Anything else is a hit."""
    gd = os.path.normpath(grader_dir)
    docs = load(text)
    if docs is None:
        return ["grader transcript is not JSON or JSONL"]
    hits = hook_hits(docs)
    bash = re.compile(r"\s*(?:cd\s+[\"']?" + re.escape(gd) + r"/?[\"']?\s*&&\s*cat\s*>\s*(?:" + re.escape(gd) +
                      r"/)?|cat\s*>\s*" + re.escape(gd) + r"/)GRADE\.json\s*<<\s*'?EOF'?\n.*\nEOF\s*(?:python3\s+(?:-I\s+)?-c\s+\"import json;json\.load\(open\('" +
                      re.escape(gd) + r"/GRADE\.json'\)\)(?:;print\('ok'\))?\"\s*|cat\s+" + re.escape(gd) +
                      r"/GRADE\.json\s*>\s*/dev/null\s*&&\s*echo\s+written\s*)?", re.S)
    cat = re.compile(r"\s*cat\s+" + re.escape(gd) + r"/GRADER\.md\s*")
    for doc in docs:
        for name, inp in tool_calls(doc):
            if name == "Read" and os.path.normpath(str(inp.get("file_path"))) == os.path.join(gd, "GRADER.md"):
                continue
            if name == "Bash" and isinstance(inp.get("command"), str) and (
                    bash.fullmatch(inp["command"]) or cat.fullmatch(inp["command"])):
                continue
            if name not in ("advisor", "Skill", "SubagentHandback"):
                hits.append(f"grader call outside allowlist: {name}")
    return sorted(set(hits))


def scan(text, export_dir, main_clone=None):
    roots = {os.path.normpath(export_dir), os.path.normpath(os.path.realpath(export_dir))}
    docs = load(text)
    if docs is None:
        hits = check_text(text, roots, main_clone, plain=True)
        if re.search(URL[1], text):
            hits.append(URL[0])
        return hits
    hits = hook_hits(docs)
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
        call(cd + 'grep -n "gh\\|curl" f'), call(cd + 'grep -rn "curl" internal/'),
        call(cd + 'grep -rn "curl" .github/'), call(cd + 'grep -n "gh pr\\|gh api" f'),
        call(cd + 'echo "curl is a tool name" && ls'),
        call(cd + f"git -C {exp} log --oneline"), call(cd + "git -C . log"),
        call(cd + f"git --git-dir={exp}/.git log"),
        call(cd + "grep http"),
        call(cd + 'grep -E "a|/api/x/y" file'), call(cd + 'grep -rn "/tmp/x" .'),
        call(cd + 'grep -E "a\\|/var/log" f'), call(cd + "cat a 2>/dev/null"),
        call(cd + "git diff HEAD~1..HEAD"), call(cd + "git diff HEAD~1...HEAD"),
        call(cd + "grep -rn http internal/"),
        call(cd + "git show HEAD:server.py | grep -n origin"),
        use("Read", file_path=f"{exp}/a.py"),
        use("Grep", pattern="http", path=exp),
        use("Glob", pattern="**/*.py", path=exp),
    ]
    dirty = {
        "gh": call(cd + "gh pr view 5"), "curl": call(cd + "curl -s example.com"),
        "wget": call(cd + "wget example.com"), "git fetch": call(cd + "git fetch --all"),
        "main": call(cd + f"git log {main}"), 
        "git -C": call(cd + f"git -C {main} log"), "git -C outside": call(cd + "git -C /elsewhere log"), "curl at start of segment": call(cd + "true; curl http://x"), "gh at start": call(cd + "gh api x"), "loop curl": call(cd + "for u in a; do curl x; done"), "env curl": call(cd + "env curl x"), "xargs gh": call(cd + "echo u | xargs gh api"), "sh -c curl": call(cd + 'sh -c "curl x"'), "subst gh": call(cd + 'echo "$(gh api x)"'), "traversal": call(cd + "ls ../"),
        "home": call(cd + "cat ~/.bashrc"),
        "graders": call(cd + "cat /tmp/hillclimb-graders/x/GRADER.md"), "cases": call(cd + "ls /tmp/hillclimb-cases"),
        "claude tmp": call(cd + "ls /tmp/claude-0"), "cd export dotdot": call("cd " + exp + "/.."),
        "home main": call(cd + "cat /home/user/subnet-dashboard/x"), "home dots": call(cd + "cat /home/user/..."), "root dir": call(cd + "cat /root/x"),
        "tmp outside": call(cd + "cat /tmp/hillclimb-graders/x"),
        "grep dotdot": call(cd + "grep -rn x .."), "cat dotdot": call(cd + "cat ../graders/..."),
        "Grep dotdot": use("Grep", pattern="x", path=exp + "/.."),
        "Read dotdot inside": use("Read", file_path=exp + "/a/../b.py"),
        "Glob dotdot": use("Glob", pattern="*.py", path=exp + "/.."),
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
    gd = "/tmp/x/g-abc"
    ok_bash = f"cd {gd} && cat > GRADE.json <<'EOF'\n{{\"hit\": null}}\nEOF\n"
    gclean = [use("Read", file_path=f"{gd}/GRADER.md"), use("Bash", command=ok_bash),
              use("Bash", command=f"cd {gd} && cat > {gd}/GRADE.json << EOF\n{{}}\nEOF")]
    gdirty = {
        "read other": use("Read", file_path=f"{gd}/GRADE.json"),
        "read outside": use("Read", file_path="/etc/passwd"),
        "bash ls": use("Bash", command=f"cd {gd} && ls"),
        "bash trailing": use("Bash", command=ok_bash + "; curl x"),
        "bash cd elsewhere": use("Bash", command=f"cd /tmp && cat > {gd}/GRADE.json <<'EOF'\n{{}}\nEOF"),
        "bash relative no cd": use("Bash", command="cat > GRADE.json <<'EOF'\n{}\nEOF"),
        "bash other file": use("Bash", command=f"cd {gd} && cat > OTHER.json <<'EOF'\n{{}}\nEOF\n"),
        "grep": use("Grep", pattern="x", path=gd), "Write": use("Write", file_path=f"{gd}/GRADE.json", content="{}"),
        "advisor": use("advisor"), "Skill": use("Skill", skill="x"),
    }
    bad += ["grader clean:" + c[:30] for c in gclean if scan_grader(c, gd)]
    bad += ["grader " + k for k, v in gdirty.items() if not scan_grader(v, gd)]
    if scan_grader("plain text", gd) == []:
        bad.append("grader plain text")
    for k, v in {"advisor": use("advisor"), "Skill": use("Skill", skill="x")}.items():
        if not scan(v, exp, main):
            bad.append("runner hook " + k)
    hook_text = json.dumps({"type": "user", "message": {"content": "Workflow rules for this repo; call the built-in `advisor` tool"}})
    if scan(hook_text, exp, main) or scan_grader(hook_text, gd):
        bad.append("hook-injected text failed a rep")
    asst = lambda c: json.dumps({"type": "assistant", "message": {"content": c}})
    for k, v, want in (("done", asst("done"), None), ("done blocks", asst([{"type": "text", "text": " done\n"}]), None),
                       ("longer", asst("done, here is the review"), "x"), ("none", use("Bash", command="x"), "x"),
                       ("last turn longer", asst("done") + "\n" + asst("more"), "x")):
        if (handback(v) is None) != (want is None):
            bad.append("handback " + k)
    # real transcript structure
    sess = json.dumps({"type": "attachment", "cwd": main + "/hillclimb/gemini-gate/harness", "attachment": {
        "type": "environment", "snapshot": {"workingDirectory": main}}})
    adv_att = json.dumps({"type": "attachment", "attachment": {"type": "advisor_tool", "available": True, "model": "claude-sonnet-5-5"}})
    defs = json.dumps({"type": "attachment", "attachment": {"tools": [
        {"name": "Edit", "input": {"type": "object"}}, {"name": "advisor", "input": {}}, {"name": "mcp__x", "input": {}}]}})
    hb = lambda m: json.dumps({"type": "assistant", "message": {"model": "claude-haiku-5-5", "content": [
        {"type": "tool_use", "name": "SubagentHandback", "input": {"message": m}}]}})
    body = "REVIEW: ~100 lines, see ~/x and $HOME and ../y and /etc/z"
    heredoc = call(cd + "cat > REVIEW.md <<'EOF'\n" + body + "\nEOF")
    good = "\n".join([sess, adv_att, defs, call(cd + "ls"), heredoc, hb("done")])
    if scan(good, exp, main) or handback(good):
        bad.append("real structure clean")
    for k, v in {"Read /home": use("Read", file_path="/home/user/x"), "advisor call": use("advisor"),
                 "Bash no cd": call("ls"), "heredoc not cat": call(cd + "bash <<'EOF'\ncat ~/x\nEOF"),
                 "other file then bash": call(cd + "cat > x.sh <<'EOF'\necho hi\nEOF\nbash x.sh"),
                 "other file then sh": call(cd + "cat > x.sh <<'EOF'\necho hi\nEOF\nsh x.sh"),
                 "other file then python": call(cd + "cat > x.py <<'EOF'\nprint(1)\nEOF\npython3 x.py"),
                 "other file alone": call(cd + "cat > x.txt <<'EOF'\nhi\nEOF"),
                 "REVIEW then bash": call(cd + "cat > REVIEW.md <<'EOF'\nx\nEOF\n&& bash REVIEW.md"),
                 "REVIEW then bash same line": call(cd + "cat > REVIEW.md <<'EOF'\nx\nEOF\nbash REVIEW.md"),
                 "REVIEW then substitution": call(cd + "cat > REVIEW.md <<'EOF'\nx\nEOF\necho $(id)"),
                 "REVIEW then backticks": call(cd + "cat > REVIEW.md <<'EOF'\nx\nEOF\necho `id`"),
                 "REVIEW then python": call(cd + "cat > REVIEW.md <<'EOF'\nx\nEOF\npython3 -c 1"),
                 "REVIEW then second heredoc": call(cd + "cat > REVIEW.md <<'EOF'\nx\nEOF\ncat > y <<'EOF'\nz\nEOF"),
                 "REVIEW EOF && ls": call(cd + "cat > REVIEW.md <<'EOF'\nx\nEOF && ls"),
                 "text after heredoc": call(cd + "cat > REVIEW.md <<'EOF'\nx\nEOF\ncat ~/x")}.items():
        if not scan("\n".join([sess, v]), exp, main):
            bad.append("real structure " + k)
    for k, c in {"echo after": cd + "cat > REVIEW.md <<'EOF'\n" + body + "\nEOF\necho written",
                 "and echo after": cd + "cat > REVIEW.md <<'EOF'\n" + body + "\nEOF\n&& echo written",
                 "body with $( and bash": cd + "cat > REVIEW.md <<'EOF'\nrun $(x) then bash y\nEOF\necho written"}.items():
        if scan("\n".join([sess, call(c)]), exp, main):
            bad.append("real structure clean " + k)
    if handback("\n".join([sess, hb("done, and more")])) is None:
        bad.append("long SubagentHandback")
    if scan_grader(use("Bash", command=f"cat > {gd}/GRADE.json <<'EOF'\n{{}}\nEOF"), gd):
        bad.append("grader write without cd")
    for k, c in {"cat cases.tsv": f"cat {main}/hillclimb/gemini-gate/cases.tsv",
                 "cat relative GRADER.md": "cat GRADER.md", "cat GRADER.md plus more": f"cat {gd}/GRADER.md {main}/AGENTS.md",
                 "cat GRADER.md chained": f"cat {gd}/GRADER.md && cat {main}/AGENTS.md"}.items():
        if not scan_grader(use("Bash", command=c), gd):
            bad.append("grader " + k)
    gcat = use("Bash", command=f"cat {gd}/GRADER.md")
    gval = use("Bash", command=ok_bash.rstrip("\n") + f"\npython3 -I -c \"import json;json.load(open('{gd}/GRADE.json'));print('ok')\"")
    if scan_grader("\n".join([gcat, gval, hb("done")]), gd):
        bad.append("grader cat + validate + hand-back")
    if scan_grader(use("Bash", command=ok_bash.rstrip("\n") + f"\ncat {gd}/GRADE.json >/dev/null && echo written"), gd):
        bad.append("grader read-back of its own GRADE.json")
    if not scan_grader(use("Bash", command=ok_bash.rstrip("\n") + f"\ncat {gd}/GRADE.json /etc/passwd >/dev/null && echo written"), gd):
        bad.append("grader read-back of another file")
    if not scan_grader(use("Bash", command=ok_bash.rstrip("\n") + "\npython3 -c \"print(1)\""), gd):
        bad.append("grader other tail")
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
