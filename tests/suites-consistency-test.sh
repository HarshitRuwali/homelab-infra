#!/usr/bin/env bash
# suites-consistency-test.sh - a test file must never sit unrun again.
#
# Every *.sh and *.py under a tests/ directory (and .github/scripts/*-test.sh)
# has to be a row in tests/suites.tsv or an entry, with a reason, in
# tests/suites-allowlist.tsv. The reverse holds too: a row or an allowlist entry
# naming a file that is gone fails, and so does a malformed row. The runner's own
# argument errors are checked here too.
#
#   tests/suites-consistency-test.sh
#
# memory/ is outside the check: it carries its own tests and CI.
# shellcheck disable=SC2015  # ok always succeeds, so A && ok || no is an if-else here
set -uo pipefail
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." || exit 1

TABLE="${SUITES_TABLE:-tests/suites.tsv}"
ALLOW="${SUITES_ALLOWLIST:-tests/suites-allowlist.tsv}"
TIMES="${SUITE_TIMES:-tests/suite-times.tsv}"
PASS=0 FAIL=0
ok() { PASS=$((PASS + 1)); }
no() { FAIL=$((FAIL + 1)); printf 'FAIL  %s\n' "$*"; }

declare -A in_table in_allow
rows=0

# --- the table: shape, existence, uniqueness --------------------------------
while IFS=$'\t' read -r file module tier needs cmd extra; do
  [[ -z "$file" || "$file" == \#* ]] && continue
  rows=$((rows + 1))
  if [[ -z "$module" || -z "$tier" || -z "$needs" || -z "$cmd" || -n "$extra" ]]; then
    no "$TABLE: $file: want exactly 5 tab separated columns (file module tier needs command)"; continue
  fi
  [[ -n "${in_table[$file]:-}" ]] && no "$TABLE: $file is listed twice"
  in_table[$file]=1
  [[ -f "$file" ]] && ok || no "$TABLE: $file is listed but the file does not exist"
  [[ "$tier" == fast || "$tier" == nightly ]] && ok || no "$TABLE: $file: tier '$tier' is not fast or nightly"
  case "$needs" in none | root | docker | pdf-runtime) ok ;; *) no "$TABLE: $file: needs '$needs' is not none, root, docker or pdf-runtime" ;; esac
  [[ "$cmd" == *"$(basename "$file")"* ]] && ok || no "$TABLE: $file: the command does not mention $(basename "$file")"
  [[ "$module" == repo || -d "$module" ]] && ok || no "$TABLE: $file: module '$module' is not a directory (use repo for tests/ and .github/scripts/)"
done <"$TABLE"
((rows > 0)) && ok || no "$TABLE has no rows"

# --- run.sh: an option without its value is an error, not an endless loop -----
for opt in --tier --module --needs --jobs -j --timeout --keep-logs; do
  out="$(ulimit -v 2000000; timeout 10 tests/run.sh --list "$opt" 2>&1)"; rc=$?
  [[ "$rc" == 2 && "$out" == *"$opt needs a value"* ]] && ok || no "tests/run.sh $opt without a value: exit $rc, want 2 and a message"
done

# --- the allowlist: existence, reason, not also a row -----------------------
while IFS=$'\t' read -r file reason extra; do
  [[ -z "$file" || "$file" == \#* ]] && continue
  in_allow[$file]=1
  [[ -f "$file" ]] && ok || no "$ALLOW: $file is allowlisted but the file does not exist"
  [[ -n "$reason" && -z "$extra" ]] && ok || no "$ALLOW: $file: want exactly 2 columns (file, reason)"
  [[ -n "${in_table[$file]:-}" ]] && no "$ALLOW: $file is in the allowlist and in the table"
done <"$ALLOW"

# --- every test-shaped file is accounted for --------------------------------
found=0
while IFS= read -r f; do
  f="${f#./}"
  found=$((found + 1))
  if [[ -n "${in_table[$f]:-}" || -n "${in_allow[$f]:-}" ]]; then ok
  else no "$f is not in $TABLE or $ALLOW: add a row (or an allowlist entry with a reason)"; fi
done < <(find . \( -path ./memory -o -path ./.git -o -path ./.claude -o -name node_modules -o -name __pycache__ \) -prune -o \
  -type f \( -path '*/tests/*.sh' -o -path '*/tests/*.py' -o -path './.github/scripts/*-test.sh' \) -print | sort)
((found > 0)) && ok || no "found no test files at all: the discovery patterns are broken"

# --- the start-order times: every row a suite of the table, in seconds --------
# A suite with no row is fine (run.sh starts it first); a stale row is not.
while IFS=$'\t' read -r file secs extra; do
  [[ -z "$file" || "$file" == \#* ]] && continue
  [[ -n "${in_table[$file]:-}" ]] && ok || no "$TIMES: $file is not a row of $TABLE"
  [[ "$secs" =~ ^[0-9]+(\.[0-9]+)?$ && -z "$extra" ]] && ok || no "$TIMES: $file: want 2 columns, file and seconds"
done <"$TIMES"

printf '%d checks passed, %d failed (%d table rows, %d test-shaped files found)\n' "$PASS" "$FAIL" "$rows" "$found"
((FAIL == 0))
