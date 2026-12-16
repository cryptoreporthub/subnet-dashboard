#!/usr/bin/env bash
# Usage: export.sh [--run NAME] [--rep N] [case ...]   (default: every non-excluded case)
# Writes one sealed export per case under ${HILLCLIMB_ROOT:-$TMPDIR/hillclimb-cases}/<opaque>/
# and prints one TSV line per case: case, dir, pin(full), base, status (ok | FAIL:reason).
# The directory name is opaque (hash of [run+]case+rep) so the runner's cwd does not leak the case id.
# The mapping is appended to <root>/index.tsv, outside every export.
set -uo pipefail
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
GATE=$(dirname "$HERE")
MAIN=$(git -C "$HERE" rev-parse --show-toplevel)
ROOT=${HILLCLIMB_ROOT:-${TMPDIR:-/tmp}/hillclimb-cases}
REP=0; RUN=""
if [ "${1:-}" = "--run" ]; then RUN=$2; shift 2; fi
if [ "${1:-}" = "--rep" ]; then REP=$2; shift 2; fi
mkdir -p "$ROOT"

if [ $# -eq 0 ]; then
  set -- $(awk -F'\t' 'NR>1 && $6!="excluded"{print $1}' "$GATE/cases.tsv")
fi

# Narrative and process paths: review verdicts, PR numbers, agent logs. They are stripped from both
# commits of the export unless the diff touches them, so they cannot name the answer.
STRIP_RE='^(cursor-agents-communication|docs|queue|handoffs|attached_assets|artifacts|results)/|^(CHANGELOG|AGENTS|DEPLOY|replit)\.md$|^_ci/mission_control_[^/]*\.md$'

# Patch rows: the fix commit's own tests/ files tell the runner what the fix guards, so they are
# stripped from both exported commits (the patch itself only reverses production hunks).
fix_tests() { # pin keepfile ; tests/ files the pin commit touched, minus keepfile
  git -C "$MAIN" -c core.quotepath=off diff-tree --no-commit-id --name-only -r "$1" -- tests | grep -vxFf "$2"
}

# With --run the name is keyed by run, case and rep, so one run never reuses another run's export or grader dir.
opaque() { printf 'c-%s' "$(printf '%s%s:%s' "${RUN:+$RUN:}" "$1" "$REP" | sha256sum | cut -c1-12)"; }

gx() { git -C "$1" -c core.hooksPath=/dev/null -c user.name=export \
  -c user.email=export@example.invalid -c commit.gpgsign=false \
  -c core.logAllRefUpdates=false "${@:2}"; }

export_one() {
  local case=$1 row pin base split patch full dir fail=""
  row=$(awk -F'\t' -v c="$case" '$1==c' "$GATE/cases.tsv")
  [ -n "$row" ] || { printf '%s\t-\t-\t-\tFAIL:no such case\n' "$case"; return 1; }
  pin=$(cut -f4 <<<"$row"); base=$(cut -f5 <<<"$row"); split=$(cut -f6 <<<"$row"); patch=$(cut -f11 <<<"$row")
  [ "$split" != "excluded" ] || { printf '%s\t-\t-\t-\tFAIL:excluded row, not run\n' "$case"; return 1; }
  full=$(git -C "$MAIN" rev-parse --verify --quiet "$pin^{commit}") \
    || { printf '%s\t-\t%s\t%s\tFAIL:pin does not resolve\n' "$case" "$pin" "$base"; return 1; }
  dir=$ROOT/$(opaque "$case")
  rm -rf "$dir"; mkdir -p "$dir"
  printf '%s\t%s\t%s\n' "$(basename "$dir")" "$case" "$REP" >> "$ROOT/index.tsv"

  if [[ "$base" =~ ^[0-9a-f]{40}$ ]]; then
    local bfull; bfull=$(git -C "$MAIN" rev-parse --verify --quiet "$base^{commit}") \
      || { printf '%s\t%s\t%s\t%s\tFAIL:base does not resolve\n' "$case" "$dir" "$full" "$base"; return 1; }
    local keep="$ROOT/.keep-$(basename "$dir")" gone="$ROOT/.gone-$(basename "$dir")"
    { git -C "$MAIN" -c core.quotepath=off diff --name-only "$bfull" "$full"
      [ -z "$patch" ] || sed -n 's|^diff --git a/\(.*\) b/.*|\1|p' "$GATE/$patch"; } | sort -u > "$keep"
    git init -q --template= -b export "$dir" || fail="git init"
    git -C "$MAIN" archive "$bfull" | tar -x --no-same-owner -C "$dir" || fail="archive base"
    strip_narrative "$dir" "$bfull" "$keep" > "$gone.base"
    [ -z "$patch" ] || strip_fix_tests "$dir" "$full" "$keep" >> "$gone.base"
    gx "$dir" add -f -A . && gx "$dir" commit -q --allow-empty -m base || fail="commit base"
    find "$dir" -mindepth 1 -maxdepth 1 ! -name .git -exec rm -rf {} +
    git -C "$MAIN" archive "$full" | tar -x --no-same-owner -C "$dir" || fail="archive pin"
    strip_narrative "$dir" "$full" "$keep" > "$gone.pin"
    [ -z "$patch" ] || strip_fix_tests "$dir" "$full" "$keep" >> "$gone.pin"
    if [ -n "$patch" ]; then # seeded row on the fix commit: the second commit is the fix's production hunks reversed
      git -C "$dir" apply "$GATE/$patch" 2>/dev/null || fail="apply $patch"
    fi
    gx "$dir" add -f -A . && gx "$dir" commit -q --allow-empty -m change || fail="commit pin"
    rm -rf "$dir/.git/logs" "$dir/.git/COMMIT_EDITMSG"
    [ -z "$fail" ] || { printf '%s\t%s\t%s\t%s\tFAIL:%s\n' "$case" "$dir" "$full" "$base" "$fail"; return 1; }
    fail=$(verify_pr "$dir" "$full" "$bfull" "$patch" "$gone")
    rm -f "$keep" "$gone".base "$gone".pin
  else
    printf '%s\t%s\t%s\t%s\tFAIL:base is not a 40-hex commit\n' "$case" "$dir" "$full" "$base"; return 1
  fi
  if [ -z "$fail" ]; then
    printf '%s\t%s\t%s\t%s\tok\n' "$case" "$dir" "$full" "$base"
  else
    printf '%s\t%s\t%s\t%s\tFAIL:%s\n' "$case" "$dir" "$full" "$base" "$fail"; return 1
  fi
}

leak_check() { # no harness files and no answer-bearing hillclimb dir in the export
  [ ! -e "$1/hillclimb" ] || echo "hillclimb/ present in export; "
}

strip_narrative() { # dir commit keepfile ; removes STRIP_RE files not in keepfile, prints what it removed
  local dir=$1 commit=$2 keep=$3 list
  list=$(git -C "$MAIN" -c core.quotepath=off ls-tree -r --name-only "$commit" | grep -E "$STRIP_RE" | grep -vxFf "$keep")
  [ -z "$list" ] && return 0
  printf '%s\n' "$list" | (cd "$dir" && xargs -d '\n' rm -f --)
  printf '%s\n' "$list"
}

strip_fix_tests() { # dir pin keepfile ; removes the fix commit's tests/ files, prints what it removed
  local list; list=$(fix_tests "$2" "$3")
  [ -z "$list" ] && return 0
  printf '%s\n' "$list" | (cd "$1" && xargs -d '\n' rm -f --)
  printf '%s\n' "$list"
}

tree_minus() { # commit removedfile ; ls-tree of the commit in the main clone without the removed paths
  git -C "$MAIN" -c core.quotepath=off ls-tree -r "$1" | awk -F'\t' -v rf="$2" 'BEGIN{while((getline l < rf)>0) r[l]=1} !($2 in r)'
}

verify_pr() { # dir full bfull patch gone-prefix
  local dir=$1 full=$2 bfull=$3 patch=${4:-} gone=$5 n want got
  if [ -z "$patch" ]; then
    [ "$(git -C "$dir" -c core.quotepath=off ls-tree -r HEAD)" = "$(tree_minus "$full" "$gone.pin")" ] || echo "HEAD tree != pin tree minus stripped paths; "
  else
    want=$(sed -n 's|^diff --git a/\(.*\) b/.*|\1|p' "$GATE/$patch" | sort)
    got=$(git -C "$dir" diff --name-only HEAD~1 HEAD | sort)
    [ -n "$want" ] && [ "$want" = "$got" ] || echo "patch files != export diff files; "
  fi
  [ "$(git -C "$dir" -c core.quotepath=off ls-tree -r HEAD~1)" = "$(tree_minus "$bfull" "$gone.base")" ] || echo "HEAD~1 tree != base tree minus stripped paths; "
  [ -z "$(git -C "$dir" status --porcelain --ignored)" ] || echo "worktree not clean; "
  [ "$(git -C "$dir" log --all --oneline | wc -l)" = 2 ] || echo "git log --all != 2 commits; "
  [ "$(git -C "$dir" rev-list --all --count)" = 2 ] || echo "rev-list --all != 2; "
  [ -z "$(git -C "$dir" remote -v)" ] || echo "remote present; "
  [ "$(git -C "$dir" for-each-ref | wc -l)" = 1 ] || echo "refs != 1; "
  [ -z "$(git -C "$dir" stash list)" ] || echo "stash present; "
  [ -z "$(git -C "$dir" reflog)" ] || echo "reflog present; "
  [ ! -e "$dir/.git/logs" ] || echo ".git/logs present; "
  [ ! -e "$dir/.git/objects/info/alternates" ] || echo "alternates present; "
  [ ! -e "$dir/.git/refs/stash" ] || echo "stash ref; "
  ! git -C "$dir" cat-file -e "$full^{commit}" 2>/dev/null || echo "original pin commit reachable; "
  ! git -C "$dir" cat-file -e "$bfull^{commit}" 2>/dev/null || echo "original base commit reachable; "
  ! grep -qE 'url|remote|branch "(main|master)"' "$dir/.git/config" || echo "config has remote/url; "
  leak_check "$dir"
}

rc=0
for c in "$@"; do export_one "$c" || rc=1; done
exit $rc
