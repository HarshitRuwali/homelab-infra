#!/usr/bin/env bash
#
# smoke-test.sh - drive the full backup flow against a mocked docker daemon.
#
# Verifies the orchestration, not restic/rclone themselves: phase ordering,
# maintenance-mode handling, dump verification, metrics output, and that every
# safety guard actually refuses to run. Needs root, so run it via
# tests/run.sh, which does it in a throwaway container.
#
set -uo pipefail

REPO="${REPO:-/opt/s3-backup}"
T="$(mktemp -d)"
export FAKE_DOCKER_LOG="$T/docker.log"
export FAKE_DOCKER_STATE="$T/state"
export PATH="$T/bin:$PATH"
mkdir -p "$T/bin" "$T/state"
cp "$REPO/tests/fake-docker" "$T/bin/docker"

PASS=0; FAIL=0
ok()   { printf '  \033[32mPASS\033[0m %s\n' "$*"; PASS=$((PASS+1)); }
no()   { printf '  \033[31mFAIL\033[0m %s\n' "$*"; FAIL=$((FAIL+1)); }
check() { if eval "$1"; then ok "$2"; else no "$2"; fi; }
check_eq() { # check_eq <actual> <expected> <label>
  if [[ "$1" == "$2" ]]; then ok "$3"; else no "$3 (want '"'"'$2'"'"', got '"'"'$1'"'"')"; fi
}

# --- fake HDD ---------------------------------------------------------------
HDD="$T/hdd"
mkdir -p "$HDD/immich/library/user1" "$HDD/immich/profile" \
         "$HDD/nextcloud/data/alice/files" "$HDD/nextcloud/config"
echo photo > "$HDD/immich/library/user1/IMG_0001.jpg"
echo doc   > "$HDD/nextcloud/data/alice/files/notes.txt"
echo cfg   > "$HDD/nextcloud/config/config.php"

cat > "$T/backup.env" <<EOF
S3_BUCKET="test-bucket"
AWS_DEFAULT_REGION="ap-south-1"
AWS_ACCESS_KEY_ID="AKIAFAKE"
AWS_SECRET_ACCESS_KEY="fakesecret"
IMMICH_ENABLED=1
IMMICH_DB_CONTAINER="immich_postgres"
IMMICH_UPLOAD_LOCATION="$HDD/immich"
IMMICH_SYNC_DIRS="library profile"
NEXTCLOUD_ENABLED=1
NEXTCLOUD_APP_CONTAINER="nextcloud"
NEXTCLOUD_DB_CONTAINER="nextcloud-db"
NEXTCLOUD_DB_ENGINE="mysql"
NEXTCLOUD_DATA_DIR="$HDD/nextcloud/data"
NEXTCLOUD_CONFIG_DIR="$HDD/nextcloud/config"
NEXTCLOUD_MAINTENANCE_MODE="dumps_only"
HDD_MOUNTPOINT=""
CANARY_FILE=".s3-backup-canary"
STAGING_DIR="$T/staging"
RESTIC_PASSWORD_FILE="$T/restic-password"
RESTIC_CACHE_DIR="$T/cache"
LOCK_FILE="$T/lock"
METRICS_DIR="$T/metrics"
MIN_STAGING_FREE_MB=1
RESTIC_PRUNE_DAY=""
EOF
chmod 600 "$T/backup.env"
printf 'fakepassword\n' > "$T/restic-password"; chmod 600 "$T/restic-password"
mkdir -p "$T/metrics"

BK="$REPO/bin/s3-backup"
run_backup() { "$BK" --config "$T/backup.env" "$@" >"$T/out.log" 2>&1; }

echo "== guard: refuses to run without canaries =="
run_backup preflight
check '[[ $? -ne 0 ]]' "preflight fails when the canary file is missing"
check 'grep -q "canary" "$T/out.log"' "  ...and says why"

echo
echo "== install-canaries =="
run_backup --dry-run install-canaries
check '[[ $? -eq 0 && ! -e "$HDD/immich/.s3-backup-canary" ]]' "a dry run writes no canary"
run_backup install-canaries
check '[[ -f "$HDD/immich/.s3-backup-canary" ]]'   "canary written to the Immich root"
check '[[ -f "$HDD/nextcloud/data/.s3-backup-canary" ]]' "canary written to the Nextcloud data root"

echo
echo "== guard: refuses to run on an empty source =="
EMPTY="$T/empty"; mkdir -p "$EMPTY"
sed "s|IMMICH_UPLOAD_LOCATION=.*|IMMICH_UPLOAD_LOCATION=\"$EMPTY\"|" "$T/backup.env" > "$T/empty.env"
chmod 600 "$T/empty.env"
"$BK" --config "$T/empty.env" preflight >"$T/out.log" 2>&1
check '[[ $? -ne 0 ]]' "preflight fails on an empty source directory"

echo
echo "== guard: refuses to run when a container is down =="
FAKE_CONTAINERS_RUNNING=false run_backup preflight
check '[[ $? -ne 0 ]]' "preflight fails when a service container is not running"

echo
echo "== preflight passes on a healthy system =="
run_backup preflight
check '[[ $? -eq 0 ]]' "preflight succeeds"

echo
echo "== S3 reachability: transient InvalidAccessKeyId is retried and recovers =="
export S3_PREFLIGHT_RETRY_DELAY=0   # keep the test fast; real code defaults to 2s
rm -f "$FAKE_DOCKER_STATE/lsd-calls"
FAKE_LSD_FAIL_UNTIL_ATTEMPT=2 run_backup preflight
check '[[ $? -eq 0 ]]' "preflight succeeds once the key propagates"
check '[[ "$(cat "$FAKE_DOCKER_STATE/lsd-calls")" == "3" ]]' \
      "  ...after exactly 3 attempts (2 failures then success)"
check 'grep -q "a freshly created" "$T/out.log"' \
      "  ...and explains why it is retrying"

echo
echo "== S3 reachability: a permanent AccessDenied is not silently retried forever, and is diagnosed =="
rm -f "$FAKE_DOCKER_STATE/lsd-calls"
FAKE_LSD_ALWAYS_FAIL=1 FAKE_LSD_ERROR="AccessDenied: Access Denied." run_backup preflight
check '[[ $? -ne 0 ]]' "preflight fails after exhausting retries"
check '[[ "$(cat "$FAKE_DOCKER_STATE/lsd-calls")" == "1" ]]' \
      "  ...AccessDenied is not a propagation delay, so it is not retried"
check 'grep -q "Access Denied" "$T/out.log"' \
      "  ...and shows the actual rclone error, not just a generic message"
check 'grep -q "rclone exit 1)" "$T/out.log"' "  ...and rclone's own exit code"
check 'grep -q "lack permission on this bucket" "$T/out.log"' \
      "  ...with a diagnosis specific to AccessDenied"

rm -f "$FAKE_DOCKER_STATE/lsd-calls"
FAKE_LSD_ALWAYS_FAIL=1 FAKE_LSD_ERROR="NoSuchBucket: The specified bucket does not exist" run_backup preflight
check 'grep -q "does not exist in this account" "$T/out.log"' \
      "  ...and a different diagnosis for NoSuchBucket"

rm -f "$FAKE_DOCKER_STATE/lsd-calls"
FAKE_LSD_ALWAYS_FAIL=1 FAKE_LSD_ERROR="SignatureDoesNotMatch: The request signature we calculated does not match" \
  run_backup preflight
check '[[ "$(cat "$FAKE_DOCKER_STATE/lsd-calls")" == "1" ]]' \
      "SignatureDoesNotMatch (a real credential mismatch) is not retried like a propagation delay"
check 'grep -q "secret key does not match" "$T/out.log"' \
      "  ...and is diagnosed correctly"
check 'grep -q "delete that access key in IAM" "$T/out.log"' "  ...with a remedy that setup-aws acts on"
unset S3_PREFLIGHT_RETRY_DELAY

echo
echo "== full run =="
run_backup run
RC=$?
check '[[ $RC -eq 0 ]]' "s3-backup run exits 0"
[[ $RC -ne 0 ]] && { echo "--- output ---"; cat "$T/out.log"; }

check 'ls "$T"/staging/immich-db-*.sql >/dev/null 2>&1'    "Immich dump written to staging"
check 'ls "$T"/staging/nextcloud-db-*.sql >/dev/null 2>&1' "Nextcloud dump written to staging"
check '! ls "$T"/staging/*.sql.gz >/dev/null 2>&1' \
      "dumps are stored uncompressed (a gzip stream would defeat restic dedupe)"
check 'tail -1 "$T"/staging/immich-db-*.sql | grep -q "dump complete"' \
      "Immich dump has a completion trailer"

check '[[ -f "$FAKE_DOCKER_STATE/repo" ]]'       "restic repo was initialised on first use"
check '[[ -f "$FAKE_DOCKER_STATE/backup-ran" ]]' "restic backup ran"
check '[[ -f "$FAKE_DOCKER_STATE/forget-ran" ]]' "restic forget ran"
check '[[ -f "$FAKE_DOCKER_STATE/sync-ran" ]]'   "rclone sync ran"

echo
echo "== maintenance mode =="
check 'grep -q "maintenance:mode --on"  "$FAKE_DOCKER_LOG"' "Nextcloud was put into maintenance mode"
check 'grep -q "maintenance:mode --off" "$FAKE_DOCKER_LOG"' "Nextcloud was taken back out"
check '[[ "$(cat "$FAKE_DOCKER_STATE/maintenance")" == "off" ]]' "final maintenance state is off"
check '[[ $(grep -c "maintenance:mode --on" "$FAKE_DOCKER_LOG") -eq 1 ]]' "entered maintenance mode exactly once"

echo
echo "== dump correctness =="
check '! grep -q "docker exec -t" "$FAKE_DOCKER_LOG"' \
      "no dump used a TTY (which would corrupt the SQL with CRLF)"
check 'grep -q "single-transaction" "$FAKE_DOCKER_LOG"' \
      "mysqldump used --single-transaction"
check 'grep -q "pg_dumpall" "$FAKE_DOCKER_LOG"' \
      "Immich used pg_dumpall, not pg_dump"

echo
echo "== a dump without its completion trailer fails the run =="
rm -rf "$T/staging"/*; : > "$FAKE_DOCKER_LOG"
FAKE_DUMP_TRUNCATED=1 run_backup run
check '[[ $? -ne 0 ]]' "a truncated dump aborts the run"
check 'grep -q "no completion trailer" "$T/out.log"' "  ...naming the missing trailer"
check '! ls "$T"/staging/*.sql >/dev/null 2>&1' "  ...and the bad dump is not left in staging"
: > "$FAKE_DOCKER_LOG"; run_backup run   # restore a good staging state for later suites

echo
echo "== dump_complete tolerates trailing lines after the marker =="
# pg_dump 17.6+ style: marker, then "--", blank, \unrestrict, blank, plus extra blank lines.
for pad in 0 6; do
  { echo "SELECT 1;"; echo "-- PostgreSQL database dump complete"; echo "--"; echo
    echo '\unrestrict abc123'; echo; for _ in $(seq 1 "$pad"); do echo; done; } > "$T/trailer.sql"
  check "( . \"$REPO/bin/lib/common.sh\"; dump_complete \"$T/trailer.sql\" )" \
        "marker with $((pad + 4)) lines after it is accepted (plain)"
done
gzip -kf "$T/trailer.sql"
check "( . \"$REPO/bin/lib/common.sh\"; dump_complete \"$T/trailer.sql.gz\" )" "same trailer accepted in a legacy .gz"
{ echo "-- PostgreSQL database dump complete"; for _ in $(seq 1 25); do echo "x"; done; } > "$T/trailer.sql"
check '! ( . "$REPO/bin/lib/common.sh"; dump_complete "$T/trailer.sql" )' "marker 25 lines from the end is rejected"
rm -f "$T"/trailer.sql*

echo
echo "== verify_dump accepts only a dump that ends with its tool's own marker =="
# verify_dump <kind> <body-file>: run verify_dump on a copy, in a subshell
# (a failed check calls die, which exits).
vd() { # vd <name> [cluster]: verify $T/vd/<name>.sql; the file is removed on refusal
  ( . "$REPO/bin/lib/common.sh"; . "$REPO/bin/lib/dumps.sh"; verify_dump "$T/vd/$1.sql" 1024 ${2:+"$2"} ) >/dev/null 2>&1
}
mkdir -p "$T/vd"
vd_body() { for i in $(seq 1 60); do echo "INSERT INTO t VALUES ($i, 'row $i padding padding padding padding');"; done; }
# 1. mysqldump cut mid-table; a data value in the last 20 lines holds the words.
{ vd_body; echo "INSERT INTO files VALUES (1, 'Nightly DB dump complete.txt');"
  echo "INSERT INTO files VALUES (2, 'cut off here"; } > "$T/vd/mysql-cut.sql"
# 2. pg COPY block cut after a row whose text holds the words.
{ vd_body; echo "COPY public.files (id, name) FROM stdin;"; printf '1\tscreenshot of pg dump complete.png\n'
  printf '2\tcut'; } > "$T/vd/copy-cut.sql"
# 3. pg_dumpall cut a few lines into the next database after a per-database marker.
{ vd_body; echo "-- PostgreSQL database dump complete"; echo "--"; echo
  echo "\\connect postgres"; echo "SET statement_timeout = 0;"; echo "CREATE TABLE public.x (id int"; } > "$T/vd/dumpall-cut.sql"
for n in mysql-cut copy-cut dumpall-cut; do
  vd "$n" cluster; rc=$?
  check "[[ $rc -ne 0 && ! -e \"$T/vd/$n.sql\" ]]" "truncated dump ($n) is refused and removed"
done
# The same three cut dumps are refused without the cluster flag too, except the
# pg_dumpall cut, which ends in non-trailer lines after the marker.
for n in mysql-cut copy-cut dumpall-cut; do
  case "$n" in
    mysql-cut)   { vd_body; echo "INSERT INTO files VALUES (1, 'Nightly DB dump complete.txt');"; echo "INSERT INTO files VALUES (2, 'cut"; } ;;
    copy-cut)    { vd_body; echo "COPY public.files (id, name) FROM stdin;"; printf '1\tscreenshot of pg dump complete.png\n2\tcut'; } ;;
    dumpall-cut) { vd_body; echo "-- PostgreSQL database dump complete"; echo "\\connect postgres"; echo "SET x = 0;"; } ;;
  esac > "$T/vd/$n.sql"
  vd "$n"; rc=$?
  check "[[ $rc -ne 0 && ! -e \"$T/vd/$n.sql\" ]]" "truncated dump ($n) is refused and removed without the cluster flag"
done
# The four real marker forms are accepted.
for form in "-- PostgreSQL database dump complete" "-- PostgreSQL database cluster dump complete" \
            "-- Dump completed on 2026-12-07  3:04:05" "-- Dump completed"; do
  { vd_body; echo "$form"; } > "$T/vd/real.sql"
  vd real; rc=$?
  check "[[ $rc -eq 0 && -e \"$T/vd/real.sql\" ]]" "marker accepted: $form"
done
# Real tool trailers after the marker are tolerated.
{ vd_body; echo "-- PostgreSQL database dump complete"; echo "--"; echo; echo '\unrestrict abc123'; echo; } > "$T/vd/real.sql"
vd real; rc=$?; check "[[ $rc -eq 0 ]]" "pg_dump 17.6+ trailer after the marker is accepted"
# A full pg_dumpall: per-database markers, then the cluster marker.
{ vd_body; echo "-- PostgreSQL database dump complete"; echo "--"; echo
  echo "\\connect postgres"; echo "CREATE TABLE public.x (id int);"
  echo "-- PostgreSQL database dump complete"; echo "--"; echo
  echo "-- PostgreSQL database cluster dump complete"; echo "--"; echo; } > "$T/vd/dumpall.sql"
vd dumpall cluster; rc=$?
check "[[ $rc -eq 0 && -e \"$T/vd/dumpall.sql\" ]]" "full pg_dumpall (ends with the cluster marker) is accepted"
# pg_dumpall cut right after a per-database marker: no later line, so only the
# cluster requirement can refuse it.
{ vd_body; echo "-- PostgreSQL database dump complete"; echo "--"; echo; } > "$T/vd/dumpall-cut.sql"
vd dumpall-cut cluster; rc=$?
check "[[ $rc -ne 0 && ! -e \"$T/vd/dumpall-cut.sql\" ]]" "pg_dumpall cut after a per-database marker is refused and removed"
# Marker words inside a line (not the whole line) are not a marker.
{ vd_body; echo "-- PostgreSQL database dump complete and then some"; } > "$T/vd/real.sql"
vd real; rc=$?; check "[[ $rc -ne 0 ]]" "marker with extra text after it is refused"
{ vd_body; echo " -- Dump completed on x"; } > "$T/vd/real.sql"
vd real; rc=$?; check "[[ $rc -ne 0 ]]" "indented marker is refused"
rm -rf "$T/vd"

echo
echo "== staging pruning covers plain and legacy gzip dumps =="
for n in 1 2 3 4; do
  touch -d "2025-01-0${n}" "$T/staging/immich-db-2025010${n}T000000Z.sql.gz"
done
# The one older plain dump is made here, not left over from the run above: dump names carry a
# one-second timestamp, so a run in the same second would overwrite that dump instead of adding one.
rm -f "$T"/staging/immich-db-*.sql
touch -d "2025-01-05" "$T/staging/immich-db-20250105T000000Z.sql"
run_backup run
check '[[ $(ls "$T"/staging/immich-db-* | wc -l) -eq 2 ]]' \
      "only STAGING_KEEP dumps remain across both formats"
check '! ls "$T"/staging/immich-db-*.sql.gz >/dev/null 2>&1' \
      "  ...and the legacy .sql.gz files were the ones removed"

echo
echo "== retention =="
check 'grep -E "restic .*forget " "$FAKE_DOCKER_LOG" | grep -qE -- "--group-by host( |$)"' \
      "forget groups by host only, so the keep policy spans nights"
check '! grep -E "restic .*forget " "$FAKE_DOCKER_LOG" | grep -qE -- "--group-by [a-z,]*(tags|paths)"' \
      "  ...not by tags (every snapshot has its own date tag) or paths"
check 'grep -E "restic .*backup " "$FAKE_DOCKER_LOG" | grep -qE -- "--tag [0-9]{4}-?[0-9]{2}-?[0-9]{2}"' \
      "backups still carry the per-run date tag"

echo
echo "== Immich comparison mode =="
sync_args() { grep -E "rclone .*sync " "$FAKE_DOCKER_LOG" | head -1; }
: > "$FAKE_DOCKER_LOG"; run_backup run
check 'sync_args | grep -q -- "--size-only"' "default compares by size only (no per-object HEAD)"
check 'sync_args | grep -q -- "--fast-list"' "  ...with --fast-list"
for mode in checksum modtime; do
  sed "s|^IMMICH_SYNC_DIRS=.*|IMMICH_SYNC_DIRS=\"library profile\"\nRCLONE_COMPARE=$mode|" "$T/backup.env" > "$T/cmp.env"; chmod 600 "$T/cmp.env"
  : > "$FAKE_DOCKER_LOG"; "$BK" --config "$T/cmp.env" run >"$T/cmp.log" 2>&1
  case "$mode" in
    checksum) check 'sync_args | grep -q -- "--checksum" && ! sync_args | grep -q -- "--size-only"' "RCLONE_COMPARE=checksum uses --checksum" ;;
    modtime)  check '! sync_args | grep -qE -- "--(checksum|size-only)"' "RCLONE_COMPARE=modtime adds no comparison flag" ;;
  esac
done
sed "s|^IMMICH_SYNC_DIRS=.*|RCLONE_COMPARE=bogus|" "$T/backup.env" > "$T/cmp.env"
"$BK" --config "$T/cmp.env" preflight >"$T/cmp.log" 2>&1
check '[[ $? -ne 0 ]] && grep -q "RCLONE_COMPARE must be" "$T/cmp.log"' "an unknown RCLONE_COMPARE value is rejected"

echo
echo "== restic invocation =="
check 'grep -q -- "--host" "$FAKE_DOCKER_LOG"' \
      "restic was given an explicit --host (container hostnames are random)"
check 'grep -q -- "--max-delete" "$FAKE_DOCKER_LOG"' \
      "rclone sync was given --max-delete"
check 'grep -q -- "--backup-dir" "$FAKE_DOCKER_LOG"' \
      "rclone sync was given --backup-dir"
check '! grep -qE "\-v [^ ]*hdd[^ ]*:[^ ]*[^o]$" "$FAKE_DOCKER_LOG"' \
      "HDD paths were mounted into the runner read-only"

echo
echo "== metrics =="
M="$T/metrics/s3_backup.prom"
check '[[ -f "$M" ]]' "metrics file written"
check 'grep -q "^s3_backup_success 1" "$M"' "reports success"
for p in dumps restic immich retention; do
  check "grep -q 's3_backup_phase_success{phase=\"$p\"} 1' '$M'" "phase '$p' reported successful"
done
check 'grep -q "^s3_backup_last_success_timestamp_seconds" "$M"' "last-success timestamp present"
check 'grep -q "^s3_backup_immich_remote_bytes 567890123" "$M"' "mirror size recorded from rclone"

echo
echo "== an unreadable mirror is not an empty one =="
FAKE_SIZE_FAIL=1 run_backup run
check '[[ $? -eq 0 ]]' "a failed rclone size does not fail the backup"
check '! grep -q "^s3_backup_immich_remote" "$M"' "  ...and the mirror size is left out, not reported as 0"
check 'grep -q "could not read the size" "$T/out.log"' "  ...with a warning"
CONFIG_FILE="$T/backup.env" FAKE_SIZE_FAIL=1 "$REPO/bin/s3-backup-status" >"$T/st.log" 2>&1
check 'grep -q "size unknown" "$T/st.log"' "s3-backup-status says the size is unknown"

echo
echo "== failure path =="
rm -f "$M"
FAKE_IMAGE_MISSING=1 run_backup run
check '[[ $? -ne 0 ]]' "run fails when the runner image is missing"
check 'grep -q "^s3_backup_success 0" "$M"' "  ...and the metrics say so"
check '! grep -q "^s3_backup_last_success" "$M"' "  ...with no last success, as there never was one"
check '! grep -q "^s3_backup_immich_remote" "$M"' "  ...and no mirror size, which this run never read"
CONFIG_FILE="$T/backup.env" "$REPO/bin/s3-backup-status" >"$T/st.log" 2>&1
check 'grep -q "WARNING: no successful backup on record" "$T/st.log"' "s3-backup-status warns that no run ever succeeded"

old_success=$(( $(date +%s) - 200000 ))
echo "s3_backup_last_success_timestamp_seconds $old_success" > "$M"
FAKE_IMAGE_MISSING=1 run_backup run
check_eq "$(awk '/^s3_backup_last_success_timestamp_seconds /{print $2}' "$M")" "$old_success" \
      "a failed run keeps the time of the last successful one"
CONFIG_FILE="$T/backup.env" "$REPO/bin/s3-backup-status" >"$T/st.log" 2>&1
check 'grep -q "no successful backup in over 48 hours" "$T/st.log"' "  ...so status still warns that the backup is old"

echo
echo "== dry run changes nothing =="
rm -rf "$T/staging"/*; : > "$FAKE_DOCKER_LOG"
touch "$T/staging/immich-db-1.sql" "$T/staging/immich-db-2.sql" "$T/staging/immich-db-3.sql"
snap() { ( cd "$T" && find staging metrics -type f -printf '%p %s %T@\n' | sort ); }
before="$(snap)"
HEALTHCHECK_BIN="$T/bin/curl"; printf '#!/bin/sh\necho "$*" >> "%s"\n' "$T/curl.log" > "$HEALTHCHECK_BIN"; chmod +x "$HEALTHCHECK_BIN"
{ cat "$T/backup.env"; echo 'HEALTHCHECK_URL="http://healthcheck.invalid/x"'; } > "$T/hc.env"; chmod 600 "$T/hc.env"
"$BK" --config "$T/hc.env" --dry-run run >"$T/out.log" 2>&1
check '[[ $? -eq 0 ]]' "a dry run exits 0"
check 'grep -E "restic .*backup " "$FAKE_DOCKER_LOG" | grep -q -- "--dry-run"' "--dry-run reaches restic backup"
check 'grep -E "rclone .*sync " "$FAKE_DOCKER_LOG" | grep -q -- "--dry-run"' "  ...and rclone sync"
check 'grep -E "restic .*forget " "$FAKE_DOCKER_LOG" | grep -q -- "--dry-run"' "  ...and restic forget"
check '! grep -q "maintenance:mode" "$FAKE_DOCKER_LOG"' "Nextcloud maintenance mode is not touched"
check '! grep -qE "pg_dumpall|mysqldump" "$FAKE_DOCKER_LOG"' "no database is dumped"
check_eq "$(snap)" "$before" "no dump is written or pruned, and the metrics stay as they were"
check '[[ ! -e "$T/curl.log" ]]' "no healthcheck ping is sent"
mv "$FAKE_DOCKER_STATE/repo" "$T/repo.keep"; : > "$FAKE_DOCKER_LOG"
run_backup --dry-run run
check '[[ $? -eq 0 && ! -e "$FAKE_DOCKER_STATE/repo" ]]' "with no repository yet, a dry run does not create one"
check '! grep -qE "restic (init|backup|forget)" "$FAKE_DOCKER_LOG"' "  ...and describes the restic steps instead of running them"
mv "$T/repo.keep" "$FAKE_DOCKER_STATE/repo"
FAKE_RESTIC_WRONG_PASSWORD=1 run_backup --dry-run run
check '[[ $? -ne 0 ]]' "a dry run fails when the repository cannot be opened"
check 'grep -q "restic exit 12" "$T/out.log" && grep -q "wrong password" "$T/out.log"' "  ...and says why"
"$BK" --config "$T/hc.env" run >"$T/out.log" 2>&1
check '[[ -s "$T/curl.log" ]]' "a real run does send the ping (the check above can fail)"
rm -f "$HEALTHCHECK_BIN"

echo
echo "== locking =="
( flock -n 9 || exit 1; "$BK" --config "$T/backup.env" run >"$T/lock.log" 2>&1 ) 9>"$T/lock"
check 'grep -q "another s3-backup run holds" "$T/lock.log"' "a second concurrent run is refused"

echo
echo "############ s3-backup-restore ############"
REST="$REPO/bin/s3-backup-restore"
RESTORE_ROOT_T="$T/restore"
rst() { RESTORE_ROOT="$RESTORE_ROOT_T" "$REST" --config "$T/backup.env" "$@" >"$T/rst.log" 2>&1; }

echo
echo "== safety: refuses to overwrite live data while services are running =="
rst nextcloud --in-place --yes
check '[[ $? -ne 0 ]]' "--in-place refused while Nextcloud containers are running"
check 'grep -q "still running" "$T/rst.log"' "  ...naming the containers that must be stopped"

rst immich --in-place --yes
check '[[ $? -ne 0 ]]' "--in-place refused while the Immich DB container is running"

FAKE_CONTAINERS_RUNNING=false rst nextcloud --in-place
check '[[ $? -ne 0 ]]' "--in-place without --yes refuses when stdin is not a terminal"
check 'grep -q "needs --yes" "$T/rst.log"' "  ...and says so rather than hanging on a prompt"

echo
echo "== safety: unsupported combinations are rejected, not half-done =="
rst files --include '*/x' --in-place
check '[[ $? -ne 0 ]]' "files --in-place is refused"
rst db immich --in-place
check '[[ $? -ne 0 ]]' "db --in-place is refused"
rst files
check '[[ $? -ne 0 ]]' "files without --include is refused"
check 'grep -q "needs --include" "$T/rst.log"' "  ...explaining what is missing"
rst db
check '[[ $? -ne 0 ]]' "db without a service name is refused"

echo
echo "== restores default to a fresh directory, never over live data =="
rm -rf "$RESTORE_ROOT_T"
rst db immich
check '[[ $? -eq 0 ]]' "db immich succeeds"
check 'ls "$RESTORE_ROOT_T"/*-db-immich/var/lib/s3-backup/staging/immich-db-*.sql >/dev/null 2>&1' \
      "  ...into a timestamped directory under RESTORE_ROOT"
check 'grep -q "verified immich-db" "$T/rst.log"' "  ...having verified the dump it restored"
check 'grep -q "docker compose down -v" "$T/rst.log"' \
      "  ...and printed the load procedure, including the required volume wipe"
check 'grep -q "set_config" "$T/rst.log"' "  ...including the search_path sed Immich needs"
check 'grep -qE "^  cat .*immich-db-.*\.sql " "$T/rst.log"' "  ...streaming the plain dump with cat"

rm -rf "$RESTORE_ROOT_T"
FAKE_RESTORE_LEGACY_GZ=1 rst db immich
check '[[ $? -eq 0 ]]' "a legacy .sql.gz snapshot still restores"
check 'grep -qE "gunzip -c .*immich-db-.*\.sql\.gz" "$T/rst.log"' "  ...and the printed load command uses gunzip"

rst db nextcloud
check 'grep -q "DROP DATABASE IF EXISTS" "$T/rst.log"' \
      "db nextcloud prints an engine-appropriate load procedure"
# Run the printed container commands with a stub mysql, as each image sets its env.
mkdir -p "$T/mysqlbin"; printf '#!/bin/sh\nprintf "%%s\\n" "$@"\n' > "$T/mysqlbin/mysql"; chmod +x "$T/mysqlbin/mysql"
sed -n "s/.*sh -c '\(.*\)'\$/\1/p" "$T/rst.log" > "$T/load.sh"
check_eq "$(wc -l < "$T/load.sh")" 2 "  ...of two container commands"
printed() { env -i PATH="$T/mysqlbin:$PATH" "$@" sh "$T/load.sh"; }
check 'printed MYSQL_DATABASE=cloud-db MYSQL_ROOT_PASSWORD=pw1 | grep -F "DROP DATABASE IF EXISTS \`cloud-db\`; CREATE DATABASE \`cloud-db\`" >/dev/null' \
      "  ...that recreate the database the dump was taken from"
check '[[ $(printed MYSQL_ROOT_PASSWORD=pw1 | grep -cx -- "-ppw1") -eq 2 ]]' "  ...with the MySQL root password"
check '[[ $(printed MARIADB_DATABASE=nc MARIADB_ROOT_PASSWORD=pw2 | grep -cx -- "-ppw2") -eq 2 ]]' "  ...or the MariaDB one"
check 'printed MARIADB_DATABASE=nc MARIADB_ROOT_PASSWORD=pw2 | grep -F "CREATE DATABASE \`nc\`" >/dev/null' "  ...and MariaDB's database name"

echo
echo "== a corrupt or truncated dump is caught, not handed back as good =="
rm -rf "$RESTORE_ROOT_T"; FAKE_RESTORE_CORRUPT=1 rst db immich
check '[[ $? -ne 0 ]]' "a legacy dump failing gzip integrity aborts the restore"
check 'grep -q "gzip integrity" "$T/rst.log"' "  ...saying which check failed"

rm -rf "$RESTORE_ROOT_T"; FAKE_RESTORE_TRUNCATED=1 rst db immich
check '[[ $? -ne 0 ]]' "a truncated dump is also rejected"
check 'grep -q "no completion trailer" "$T/rst.log"' \
      "  ...caught by the completion trailer"
rm -rf "$RESTORE_ROOT_T"; FAKE_RESTORE_LEGACY_GZ=1 FAKE_RESTORE_TRUNCATED=1 rst db immich
check '[[ $? -ne 0 ]] && grep -q "no completion trailer" "$T/rst.log"' \
      "a valid-gzip but truncated legacy dump is rejected by the trailer, which gzip alone would miss"

echo
echo "== dry run writes nothing =="
rm -rf "$RESTORE_ROOT_T"
rst immich --dry-run
check '[[ $? -eq 0 ]]' "immich --dry-run succeeds"
check 'grep -q -- "--dry-run" "$FAKE_DOCKER_LOG"' "  ...and propagates --dry-run to rclone"

echo
echo "== list reports what is recoverable =="
rst list
check '[[ $? -eq 0 ]]' "list succeeds"
check 'grep -q "restic snapshots" "$T/rst.log"' "  ...showing restic snapshots"
check 'grep -q "Immich mirror" "$T/rst.log"' "  ...and the Immich mirror"

echo
echo "############ s3-backup-restore-drill ############"
DRILL="$REPO/bin/s3-backup-restore-drill"
drill() { "$DRILL" --config "$T/backup.env" >"$T/drill.log" 2>&1; }
drill
check '[[ $? -eq 0 ]]' "the drill passes on a current (uncompressed) snapshot"
check 'grep -q "dump trailer present: immich-db" "$T/drill.log"' "  ...checking the trailer of the plain dump"
check '! grep -q "gzip integrity" "$T/drill.log"' "  ...without a gzip check, which a plain dump has no container for"
FAKE_RESTORE_LEGACY_GZ=1 drill
check '[[ $? -eq 0 ]] && grep -q "gzip integrity: immich-db" "$T/drill.log"' \
      "the drill still passes on a legacy .sql.gz snapshot, checking its gzip stream"
FAKE_RESTORE_TRUNCATED=1 drill
check '[[ $? -ne 0 ]] && grep -q "no completion trailer" "$T/drill.log"' "the drill fails on a dump with no trailer"

echo
echo "== the drill compares every mirrored Immich directory =="
# Immich's default layout: originals in upload/, library/ holding only a marker.
IMG="$HDD/immich-default"
mkdir -p "$IMG/library" "$IMG/upload/user1/ab"
touch "$IMG/library/.immich"
echo photo > "$IMG/upload/user1/ab/IMG_0002.jpg"
touch -d 2025-06-01 "$IMG/upload/user1/ab/IMG_0002.jpg"
sed -e "s|^IMMICH_UPLOAD_LOCATION=.*|IMMICH_UPLOAD_LOCATION=\"$IMG\"|" \
    -e 's|^IMMICH_SYNC_DIRS=.*|IMMICH_SYNC_DIRS="library upload"|' "$T/backup.env" > "$T/drill.env"
chmod 600 "$T/drill.env"
drill2() { "$DRILL" --config "$T/drill.env" >"$T/drill.log" 2>&1; }
drill2
check '[[ $? -eq 0 ]] && grep -q "right size (1 files)" "$T/drill.log"' "originals in upload/ are compared and counted"
FAKE_CHECK_MARK="+" FAKE_RESTORE_ASSET="/data/upload/user1/ab/IMG_0002.jpg" drill2
check '[[ $? -ne 0 ]] && grep -q "1 missing in S3" "$T/drill.log"' "an original the restored database names but S3 lacks fails the drill"
FAKE_CHECK_MARK="+" drill2
check '[[ $? -eq 0 ]] && grep -q "1 file(s) are newer than the last backup" "$T/drill.log"' "a file uploaded after the last backup does not"
FAKE_CHECK_MARK="*" drill2
check '[[ $? -ne 0 ]] && grep -q "1 with a different size" "$T/drill.log"' "an original with a different size fails the drill"
touch "$IMG/upload/user1/ab/IMG_0002.jpg"
FAKE_CHECK_MARK="*" drill2
check '[[ $? -eq 0 ]] && grep -q "newer than the last backup" "$T/drill.log"' "a file rewritten after the last backup does not"
FAKE_CHECK_FAIL=1 drill2
check '[[ $? -ne 0 ]]' "a comparison that could not run fails the drill"
rm -r "$IMG/upload"
drill2
check '[[ $? -ne 0 ]] && grep -q "nothing was compared" "$T/drill.log"' "finding no original at all fails the drill"

echo
echo "############ Immich only (no Nextcloud) ############"
# Reproduces the real-server failure: s3-backup-discover finds no Nextcloud,
# writes NEXTCLOUD_DB_ENGINE="UNKNOWN", and every command then refused to run
# even though Nextcloud was disabled.
NOCLOUD="$T/nonextcloud.env"
sed -e 's|^NEXTCLOUD_ENABLED=.*|NEXTCLOUD_ENABLED=0|' \
    -e 's|^NEXTCLOUD_DB_ENGINE=.*|NEXTCLOUD_DB_ENGINE="UNKNOWN"|' \
    "$T/backup.env" > "$NOCLOUD"
chmod 600 "$NOCLOUD"
rm -rf "$FAKE_DOCKER_STATE"; mkdir -p "$FAKE_DOCKER_STATE"
: > "$FAKE_DOCKER_LOG"
rm -f "$T"/staging/*.sql "$T"/staging/*.sql.gz   # earlier suites left dumps here
nc_off() { "$BK" --config "$NOCLOUD" "$@" >"$T/nc.log" 2>&1; }

nc_off preflight
check '[[ $? -eq 0 ]]' "preflight accepts NEXTCLOUD_DB_ENGINE=UNKNOWN when Nextcloud is disabled"
check '! grep -q "must be .mysql. or .postgres" "$T/nc.log"' "  ...and does not complain about the engine"

nc_off run
RC=$?
check '[[ $RC -eq 0 ]]' "a full run succeeds with Immich only"
[[ $RC -ne 0 ]] && { echo "--- output ---"; cat "$T/nc.log"; }
check 'ls "$T"/staging/immich-db-*.sql >/dev/null 2>&1' "Immich database still dumped"
check '! ls "$T"/staging/nextcloud-db-*.sql >/dev/null 2>&1' "no Nextcloud dump attempted"
check '! grep -q "maintenance:mode" "$FAKE_DOCKER_LOG"' "Nextcloud maintenance mode never touched"
check '! grep -q "mysqldump" "$FAKE_DOCKER_LOG"' "mysqldump never run"
check '[[ -f "$FAKE_DOCKER_STATE/sync-ran" ]]' "Immich mirror still synced"

nc_off install-canaries
check '[[ $? -eq 0 ]]' "install-canaries works with Nextcloud disabled"
check '[[ -f "$HDD/immich/.s3-backup-canary" ]]' "  ...and marks the Immich root"
rm -f "$HDD/nextcloud/data/.s3-backup-canary"
nc_off install-canaries
check '[[ ! -f "$HDD/nextcloud/data/.s3-backup-canary" ]]' \
      "  ...and does not mark a disabled service"

# The disabled-service check above deleted the Nextcloud canary; put it back
# before any configuration that needs it.
"$BK" --config "$T/backup.env" install-canaries >/dev/null 2>&1

echo
echo "== the reverse, and the degenerate case =="
sed 's|^IMMICH_ENABLED=.*|IMMICH_ENABLED=0|' "$T/backup.env" > "$T/nc-only.env"
chmod 600 "$T/nc-only.env"
"$BK" --config "$T/nc-only.env" preflight >"$T/nc.log" 2>&1
check '[[ $? -eq 0 ]]' "Nextcloud-only is also a valid configuration"

sed -e 's|^IMMICH_ENABLED=.*|IMMICH_ENABLED=0|' -e 's|^NEXTCLOUD_ENABLED=.*|NEXTCLOUD_ENABLED=0|' \
    "$T/backup.env" > "$T/neither.env"
chmod 600 "$T/neither.env"
"$BK" --config "$T/neither.env" preflight >"$T/nc.log" 2>&1
check '[[ $? -ne 0 ]]' "disabling both services is rejected"
check 'grep -q "nothing to back up" "$T/nc.log"' "  ...with a message saying why"

# restore the canary the other suites rely on
"$BK" --config "$T/backup.env" install-canaries >/dev/null 2>&1
rm -rf "$FAKE_DOCKER_STATE"; mkdir -p "$FAKE_DOCKER_STATE"

echo
echo "############ SECRETS_BACKEND=aws-secrets-manager ############"

# /run is tmpfs inside the container, matching the real deployment.
RTDIR="/run/s3-backup-test"
sed -e 's|^AWS_ACCESS_KEY_ID=.*|SECRETS_BACKEND="aws-secrets-manager"|' \
    -e 's|^AWS_SECRET_ACCESS_KEY=.*|SECRET_ID="homelab/s3-backup"|' \
    "$T/backup.env" > "$T/asm.env"
cat >> "$T/asm.env" <<EOF
BOOTSTRAP_AWS_ACCESS_KEY_ID="AKIABOOTSTRAP"
BOOTSTRAP_AWS_SECRET_ACCESS_KEY="bootstrap-secret"
RUNTIME_SECRET_DIR="$RTDIR"
AWSCLI_IMAGE="amazon/aws-cli:2.17.0"
EOF
chmod 600 "$T/asm.env"
rm -f "$T/restic-password"          # prove nothing falls back to the disk
rm -rf "$FAKE_DOCKER_STATE"; mkdir -p "$FAKE_DOCKER_STATE"
: > "$FAKE_DOCKER_LOG"

asm() { "$BK" --config "$T/asm.env" "$@" >"$T/out.log" 2>&1; }

echo
echo "== config validation =="
sed 's|^BOOTSTRAP_AWS_ACCESS_KEY_ID=.*|BOOTSTRAP_AWS_ACCESS_KEY_ID=""|' "$T/asm.env" > "$T/nobootstrap.env"
chmod 600 "$T/nobootstrap.env"
"$BK" --config "$T/nobootstrap.env" preflight >"$T/out.log" 2>&1
check '[[ $? -ne 0 ]]' "refuses to start with no bootstrap credential"
check 'grep -q "still needs some credential" "$T/out.log"' "  ...and explains why"

echo
echo "== full run against Secrets Manager =="
asm run
RC=$?
check '[[ $RC -eq 0 ]]' "run succeeds with the password fetched from Secrets Manager"
[[ $RC -ne 0 ]] && { echo "--- output ---"; cat "$T/out.log"; }

check '[[ ! -e "$T/restic-password" ]]' "no restic password file was created on disk"
check '[[ $(wc -l < "$FAKE_DOCKER_STATE/secret-fetches") -eq 1 ]]' "the secret was fetched exactly once"
check_eq "$(cat "$FAKE_DOCKER_STATE/secret-fetch-key" 2>/dev/null)" AKIABOOTSTRAP \
      "the fetch authenticated with the bootstrap key"
check_eq "$(cat "$FAKE_DOCKER_STATE/runner-key" 2>/dev/null)" AKIAOPERATIONAL \
      "S3 used the operational key from the secret, not the bootstrap key"

echo
echo "== the fetched password never persists =="
check '[[ ! -e "$RTDIR/restic-password" ]]' "tmpfs password file removed when the run ended"
check '! compgen -G "$RTDIR*" >/dev/null'  "tmpfs secret directory removed too"
check '! grep -q "s3cr3t-from-asm" "$T/out.log"'          "password never appears in the run log"
check '! grep -q "s3cr3t-from-asm" "$FAKE_DOCKER_LOG"'    "password never appears in a docker argument"
check '! grep -q "operational-secret" "$FAKE_DOCKER_LOG"' "S3 secret key never appears in a docker argument"
check '! grep -q "bootstrap-secret" "$FAKE_DOCKER_LOG"'   "bootstrap secret never appears in a docker argument"

echo
echo "== commands running side by side do not remove each other's password =="
FAKE_PW_PROBE="CONFIG_FILE='$T/asm.env' '$REPO/bin/s3-backup-status'" asm run
check '[[ $? -eq 0 ]]' "a backup succeeds while s3-backup-status runs"
check_eq "$(cat "$FAKE_DOCKER_STATE/pw-during-backup" 2>/dev/null)" present \
      "  ...and its password file is still there after status has finished"
check '! compgen -G "$RTDIR*" >/dev/null' "  ...and both are gone at the end"
# A command killed with SIGKILL runs no trap; the next one clears its directory,
# but not that of a command still running.
sleep 0 & dead=$!; wait "$dead"
mkdir -m 700 "$RTDIR.$dead.aaaaaa" "$RTDIR.$$.bbbbbb"
echo old | tee "$RTDIR.$dead.aaaaaa/restic-password" > "$RTDIR.$$.bbbbbb/restic-password"
asm snapshots
check '[[ ! -e "$RTDIR.$dead.aaaaaa" ]]' "the password a killed command left behind is removed"
check '[[ -s "$RTDIR.$$.bbbbbb/restic-password" ]]' "  ...but not the one of a running command"
rm -rf "$RTDIR.$$.bbbbbb"
# Under systemd: the directory the unit was given, whatever else is running.
sed "s|^RUNTIME_SECRET_DIR=.*|RUNTIME_SECRET_DIR=\"/run/s3-backup\"|" "$T/asm.env" > "$T/unit.env"; chmod 600 "$T/unit.env"
: > "$FAKE_DOCKER_LOG"
RUNTIME_DIRECTORY=/run/s3-backup-unit-test "$BK" --config "$T/unit.env" run >"$T/out.log" 2>&1
check 'grep -q -- "-v /run/s3-backup-unit-test/restic-password:" "$FAKE_DOCKER_LOG"' \
      "a systemd unit uses its own RuntimeDirectory"
check '[[ "$(sed -n "s/^RuntimeDirectory=//p" "$REPO"/systemd/*.service | sort | uniq -d)" == "" ]]' \
      "  ...and no two units share one, which either would delete on stopping"

echo
echo "== plain-text secret is taken as the password =="
rm -rf "$FAKE_DOCKER_STATE"; mkdir -p "$FAKE_DOCKER_STATE"
FAKE_SECRET_PAYLOAD="just-a-bare-password" asm run
check '[[ $? -eq 0 ]]' "a non-JSON secret is accepted as the restic password"
check_eq "$(cat "$FAKE_DOCKER_STATE/runner-key" 2>/dev/null)" AKIABOOTSTRAP \
      "with no keys in the secret, S3 falls back to the bootstrap credential"

echo
echo "== secret failures are fatal, not silent =="
rm -rf "$FAKE_DOCKER_STATE"; mkdir -p "$FAKE_DOCKER_STATE"
FAKE_SECRET_MISSING=1 asm run
check '[[ $? -ne 0 ]]' "run fails when the secret does not exist"
check 'grep -q "could not read secret" "$T/out.log"' "  ...with a clear message"
check '[[ ! -f "$FAKE_DOCKER_STATE/backup-ran" ]]' "  ...and no backup was attempted"

echo
echo "############ s3-backup-setup-aws ############"

SETUP="$REPO/bin/s3-backup-setup-aws"
CFG="$T/setup.env"
# Admin credentials come from the environment. They must be supplied explicitly:
# the key inside backup.env belongs to the backup host and is deliberately
# ignored, so these tests would otherwise fail for the right reason.
admin() { AWS_ACCESS_KEY_ID=AKIAADMIN AWS_SECRET_ACCESS_KEY=adminsecret HOME=/root "$SETUP" "$@"; }
rm -rf "$FAKE_DOCKER_STATE"; mkdir -p "$FAKE_DOCKER_STATE"
cat > "$CFG" <<'EOF'
SECRETS_BACKEND="aws-secrets-manager"
S3_BUCKET=""
AWS_DEFAULT_REGION=""
SECRET_ID=""
AWS_ACCESS_KEY_ID="stale-value-that-must-be-cleared"
AWS_SECRET_ACCESS_KEY="stale-secret"
BOOTSTRAP_AWS_ACCESS_KEY_ID=""
BOOTSTRAP_AWS_SECRET_ACCESS_KEY=""
NEXTCLOUD_DB_ENGINE="mysql"
EOF
chmod 600 "$CFG"
cp "$CFG" "$T/setup.env.orig"

echo
echo "== admin credential discovery (the sudo \$HOME trap) =="
# Reproduces: `sudo s3-backup-setup-aws --profile default` failing with
# "The config profile (default) could not be found" because $HOME is root's.
unset AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY

rm -rf /root/.aws
HOME=/root "$SETUP" --bucket b1 --region r1 --config "$CFG" >"$T/cred.log" 2>&1
check '[[ $? -ne 0 ]]'                              "fails when there are no admin credentials at all"
check 'grep -q "looked for a config directory at: /root/.aws" "$T/cred.log"' \
      "  ...and says exactly which path it tried"
check '[[ ! -d /root/.aws ]]' \
      "  ...and does not let docker fabricate an empty /root/.aws"

# A real user whose home holds the credentials, reached through SUDO_USER.
id testadmin >/dev/null 2>&1 || useradd -m testadmin >/dev/null 2>&1
ADMIN_HOME="$(getent passwd testadmin | cut -d: -f6)"
mkdir -p "$ADMIN_HOME/.aws"
printf '[default]\naws_access_key_id = AKIAADMIN\n' > "$ADMIN_HOME/.aws/credentials"
printf '[profile other]\nregion = eu-west-1\n'      > "$ADMIN_HOME/.aws/config"

: > "$FAKE_DOCKER_LOG"
HOME=/root SUDO_USER=testadmin "$SETUP" --bucket b1 --region r1 --config "$CFG" >"$T/cred.log" 2>&1
check '[[ $? -eq 0 ]]' "finds credentials in the sudo-invoking user's home"
check "grep -q \"$ADMIN_HOME/.aws:/root/.aws:ro\" \"$FAKE_DOCKER_LOG\"" \
      "  ...and mounts that directory, not root's"
check "grep -q \"aws credentials : $ADMIN_HOME/.aws\" \"$T/cred.log\"" \
      "  ...and reports which one it chose"
# backup.env defines AWS_ACCESS_KEY_ID for the backup host: a least-privilege
# key that cannot create buckets or IAM users. It must never be used as admin.
check_eq "$(cat "$FAKE_DOCKER_STATE/admin-key" 2>/dev/null)" none \
      "  ...and never authenticates with the low-privilege key from backup.env"

HOME=/root SUDO_USER=testadmin "$SETUP" --bucket b1 --region r1 --config "$CFG" \
  --profile nosuchprofile >"$T/cred.log" 2>&1
check '[[ $? -ne 0 ]]' "rejects a profile that is not defined"
check 'grep -q "profiles found: default other" "$T/cred.log"' \
      "  ...and lists the profiles that do exist"

HOME=/root SUDO_USER=testadmin "$SETUP" --bucket b1 --region r1 --config "$CFG" \
  --profile default >"$T/cred.log" 2>&1
check '[[ $? -eq 0 ]]' "accepts a profile that is defined in credentials"

: > "$FAKE_DOCKER_LOG"
mkdir -p "$T/elsewhere/.aws"; printf '[default]\n' > "$T/elsewhere/.aws/credentials"
HOME=/root "$SETUP" --bucket b1 --region r1 --config "$CFG" \
  --aws-config-dir "$T/elsewhere/.aws" >"$T/cred.log" 2>&1
check '[[ $? -eq 0 ]]' "--aws-config-dir overrides discovery"
check "grep -q \"$T/elsewhere/.aws:/root/.aws:ro\" \"$FAKE_DOCKER_LOG\"" \
      "  ...and is what gets mounted"

# Environment credentials alone are enough, with no config directory anywhere.
: > "$FAKE_DOCKER_LOG"
HOME=/root AWS_ACCESS_KEY_ID=AKIAENV AWS_SECRET_ACCESS_KEY=envsecret \
  "$SETUP" --bucket b1 --region r1 --config "$CFG" >"$T/cred.log" 2>&1
check '[[ $? -eq 0 ]]' "environment credentials work with no ~/.aws at all"
check 'grep -q "aws credentials : environment" "$T/cred.log"' "  ...and are reported as such"
check '! grep -q "/root/.aws:ro" "$FAKE_DOCKER_LOG"' "  ...with no credential directory mounted"

rm -rf "$FAKE_DOCKER_STATE"; mkdir -p "$FAKE_DOCKER_STATE"
cp "$T/setup.env.orig" "$CFG"; chmod 600 "$CFG"

echo
echo "== dry run changes nothing =="
admin --bucket b1 --region ap-south-1 --secret-id homelab/s3-backup --config "$CFG" >"$T/setup.log" 2>&1
check '[[ $? -eq 0 ]]' "dry run exits 0"
check 'diff -q "$CFG" "$T/setup.env.orig" >/dev/null' "config untouched by the dry run"
check '[[ ! -f "$FAKE_DOCKER_STATE/bucket" ]]' "no bucket created by the dry run"
check '[[ ! -f "$FAKE_DOCKER_STATE/secret" ]]' "no secret created by the dry run"
check 'grep -q "DRY RUN" "$T/setup.log"' "says it is a dry run"

echo
echo "== apply creates everything and writes the config =="
admin --bucket b1 --region ap-south-1 --secret-id homelab/s3-backup --config "$CFG" --apply >"$T/setup.log" 2>&1
RC=$?
check '[[ $RC -eq 0 ]]' "apply exits 0"
[[ $RC -ne 0 ]] && { echo "--- output ---"; cat "$T/setup.log"; }
check 'grep -q "^S3_BUCKET=\"b1\"" "$CFG"'                     "S3_BUCKET written"
check 'grep -q "^AWS_DEFAULT_REGION=\"ap-south-1\"" "$CFG"'    "AWS_DEFAULT_REGION written"
check 'grep -q "^SECRET_ID=\"homelab/s3-backup\"" "$CFG"'      "SECRET_ID written"
check 'grep -qE "^BOOTSTRAP_AWS_ACCESS_KEY_ID=\"AKIAFAKEKEY" "$CFG"' "bootstrap key written"
check 'grep -qE "^BOOTSTRAP_AWS_SECRET_ACCESS_KEY=\"fake-secret" "$CFG"' "bootstrap secret written"
check 'grep -q "^AWS_ACCESS_KEY_ID=\"\"$" "$CFG"'              "stale on-disk S3 key cleared"
check 'grep -q "^AWS_SECRET_ACCESS_KEY=\"\"$" "$CFG"'          "stale on-disk S3 secret cleared"
check '[[ "$(stat -c %a "$CFG")" == "600" ]]'                    "config still mode 0600"
check '[[ -f "$FAKE_DOCKER_STATE/secret" ]]'                     "secret created"
check 'grep -q "^create-secret$" "$FAKE_DOCKER_STATE/secret-writes"' "created rather than overwrote"
check_eq "$(cat "$FAKE_DOCKER_STATE/admin-key" 2>/dev/null)" AKIAADMIN \
      "authenticated with the admin key, not the backup host's key"

echo
echo "== the rewrite does not corrupt the config =="
check '[[ $(grep -c "^S3_BUCKET=" "$CFG") -eq 1 ]]'  "no duplicate S3_BUCKET line"
check '[[ $(grep -c "^SECRET_ID=" "$CFG") -eq 1 ]]'  "no duplicate SECRET_ID line"
check 'grep -q "^NEXTCLOUD_DB_ENGINE=\"mysql\"" "$CFG"' "unrelated settings preserved"
check 'bash -n "$CFG"'                                "config is still valid shell"

echo
echo "== nothing sensitive is printed =="
check '! grep -q "fake-secret-value" "$T/setup.log"' "no access key secret in the output"

echo
echo "== re-running is safe and preserves the restic password =="
admin --bucket b1 --region ap-south-1 --secret-id homelab/s3-backup --config "$CFG" --apply >"$T/setup2.log" 2>&1
check '[[ $? -eq 0 ]]' "second apply exits 0"
check 'grep -q "already exists" "$T/setup2.log"' "reports existing resources instead of recreating them"
check 'grep -q "reusing the restic password" "$T/setup2.log"' "reuses the stored restic password"
check '[[ $(grep -c "^create-secret$" "$FAKE_DOCKER_STATE/secret-writes") -eq 1 ]]' \
      "secret was never re-created"
S3USER=s3-backup-homelab
minted() { grep -c "^create-access-key $S3USER$" "$FAKE_DOCKER_STATE/iam-calls"; }
stored_key() { grep -oE 'AKIAFAKEKEY[0-9]+' "$FAKE_DOCKER_STATE/secret"; }
check_eq "$(minted)" 1 "no second S3 key was minted"
check_eq "$(stored_key)" "$(cat "$FAKE_DOCKER_STATE/keys-$S3USER")" "the secret still holds the S3 key pair"

# With credentials from ~/.aws there is no admin key in the environment at all.
HOME=/root SUDO_USER=testadmin "$SETUP" --bucket b1 --region ap-south-1 --config "$CFG" --apply >"$T/setup2.log" 2>&1
check '[[ $? -eq 0 ]]' "a re-run with profile credentials exits 0"
check_eq "$(minted)" 1 "  ...and mints no key either"

# Rotation as documented: the key is deleted in IAM, then setup is run again.
: > "$FAKE_DOCKER_STATE/keys-$S3USER"
admin --config "$CFG" --apply >"$T/setup2.log" 2>&1
check_eq "$(minted)" 2 "a stored key that was deleted in IAM is replaced"
check_eq "$(stored_key)" "$(cat "$FAKE_DOCKER_STATE/keys-$S3USER")" "  ...and the new one is stored"
check 'grep -q "\"restic_password\":\"..*\"" "$FAKE_DOCKER_STATE/secret"' "  ...next to the restic password"

echo
echo "== the same with SECRETS_BACKEND=file =="
rm -rf "$FAKE_DOCKER_STATE"; mkdir -p "$FAKE_DOCKER_STATE"
sed -e 's|^SECRETS_BACKEND=.*|SECRETS_BACKEND="file"|' -e 's|^\(AWS_[A-Z_]*KEY[A-Z_]*\)=.*|\1=""|' "$T/setup.env.orig" > "$CFG"
touch "$FAKE_DOCKER_STATE/user-$S3USER"      # the user exists, but no key was ever stored
admin --bucket b1 --region ap-south-1 --config "$CFG" --apply >"$T/setup2.log" 2>&1
check '[[ $? -eq 0 ]]' "apply exits 0 for a user that already exists"
check_eq "$(minted)" 1 "  ...and mints the key the config lacks"
check 'grep -q "^AWS_ACCESS_KEY_ID=\"$(cat "$FAKE_DOCKER_STATE/keys-$S3USER")\"" "$CFG"' "  ...and writes it to the config"
cp "$CFG" "$T/setup.env.file"
admin --config "$CFG" --apply >"$T/setup2.log" 2>&1
HOME=/root SUDO_USER=testadmin "$SETUP" --config "$CFG" --apply >>"$T/setup2.log" 2>&1
check_eq "$(minted)" 1 "re-running with either kind of admin credentials mints nothing"
check 'diff -q "$CFG" "$T/setup.env.file" >/dev/null' "  ...and leaves the config as it was"

echo
echo "== EXTRA_BACKUP_PATHS =="
XA="$T/extra/net-history"; XB="$T/extra/other"
mkdir -p "$XA" "$XB"; echo dump > "$XA/net_history-20260101T000000Z.dump"
XENV="$T/extra.env"
{ cat "$T/backup.env"; echo "EXTRA_BACKUP_PATHS=\"$XA:$T/extra/missing relative/path $XB/ / //\""; } > "$XENV"
chmod 600 "$XENV"
printf 'fakepassword\n' > "$T/restic-password"; chmod 600 "$T/restic-password"   # earlier suites remove it
rm -rf "$FAKE_DOCKER_STATE"; mkdir -p "$FAKE_DOCKER_STATE"; : > "$FAKE_DOCKER_LOG"
"$BK" --config "$XENV" run >"$T/extra.log" 2>&1
RC=$?
check '[[ $RC -eq 0 ]]' "a run with a missing and a relative extra path still succeeds"
[[ $RC -ne 0 ]] && { echo "--- output ---"; cat "$T/extra.log"; }
check 'grep -E "restic .*backup " "$FAKE_DOCKER_LOG" | grep -qF -- " $XA"' \
      "an existing extra path is passed to restic backup"
check 'grep -E "restic .*backup " "$FAKE_DOCKER_LOG" | grep -qF -- " $XB"' \
      "  ...a trailing slash is normalised, and a second path works"
check 'grep -qF -- "-v $XA:$XA:ro" "$FAKE_DOCKER_LOG"' \
      "  ...and is bind-mounted read-only at the same path"
check 'grep -E "restic .*backup " "$FAKE_DOCKER_LOG" | grep -qE -- "--group-by host( |$)"' \
      "restic backup finds its parent by host alone, so a changed path set does not re-read everything"
check '! grep -E "restic .*backup " "$FAKE_DOCKER_LOG" | grep -qE -- "extra/missing|relative/path"' \
      "a missing or relative path is not passed to restic"
check 'grep -q "extra/missing does not exist, skipping" "$T/extra.log"' "  ...the missing one is warned about"
check 'grep -q "relative/path. is not an absolute path" "$T/extra.log"' "  ...and so is the relative one"
check 'grep -qF "EXTRA_BACKUP_PATHS: '"'"'/'"'"' is the filesystem root" "$T/extra.log" && grep -qF "EXTRA_BACKUP_PATHS: '"'"'//'"'"' is the filesystem root" "$T/extra.log"' "  ...and an entry of / or // is skipped with a warning"
check '! grep -qE -- "-v :|-v ::| :ro" "$FAKE_DOCKER_LOG"' "  ...and never becomes an empty mount"
check '[[ -f "$FAKE_DOCKER_STATE/backup-ran" ]]' "  ...and the backup itself ran"

: > "$FAKE_DOCKER_LOG"
run_backup run
check '! grep -E "restic .*backup " "$FAKE_DOCKER_LOG" | grep -qF -- "/extra/"' \
      "with EXTRA_BACKUP_PATHS unset nothing extra is backed up"
"$BK" --config "$XENV" preflight >"$T/extra.log" 2>&1
check 'grep -q "extra backup paths: $XA" "$T/extra.log"' "preflight lists the extra paths it will back up"

echo
echo "== scratch containers are removed with their volumes =="
# A database image declares a VOLUME, so `docker rm -f` without -v leaks one
# anonymous volume per scratch container. Every removal under bin/ must use -v.
check '! grep -rnE "docker rm( -[a-z]*)? " "$REPO/bin" | grep -vE "docker rm -[a-z]*v[a-z]* "' \
      "every docker rm under bin/ also removes anonymous volumes (-v)"

rm -rf "$T" "$RTDIR"
echo
printf '%d passed, %d failed\n' "$PASS" "$FAIL"
(( FAIL == 0 ))
