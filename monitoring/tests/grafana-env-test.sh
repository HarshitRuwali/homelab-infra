#!/usr/bin/env bash
# grafana-env-test.sh - run write_grafana_config from scripts/lxc-install.sh with
# every path moved into a temporary directory, and check the Matrix values in the
# environment file it writes: a re-run keeps what Ansible put there.
#
#   bash monitoring/tests/grafana-env-test.sh
#
# Needs only bash and coreutils. INSTALLER names another copy of the script.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
INSTALLER="${INSTALLER:-$ROOT/scripts/lxc-install.sh}"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
fails=0
ENV_FILE="$TMP/etc/default/grafana-monitoring"

for fn in write_env_assignment write_grafana_config; do
  sed -n "/^$fn() {/,/^}/p" "$INSTALLER"
done | sed "s#/etc/#$TMP/etc/#g; s#/var/lib/#$TMP/var/lib/#g" > "$TMP/functions.sh"

write_config() { # [VAR=value...]: one installer run
  env -u MATRIX_WEBHOOK_API_KEY -u MATRIX_ALERT_ROOM_ID -u MATRIX_SECURITY_ROOM_ID \
    GRAFANA_ADMIN_PASSWORD=pw ROOT_DIR="$ROOT" "$@" bash -c '
      set -euo pipefail
      log() { :; }; fail() { echo "$*" >&2; exit 1; }; chown() { :; }
      . "$1"; write_grafana_config' _ "$TMP/functions.sh"
}
expect() { # <label> <key> <value>: the one line for the key
  if [[ "$(grep "^$2=" "$ENV_FILE")" == "$2=\"$3\"" ]]; then
    printf 'ok   %s\n' "$1"
  else
    printf 'FAIL %s: %s\n' "$1" "$(grep "^$2=" "$ENV_FILE" || echo "no $2")"
    fails=$((fails + 1))
  fi
}

mkdir -p "$TMP/etc/default"
write_config MATRIX_WEBHOOK_API_KEY=first || { echo "FAIL the first run failed"; exit 1; }
expect "a first run writes the value it is given" MATRIX_WEBHOOK_API_KEY first
expect "a first run without a room leaves it empty" MATRIX_SECURITY_ROOM_ID ""

# What the grafana_alerting role leaves behind.
printf 'MATRIX_WEBHOOK_API_KEY="k=1&/x"\nMATRIX_ALERT_ROOM_ID="!a:example.org"\nMATRIX_SECURITY_ROOM_ID="!s:example.org"\n' > "$ENV_FILE"
write_config || { echo "FAIL the second run failed"; exit 1; }
expect "a re-run keeps the relay key" MATRIX_WEBHOOK_API_KEY 'k=1&/x'
expect "a re-run keeps the alert room" MATRIX_ALERT_ROOM_ID '!a:example.org'
expect "a re-run keeps the security room" MATRIX_SECURITY_ROOM_ID '!s:example.org'
write_config MATRIX_SECURITY_ROOM_ID='!new:example.org' || { echo "FAIL the third run failed"; exit 1; }
expect "a value from .env wins" MATRIX_SECURITY_ROOM_ID '!new:example.org'
expect "and the others stay" MATRIX_ALERT_ROOM_ID '!a:example.org'
expect "the other settings are written once" GF_SECURITY_ADMIN_PASSWORD pw

exit "$((fails > 0))"
