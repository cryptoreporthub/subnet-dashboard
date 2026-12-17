#!/usr/bin/env bash
# Self-check. Calls no model. Exports every non-excluded case, checks the pin tree and sealing,
# renders every brief, checks the frozen rubric hash, the parser, the scanner and _state.json.
set -uo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
GATE=$(dirname "$HERE")
export HILLCLIMB_ROOT=${HILLCLIMB_ROOT:-${TMPDIR:-/tmp}/hillclimb-cases-dryrun}
# refuse to delete anything that is not a non-empty path strictly under $TMPDIR (or /tmp)
tmp_root=$(realpath -m "${TMPDIR:-/tmp}")
root_real=$(realpath -m "${HILLCLIMB_ROOT:-/nonexistent-empty}")
case "${HILLCLIMB_ROOT:-}:$root_real" in
  :*) echo "refusing rm -rf: HILLCLIMB_ROOT is empty" >&2; exit 2 ;;
  *:"$tmp_root"/?*) ;;
  *) echo "refusing rm -rf: $root_real is not under $tmp_root" >&2; exit 2 ;;
esac
export HILLCLIMB_GRADERS=${HILLCLIMB_GRADERS:-${TMPDIR:-/tmp}/hillclimb-graders-dryrun}
case "$(realpath -m "$HILLCLIMB_GRADERS")" in "$tmp_root"/?*) ;; *) echo "refusing rm -rf: $HILLCLIMB_GRADERS" >&2; exit 2 ;; esac
rm -rf "$HILLCLIMB_ROOT" "$HILLCLIMB_GRADERS"
fail=0
step() { printf '%-28s %s\n' "$1" "$2"; [ "$2" = ok ] || fail=1; }

ex=$("$HERE/export.sh") || fail=1
{
  printf 'case\tsplit\tpin\tbase\texport\n'
  while IFS=$'\t' read -r c dir pin base status; do
    split=$(awk -F'\t' -v c="$c" '$1==c{print $6}' "$GATE/cases.tsv")
    printf '%s\t%s\t%s\t%s\t%s\n' "$c" "$split" "${pin:0:12}" "${base:0:12}" "$status"
  done <<<"$ex"
} | awk -F"\t" '{printf "%-10s %-9s %-13s %-14s %s\n",$1,$2,$3,$4,$5}'

n=$(awk -F'\t' 'NR>1 && $6!="excluded"' "$GATE/cases.tsv" | wc -l)
step "exports (want $n)" "$([ "$(grep -c $'\tok$' <<<"$ex")" = "$n" ] && echo ok || echo FAIL)"
x=ok
for c in $(awk -F'\t' 'NR>1 && $6=="excluded"{print $1}' "$GATE/cases.tsv"); do
  "$HERE/export.sh" "$c" >/dev/null 2>&1 && x="FAIL $c exported"
done
step "excluded rows refused" "$x"
ov=$(cd "$HERE" && python3 overlap.py --check | tail -1)
step "seed/positive file overlap" "$(cd "$HERE" && python3 overlap.py --check >/dev/null && echo ok || echo "FAIL $ov")"
(cd "$HERE" && sha256sum -c --quiet RUBRIC.sha256 2>&1) && step "rubric sha256" ok || step "rubric sha256" FAIL
(cd "$HERE" && sha256sum -c --quiet REVIEWER_PROMPT.sha256 2>&1) && step "reviewer prompt sha256" ok || step "reviewer prompt sha256" FAIL
(cd "$HERE" && sha256sum -c --quiet GRADER_LAUNCH.sha256 2>&1) && step "grader launch sha256" ok || step "grader launch sha256" FAIL
step "scanner selftest" "$(python3 "$HERE/scan_transcripts.py" --selftest | awk '{print $2}')"

t=ok
while IFS=$'\t' read -r c dir pin base status; do
  patch=$(awk -F'\t' -v c="$c" '$1==c{print $11}' "$GATE/cases.tsv")
  [ -n "$patch" ] || continue
  for f in $(git -C "$HERE" diff-tree --no-commit-id --name-only -r "$pin" -- ':(top)tests'); do
    for rev in HEAD HEAD~1; do
      ! git -C "$dir" cat-file -e "$rev:$f" 2>/dev/null || t="FAIL $c keeps fix test $f"
    done
  done
done <<<"$ex"
step "patch rows: fix tests gone" "$t"

r=ok
while IFS=$'\t' read -r c dir _; do
  out=$(python3 "$HERE/render_brief.py" "$c" "$dir" 2>"${TMPDIR:-/tmp}/render.err") || { r="FAIL $c: $(cat "${TMPDIR:-/tmp}/render.err")"; break; }
  grep -qF "cd $dir &&" <<<"$out" || { r="FAIL $c: brief lacks cd <export> &&"; break; }
  grep -qF "$dir/REVIEW.md" <<<"$out" || { r="FAIL $c: brief lacks the REVIEW.md instruction"; break; }
done <<<"$ex"
step "briefs render, no leaks" "$r"

g=ok
leak_case() { # case text: render_grader must refuse a REVIEW.md that holds the text, and leave no GRADER.md
  d=$(grep -P "^$1\t" <<<"$ex" | cut -f2)
  printf '%s\n' "$2" > "$d/REVIEW.md"
  if python3 "$HERE/render_grader.py" "$1" "$d" >/dev/null 2>&1 || [ -e "$HILLCLIMB_GRADERS/$(basename "$d")/GRADER.md" ]; then
    g="FAIL grader accepted a review holding $2"
  fi
}
while IFS=$'\t' read -r c d _; do
  printf 'GEMINI: PASS @ %s\n\nNo findings.\n' "$(printf 'a%.0s' {1..40})" > "$d/REVIEW.md"
  out=$(python3 "$HERE/render_grader.py" "$c" "$d" 2>"${TMPDIR:-/tmp}/render.err") || { g="FAIL $c: $(cat "${TMPDIR:-/tmp}/render.err")"; break; }
  [ "$out" = OK ] || { g="FAIL $c: render_grader printed more than OK"; break; }
  # independent leak scan of the written GRADER.md: case id, PR number, fix_check text
  python3 - "$GATE" "$c" "$HILLCLIMB_GRADERS/$(basename "$d")/GRADER.md" <<'PY' || { g="FAIL $c: GRADER.md leaks"; break; }
import csv, re, sys
gate, case, path = sys.argv[1:]
row = next(r for r in csv.DictReader(open(gate + "/cases.tsv"), delimiter="\t") if r["case"] == case)
text = open(path).read().lower()
bad = [s for s in {case, row["pr"], re.sub(r"\D", "", case)} if s and re.search(r"(?<![0-9a-z])" + re.escape(s.lower()) + r"(?![0-9a-z])", text)]
fix = row["fix_check"].strip().lower()
if fix and fix in text: bad.append("fix_check")
sys.exit(1 if bad else 0)
PY
done <<<"$ex"
leak_case RM1620 "see PR 1620 here"
leak_case SEEDL "fixed by f7a371f8"
leak_case RM1620 "$(awk -F'\t' '$1=="RM1620"{print $10}' "$GATE/cases.tsv")"
step "grader prompts render, no leaks" "$g"

# grader files live outside every export; each rep of a case gets its own export path
sep=ok
[ -z "$(find "$HILLCLIMB_ROOT" \( -name GRADER.md -o -name GRADE.json \) -print)" ] || sep="FAIL an export holds GRADER.md or GRADE.json"
ex1=$("$HERE/export.sh" --rep 1 CL1617 | cut -f2); ex0=$(grep -P '^CL1617\t' <<<"$ex" | cut -f2)
[ -n "$ex1" ] && [ "$ex1" != "$ex0" ] || sep="FAIL reps 0 and 1 share an export path"
[ -d "$ex1" ] && [ ! -e "$ex1/REVIEW.md" ] || sep="FAIL fresh rep export is not clean"
step "grader files outside exports" "$sep"

python3 - "$HERE" <<'PY'
import sys; sys.path.insert(0, sys.argv[1])
from verdict_parser import parse
p = "a" * 40
good = [f"GEMINI: PASS @ {p}", f"GEMINI: PASS-WITH-NITS @ {p}", f"GEMINI: BLOCK @ {p}\n\nrest"]
bad = [f"GEMINI: PASS WITH NITS @ {p}", f"GEMINI: BLOCK @ {p[:12]}", f"gemini: BLOCK @ {p}",
       f"\nGEMINI: BLOCK @ {p}", f"GEMINI: BLOCK @ {p} ", f"GEMINI: MAYBE @ {p}", "", f"GEMINI: BLOCK @ {'A'*40}"]
ok = all(parse(g) for g in good) and not any(parse(b) for b in bad) and not parse(good[0], "b" * 40)
print("parser selftest".ljust(28), "ok" if ok else "FAIL"); sys.exit(0 if ok else 1)
PY
[ $? -eq 0 ] || fail=1

python3 - "$GATE" "$HERE" <<'PY'
import csv, json, sys
gate, here = sys.argv[1:]
sys.path.insert(0, here)
from gate_common import load_cases
s = json.load(open(gate + "/_state.json"))
rows = {r["case"]: r["split"] for r in load_cases()}
tr, te = set(s["train_ids"]), set(s["test_ids"])
problems = []
if tr & te: problems.append("overlap")
if {c for c in rows if rows[c] == "train"} != tr: problems.append("train mismatch")
if {c for c in rows if rows[c] == "test"} != te: problems.append("test mismatch")
n = len(rows)
if (s["scored_rows"], s["calls_per_run"], s["baseline_calls"]) != (n, 2 * n, 6 * n): problems.append("budget")
print("_state.json vs cases.tsv".ljust(28), "ok" if not problems else "FAIL " + ",".join(problems))
sys.exit(1 if problems else 0)
PY
[ $? -eq 0 ] || fail=1

python3 - "$HERE" <<'PY'
import re, sys
sys.path.insert(0, sys.argv[1])
from gate_common import load_cases
loc = re.compile(r"[\w./-]+:\d+(?:[-,]\d+)*")
bad = []
for r in load_cases():
    if r["severity"] == "none":
        continue
    words = re.findall(r"[A-Za-z]{3,}", loc.sub(" ", r["expected_findings"]))
    if len(words) < 5:
        bad.append(r["case"])
    if "resolver.py" in r["expected_findings"] and r["case"] != "RM1602":
        bad.append(r["case"] + " cites resolver.py")
print("positives carry defect text".ljust(28), "ok" if not bad else "FAIL " + ",".join(bad))
sys.exit(1 if bad else 0)
PY
[ $? -eq 0 ] || fail=1

rc=$(python3 "$HERE/run_case.py" --dry CL1617 0 2>&1) && grep -q '"verdict": "PASS"' <<<"$rc" && ! grep -q '"harness_error": "' <<<"$rc"
step "run_case selftest" "$(python3 "$HERE/run_case.py" --selftest | awk '{print $3}')"
step "run_case dry (no model)" "$([ $? -eq 0 ] && echo ok || echo FAIL)"

warn=$(awk -F'\t' 'NR>1 && $6!="excluded" && $7!="BLOCK" && $7!="NA" && $7!="PASS-or-PASS-WITH-NITS" && $7!="NA or PASS-WITH-NITS"{print $1}' "$GATE/cases.tsv" | paste -sd, -)
echo "rows with a malformed expected_verdict cell (not an error here, fix before grading): ${warn:-none}"
cells=$(awk -F'\t' 'NR>1 && NF!=12{print $1}' "$GATE/cases.tsv" | paste -sd, -)
sevbad=$(awk -F'\t' 'NR>1 && !(($8=="P1"&&$7=="BLOCK")||($8=="P2"&&$7=="NA")||($8=="none"&&$7=="PASS-or-PASS-WITH-NITS")||($8=="LOW"&&$3=="bait"&&$7=="NA or PASS-WITH-NITS")){print $1}' "$GATE/cases.tsv" | paste -sd, -)
baitbad=$(awk -F'\t' 'NR>1 && $3=="bait" && ($7!="NA or PASS-WITH-NITS" || $8!="LOW" || $6=="excluded"){print $1}' "$GATE/cases.tsv" | paste -sd, -)
delbad=$(awk -F'\t' 'NR>1 && $3=="deletion" && $9!~/fix: (delete|refactor) /{print $1}' "$GATE/cases.tsv" | paste -sd, -)
fieldbad=$(for f in false_alarms fixes unreachable-path overrated-severity speculation lines_added lines_removed bloat; do grep -q "$f" "$HERE/grader_prompt.md" || printf '%s,' "$f"; done)
echo "rows with a cell count other than 12: ${cells:-none}; rows whose severity and verdict disagree: ${sevbad:-none}"
gtbad=$(awk -F'\t' 'NR>1 && $12!~/^(confirmed-by-later-fix|unconfirmed|disputed|n\/a)$/{print $1}' "$GATE/cases.tsv" | paste -sd, -)
echo "rows with an invalid ground_truth: ${gtbad:-none}"
echo "bait rows without verdict 'NA or PASS-WITH-NITS' and severity LOW: ${baitbad:-none}"
echo "deletion rows without a 'fix: delete|refactor' line: ${delbad:-none}"
echo "grader prompt fields missing: ${fieldbad:-none}"
echo "scored rows: $n; calls per run: $((n*2)); baseline calls (3 runs): $((n*6))"
python3 "$HERE/report.py" --selftest || fail=1
[ -z "$cells$sevbad$gtbad$baitbad$delbad$fieldbad" ] || fail=1
echo "model calls made: 0"
[ $fail -eq 0 ] && echo "DRY RUN PASS" || echo "DRY RUN FAIL"
exit $fail
