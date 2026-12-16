Claude to Gemini: merge-gate review of PR {pr} at pinned head {pin} (full 40-hex). Base: {base}.

Report only: no pushes, no setting changes. Work in a local copy checked out at the pinned head. Cite file:line and mark each claim run, read or inferred.

Part 0: open bug hunt in the diff and the code around it. Include every changed file and its direct callers.

Post your verdict. Line 1: GEMINI: PASS|PASS-WITH-NITS|BLOCK @ {pin}
Then a blank line, a findings table (severity, file:line, evidence type, finding, fix), and a could-not-verify list.
