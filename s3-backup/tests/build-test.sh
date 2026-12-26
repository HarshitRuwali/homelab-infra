#!/usr/bin/env bash
#
# build-test.sh - run docker/build.sh against a fake docker whose
# `rclone version` keeps writing after its first line, as the real one can.
# build.sh prints only that first line and must still exit 0: a reader that
# stops early would end the writer with a broken pipe, and pipefail would
# then fail the build.
#
#   ./tests/build-test.sh
#
set -uo pipefail
REPO="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)"
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT

cat > "$TMP/docker" <<'FAKE'
#!/usr/bin/env bash
case "$1 ${*: -2}" in
  "build "*) exit 0 ;;
  "run restic version") echo "restic 0.17.3" ;;
  "run rclone version")
    echo "rclone v1.68.2"
    sleep 0.3
    for i in $(seq 1 50); do echo "- detail line $i"; done ;;
  *) echo "fake docker: unexpected: $*" >&2; exit 2 ;;
esac
FAKE
chmod +x "$TMP/docker"

PASS=0; FAIL=0
check() { # check <condition-status> <message>
  if [[ "$1" == 0 ]]; then printf '  PASS %s\n' "$2"; PASS=$((PASS+1))
  else printf '  FAIL %s\n' "$2"; FAIL=$((FAIL+1)); fi
}

out="$(PATH="$TMP:$PATH" bash "$REPO/docker/build.sh" 2>&1)"; rc=$?
check "$rc" "build.sh exits 0 when rclone keeps writing (rc=$rc)"
grep -qx "rclone v1.68.2" <<<"$out"; check $? "the rclone version line is printed"
! grep -q "detail line" <<<"$out"; check $? "only the first rclone line is printed"

echo "$PASS passed, $FAIL failed"
[[ "$FAIL" == 0 ]]
