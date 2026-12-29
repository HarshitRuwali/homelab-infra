#!/usr/bin/env bash
# run.sh - run the module test suites listed in tests/suites.tsv in parallel
# lanes and print a summary. Exit 0 only when every selected suite passed.
#
#   tests/run.sh [--tier fast|nightly|all] [--module M] [--needs LIST|auto]
#                [--jobs N] [--list] [--timeout SECONDS] [--keep-logs DIR]
#
#   --tier T       fast (default), nightly or all.
#   --module M     only the suites of module M (the directory name; "repo" for
#                  the top-level tests/ and .github/scripts/). Repeatable.
#   --needs LIST   comma separated needs to run: none, docker, root, pdf-runtime.
#                  Default "auto": none always; docker when `docker info` works;
#                  root when running as uid 0; pdf-runtime when
#                  ARTIFACTS_PDF_RUNTIME is set. With auto, a suite whose need
#                  is not met is reported as SKIP. With an explicit LIST every
#                  suite needing something outside it is left out of the run and
#                  the ones inside it must work (a missing docker is a failure).
#   --jobs N       parallel lanes (default: the CPU count, at most 8).
#   --list         print the selected suites and exit.
#   --timeout S    per-suite limit in seconds (default 900).
#   --keep-logs D  keep each suite's output in directory D.
#
# The table is tests/suites.tsv (tab separated: file, module, tier, needs,
# command); the consistency suite tests/suites-consistency-test.sh keeps it
# complete. Commands run from the repository root, slowest first by the seconds
# in tests/suite-times.tsv (a suite it does not list starts before all of them;
# ties keep table order), so the lanes finish together. Run it in the shared
# image for a CI-like environment:
#
#   docker build -t homelab-test tests/image
#   docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp -v "$PWD":/repo:ro \
#     homelab-test ./tests/run.sh --tier fast

set -uo pipefail
ROOT="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)"
TABLE="${SUITES_TABLE:-$ROOT/tests/suites.tsv}"
TIMES="${SUITE_TIMES:-$ROOT/tests/suite-times.tsv}"

tier=fast needs=auto jobs="" list=0 limit=900 keep=""
modules=()
usage() { sed -n '2,/^$/p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//; /^$/d'; }
need_value() { (($# >= 2)) || { echo "run.sh: $1 needs a value" >&2; usage >&2; exit 2; }; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --tier) need_value "$@"; tier="$2"; shift 2 ;;
    --module) need_value "$@"; modules+=("$2"); shift 2 ;;
    --needs) need_value "$@"; needs="$2"; shift 2 ;;
    --jobs|-j) need_value "$@"; jobs="$2"; shift 2 ;;
    --timeout) need_value "$@"; limit="$2"; shift 2 ;;
    --keep-logs) need_value "$@"; keep="$2"; shift 2 ;;
    --list) list=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "run.sh: unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done
case "$tier" in fast|nightly|all) ;; *) echo "run.sh: --tier must be fast, nightly or all" >&2; exit 2 ;; esac
[[ -z "$jobs" ]] && jobs="$(nproc 2>/dev/null || echo 4)" && ((jobs > 8)) && jobs=8
[[ "$jobs" =~ ^[1-9][0-9]*$ ]] || { echo "run.sh: --jobs must be a positive integer" >&2; exit 2; }
[[ "$limit" =~ ^[1-9][0-9]*$ ]] || { echo "run.sh: --timeout must be a positive integer" >&2; exit 2; }
[[ -r "$TABLE" ]] || { echo "run.sh: cannot read $TABLE" >&2; exit 2; }

# Which needs are available here (auto mode only).
have() {
  case "$1" in
    none) return 0 ;;
    docker) command -v docker >/dev/null 2>&1 && timeout 10 docker info >/dev/null 2>&1 ;;
    root) [[ $EUID -eq 0 ]] ;;
    pdf-runtime) [[ -n "${ARTIFACTS_PDF_RUNTIME:-}" ]] ;;
    *) return 1 ;;
  esac
}
wanted() { # is the need selected to run?
  [[ "$needs" == auto ]] && return 0
  case ",$needs," in *",$1,"*) return 0 ;; *) return 1 ;; esac
}

# Select the rows.
sel_file=() sel_module=() sel_tier=() sel_needs=() sel_cmd=() sel_skip=()
while IFS=$'\t' read -r file module stier sneeds cmd; do
  [[ -z "$file" || "$file" == \#* ]] && continue
  [[ "$tier" != all && "$stier" != "$tier" ]] && continue
  if ((${#modules[@]})); then
    m_ok=0
    for m in "${modules[@]}"; do [[ "$m" == "$module" ]] && m_ok=1; done
    ((m_ok)) || continue
  fi
  wanted "$sneeds" || continue
  skip=""
  if [[ "$needs" == auto ]] && ! have "$sneeds"; then skip="needs $sneeds"; fi
  sel_file+=("$file"); sel_module+=("$module"); sel_tier+=("$stier"); sel_needs+=("$sneeds")
  sel_cmd+=("$cmd"); sel_skip+=("$skip")
done <"$TABLE"

if ((list)); then
  printf '%-52s %-14s %-8s %s\n' FILE MODULE TIER NEEDS
  for i in "${!sel_file[@]}"; do
    printf '%-52s %-14s %-8s %s\n' "${sel_file[i]}" "${sel_module[i]}" "${sel_tier[i]}" "${sel_needs[i]}"
  done
  exit 0
fi
if ((${#sel_file[@]} == 0)); then
  echo "run.sh: no suites selected (tier=$tier needs=$needs modules=${modules[*]:-all})" >&2
  exit 2
fi

logs="${keep:-$(mktemp -d)}"
mkdir -p "$logs"
[[ -z "$keep" ]] && trap 'rm -rf "$logs"' EXIT
cd "$ROOT" || exit 2
export PYTHONDONTWRITEBYTECODE=1

run_one() { # run_one <index>
  local i="$1" t0 t1 rc
  t0=$EPOCHREALTIME
  timeout --kill-after=10 "$limit" bash -c "${sel_cmd[i]}" >"$logs/$i.log" 2>&1 </dev/null
  rc=$?
  t1=$EPOCHREALTIME
  printf '%s %s\n' "$rc" "$(awk -v a="$t0" -v b="$t1" 'BEGIN{printf "%.1f", b-a}')" >"$logs/$i.res"
  local secs
  secs="$(cut -d' ' -f2 "$logs/$i.res")"
  if ((rc == 0)); then
    printf 'PASS  %6ss  %s\n' "$secs" "${sel_file[i]}"
  else
    printf 'FAIL  %6ss  %s (exit %s)\n' "$secs" "${sel_file[i]}" "$rc"
  fi
}

# Start order: longest expected run first, unknown suites before every known one.
declare -A secs_of=()
if [[ -r "$TIMES" ]]; then
  while IFS=$'\t' read -r f s; do
    [[ -z "$f" || "$f" == \#* ]] && continue
    secs_of[$f]="$s"
  done <"$TIMES"
fi
order=()
while IFS=$'\t' read -r _ i; do order+=("$i"); done < <(
  for i in "${!sel_file[@]}"; do printf '%s\t%s\n' "${secs_of[${sel_file[i]}]:-999999}" "$i"; done | sort -t$'\t' -k1,1gr -k2,2n -s)

start=$EPOCHREALTIME
running=0
for i in "${order[@]}"; do
  if [[ -n "${sel_skip[i]}" ]]; then
    printf 'SKIP  %7s  %s (%s)\n' "" "${sel_file[i]}" "${sel_skip[i]}"
    continue
  fi
  while ((running >= jobs)); do wait -n; running=$((running - 1)); done
  run_one "$i" &
  running=$((running + 1))
done
wait
end=$EPOCHREALTIME

pass=0 fail=0 skip=0 failed=()
for i in "${!sel_file[@]}"; do
  if [[ -n "${sel_skip[i]}" ]]; then skip=$((skip + 1)); continue; fi
  read -r rc _ <"$logs/$i.res" 2>/dev/null || rc=255
  if [[ "$rc" == 0 ]]; then pass=$((pass + 1)); else fail=$((fail + 1)); failed+=("$i"); fi
done

for i in "${failed[@]}"; do
  printf '\n==== FAILED: %s (%s)\n' "${sel_file[i]}" "${sel_cmd[i]}"
  # A long suite can print its failing check well before the end.
  head -n -60 "$logs/$i.log" | sed 's/\x1b\[[0-9;]*m//g' \
    | grep -aE '(^|[^[:alnum:]_])(FAIL|FAILED|ERROR|not ok)([^[:alnum:]_]|$)' | head -n 20
  printf -- '---- last 60 lines ----\n'
  tail -n 60 "$logs/$i.log"
done

printf '\n%d passed, %d failed, %d skipped, %d suites, wall %.1fs (tier=%s, jobs=%s)\n' \
  "$pass" "$fail" "$skip" "${#sel_file[@]}" "$(awk -v a="$start" -v b="$end" 'BEGIN{print b-a}')" "$tier" "$jobs"
((fail == 0))
