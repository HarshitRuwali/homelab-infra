#!/usr/bin/env bash
#
# walkman-test.sh - run the pure name helpers of music/walkman.py (fat_safe,
# fix_mojibake, strip_accents) in a python container. No ffmpeg, no network and
# no music files are involved; the script is mounted read-only.
#
#   ./tests/walkman-test.sh
#
# Needs docker. PYTHON_IMAGE can name another python 3 image.
set -uo pipefail
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." || exit 1

PASS=0; FAIL=0
ok() { printf '  \033[32mPASS\033[0m %s\n' "$*"; PASS=$((PASS+1)); }
no() { printf '  \033[31mFAIL\033[0m %s\n' "$*"; FAIL=$((FAIL+1)); }

PYTHON_IMAGE="${PYTHON_IMAGE:-python:3.12-slim}"
WALKMAN="${WALKMAN_PY:-music/walkman.py}"
[[ -f "$WALKMAN" ]] || { echo "missing $WALKMAN, cannot check"; exit 1; }

echo "== walkman.py name helpers =="
while IFS= read -r line; do
  case "$line" in
    PASS\ *) ok "${line#PASS }" ;;
    FAIL\ *) no "${line#FAIL }" ;;
  esac
done < <(docker run --rm -i -v "$(dirname "$(readlink -f "$WALKMAN")"):/src:ro" \
           -e "WALKMAN_FILE=/src/$(basename "$WALKMAN")" "$PYTHON_IMAGE" python3 -I - <<'PY'
import importlib.util
import os

spec = importlib.util.spec_from_file_location("walkman", os.environ["WALKMAN_FILE"])
w = importlib.util.module_from_spec(spec)
spec.loader.exec_module(w)


def check(text, got, want):
    print(("PASS " if got == want else "FAIL ") + f"{text} (got {got!r}, want {want!r})")


# fat_safe: characters FAT and exFAT reject become spaces, runs collapse,
# quotes become apostrophes, trailing dots and spaces go, nothing is empty.
check("fat_safe replaces : | ? with spaces", w.fat_safe("a:b|c?.mp3"), "a b c .mp3")
check("fat_safe turns a double quote into an apostrophe", w.fat_safe('He said "hi"'), "He said 'hi'")
check("fat_safe collapses runs of spaces", w.fat_safe("a   b"), "a b")
check("fat_safe drops trailing dots and spaces", w.fat_safe("trail. "), "trail")
check("fat_safe never returns an empty name (empty)", w.fat_safe(""), "_")
check("fat_safe never returns an empty name (dots)", w.fat_safe("..."), "_")
check("fat_safe keeps a plain name", w.fat_safe("Artist - Title.mp3"), "Artist - Title.mp3")
check("fat_safe keeps accents", w.fat_safe("Señorita"), "Señorita")
long = w.fat_safe("x" * 200)
check("fat_safe limits the length to 120", len(long), 120)
check("fat_safe honours a custom limit", w.fat_safe("abcdef", limit=3), "abc")
check("fat_safe does not end a truncated name with a space", w.fat_safe("ab " + "c" * 10, limit=3), "ab")

# fix_mojibake: CP437-decoded UTF-8 is repaired; anything else is untouched.
check("fix_mojibake repairs a CP437 name", w.fix_mojibake("Sen╠âorita"), "Señorita")
check("fix_mojibake leaves a correct accented name", w.fix_mojibake("Beyoncé"), "Beyoncé")
check("fix_mojibake leaves ASCII", w.fix_mojibake("plain"), "plain")
check("fix_mojibake leaves a name that is not CP437", w.fix_mojibake("日本語"), "日本語")

# strip_accents: search text without combining marks.
check("strip_accents removes a tilde", w.strip_accents("Señorita"), "Senorita")
check("strip_accents removes several accents", w.strip_accents("Beyoncé Ünïcode"), "Beyonce Unicode")
check("strip_accents leaves ASCII", w.strip_accents("plain"), "plain")
PY
)

(( PASS + FAIL > 0 )) || no "the python container produced no result (is docker able to run $PYTHON_IMAGE?)"

# Every option music-sync hands to Sockseek must exist in the pinned version
# (music/sockseek-options.txt, taken from its --help). Covers the body of
# sockseek_run() and each sockseek_run call with its continuation lines.
echo "== music-sync passes only options Sockseek knows =="
SYNC="${MUSIC_SYNC:-music/music-sync}"
OPTS="${SOCKSEEK_OPTIONS:-music/sockseek-options.txt}"
used=$(awk '
  /^sockseek_run\(\) *\{/ { infn=1 }
  infn { print; if (/^}/) infn=0; next }
  /^[[:space:]]*skip=\(/ { print }
  /^[[:space:]]*sockseek_run / { cont=1 }
  cont { print; if (!/\\$/) cont=0 }
' "$SYNC" | sed 's/[[:space:]]#.*//' | grep -oE -- '--[a-z][a-z0-9-]+' | grep -vxE -- '--rm' | sort -u)
[[ -n "$used" ]] || no "found no Sockseek options in $SYNC (did sockseek_run move?)"
for o in $used; do
  if grep -qxF -- "$o" "$OPTS"; then ok "sockseek accepts $o"; else no "sockseek has no option $o (see $OPTS)"; fi
done

echo
printf '%d passed, %d failed\n' "$PASS" "$FAIL"
(( FAIL == 0 ))
