#!/usr/bin/env bash
# shellcheck shell=bash
# restic side: DB dumps + Nextcloud data/config -> encrypted, deduplicated,
# snapshotted repository in S3.

restic_run() {
  # NOT `RUNNER_MOUNTS=(...) run_in_runner ...` on one line: bash only parses
  # `name=(...)` as a compound array assignment in a plain, command-free
  # statement. As a prefix to a command it is taken as a literal scalar
  # string, parens included, which `docker run` then rejects as a malformed
  # argument ("invalid reference format"). Verified against real docker.
  RUNNER_MOUNTS=("${RESTIC_MOUNTS[@]:-}")
  run_in_runner restic "$@"
}

# Set by restic_ensure_repo when a dry run finds no repository. restic cannot dry-run
# against one that does not exist, so the restic steps are then only described.
RESTIC_REPO_MISSING=""

restic_ensure_repo() {
  local out rc=0
  out="$(restic_run cat config 2>&1)" || rc=$?
  if (( rc == 0 )); then
    info "restic: repository present at ${RESTIC_REPOSITORY}"
    return 0
  fi
  if [[ -n "${DRY_RUN:-}" ]]; then
    # 10 is restic's code for "repository does not exist" (since 0.17.0). A wrong
    # password or an unreachable bucket would fail the real run, so it fails here.
    if (( rc != 10 )); then
      printf '%s\n' "$out" | redact | tail -10 | sed 's/^/  /' >&2
      die "restic: cannot open the repository at ${RESTIC_REPOSITORY} (restic exit $rc)"
    fi
    RESTIC_REPO_MISSING=1
    info "restic: no repository at ${RESTIC_REPOSITORY}; a real run would create it"
    return 0
  fi
  info "restic: initialising new repository at ${RESTIC_REPOSITORY}"
  restic_run init || die "restic init failed"
  warn "A NEW restic repository was created. Back up ${RESTIC_PASSWORD_FILE} somewhere"
  warn "off this machine NOW - without it these backups are unrecoverable."
}

EXTRA_PATHS_OK=()

# EXTRA_BACKUP_PATHS: absolute paths (space or colon separated) that other
# tooling drops on this host for the nightly restic run to pick up, for example
# a database dump copied in from another machine. Optional and never fatal: a
# path that is relative or missing is warned about and skipped, so a stale entry
# can never stop the main backup. Sets EXTRA_PATHS_OK; called from preflight.
resolve_extra_paths() {
  local entry trimmed
  EXTRA_PATHS_OK=()
  for entry in ${EXTRA_BACKUP_PATHS//:/ }; do
    # Every trailing slash off, not just one: "//" must end up empty like "/".
    trimmed="${entry%"${entry##*[!/]}"}"
    if [[ "$entry" != /* ]]; then
      warn "EXTRA_BACKUP_PATHS: '$entry' is not an absolute path, skipping"
    elif [[ -z "$trimmed" ]]; then
      # "/" (or "//") is empty once the trailing slash is gone, and the whole root
      # filesystem is never what an extra path means.
      warn "EXTRA_BACKUP_PATHS: '$entry' is the filesystem root, skipping"
    elif [[ ! -e "$entry" ]]; then
      warn "EXTRA_BACKUP_PATHS: $entry does not exist, skipping"
    else
      EXTRA_PATHS_OK+=("$trimmed")
    fi
  done
}

restic_backup() {
  local paths=() excludes=()

  [[ -d "$STAGING_DIR" ]] && paths+=("$STAGING_DIR")
  (( ${#EXTRA_PATHS_OK[@]} )) && paths+=("${EXTRA_PATHS_OK[@]}")

  if [[ "$NEXTCLOUD_ENABLED" == "1" ]]; then
    [[ -d "$NEXTCLOUD_DATA_DIR" ]] || die "NEXTCLOUD_DATA_DIR not found: $NEXTCLOUD_DATA_DIR"
    paths+=("$NEXTCLOUD_DATA_DIR")
    [[ -d "${NEXTCLOUD_CONFIG_DIR:-}" ]] && paths+=("$NEXTCLOUD_CONFIG_DIR")

    # Regenerable or transient Nextcloud state.
    [[ "$NEXTCLOUD_EXCLUDE_PREVIEWS" == "1" ]] && excludes+=(--exclude 'appdata_*/preview')
    excludes+=(
      --exclude '*/cache'
      --exclude '*/uploads'
      --exclude 'updater-*/backups'
      --exclude 'nextcloud.log*'
    )
  fi

  (( ${#paths[@]} )) || { warn "restic: nothing to back up"; return 0; }

  # --host is mandatory here: inside the runner container the hostname is a
  # random container ID, so without this every night would create a snapshot
  # under a new host and `forget` retention would never match anything.
  #
  # --group-by host: restic picks the parent snapshot (the one it diffs against)
  # from the latest snapshot in the group. The default, host,paths, would find no
  # parent as soon as the set of paths changes (an extra path added, Nextcloud
  # enabled) and re-read every file once. Grouping by host matches `forget`.
  if [[ -n "$RESTIC_REPO_MISSING" ]]; then
    info "restic: would back up ${paths[*]}"; return 0
  fi
  info "restic: backing up ${#paths[@]} path(s)"
  restic_run backup \
    --host "$RESTIC_HOST" \
    --group-by host \
    --tag s3-backup-automation \
    --tag "$RUN_DATE" \
    --exclude-caches \
    "${excludes[@]}" \
    ${DRY_RUN:+--dry-run} \
    "${paths[@]}" || die "restic backup failed"
}

restic_retention() {
  [[ -n "$RESTIC_REPO_MISSING" ]] && { info "restic: no snapshots to forget yet"; return 0; }
  local prune=0 today
  today="$(date +%u)"
  [[ -n "$RESTIC_PRUNE_DAY" && "$today" == "$RESTIC_PRUNE_DAY" ]] && prune=1

  local prune_flag=(); (( prune )) && prune_flag=(--prune)
  info "restic: forget (keep ${RESTIC_KEEP_DAILY}d/${RESTIC_KEEP_WEEKLY}w/${RESTIC_KEEP_MONTHLY}m/${RESTIC_KEEP_YEARLY}y)$([[ $prune == 1 ]] && echo ' + prune')"
  # --group-by host: every snapshot carries a unique per-run date tag, so
  # grouping by tags would make each snapshot a group of one and the keep
  # policy would never remove anything. host, not host,paths: the path set changes
  # when a service is enabled, and the old group would then be pinned forever.
  # The --host and --tag filters already scope this to our own snapshots.
  restic_run forget \
    --host "$RESTIC_HOST" \
    --group-by host \
    --tag s3-backup-automation \
    --keep-daily "$RESTIC_KEEP_DAILY" \
    --keep-weekly "$RESTIC_KEEP_WEEKLY" \
    --keep-monthly "$RESTIC_KEEP_MONTHLY" \
    --keep-yearly "$RESTIC_KEEP_YEARLY" \
    "${prune_flag[@]}" \
    ${DRY_RUN:+--dry-run} || die "restic forget failed"

  if (( prune )) && [[ -z "${DRY_RUN:-}" ]]; then
    # Reads ~1/52 of the pack files, so the whole repo is verified over a year
    # without a full download every week.
    info "restic: integrity check (1/52 of data)"
    restic_run check --read-data-subset=1/52 || warn "restic check reported problems - INVESTIGATE"
  fi
}

restic_stats() {
  restic_run snapshots --host "$RESTIC_HOST" --latest 1 --json 2>/dev/null || echo '[]'
}
