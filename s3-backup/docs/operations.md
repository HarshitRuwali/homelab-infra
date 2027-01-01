# Operations

## Commands

| Command | Purpose |
|---|---|
| `s3-backup run` | Full backup. What the timer runs. |
| `s3-backup --dry-run run` | The full run without changing anything: no maintenance mode, no dumps, no metrics. restic and rclone report what they would transfer, using the dumps already in staging. |
| `s3-backup preflight` | Safety and credential checks only. |
| `s3-backup snapshots` | List restic snapshots. |
| `s3-backup verify` | Full restic integrity check, downloads all data, costs egress. |
| `s3-backup install-canaries` | (Re)write the mount-detection markers. |
| `s3-backup-status` | Timer state, last run, snapshot list, mirror size, recent log. |
| `s3-backup --version` | Which build is deployed, and whether `/opt/s3-backup` was edited since. |
| `s3-backup-discover` | Print a config draft from the running containers. |
| `s3-backup-setup-aws` | Create/repair the bucket, IAM users, secret and keys, and write them into `backup.env`. Dry run unless `--apply`. |
| `s3-backup-restore list` | What snapshots and mirror contents exist. |
| `s3-backup-restore files --include P` | Selective file recovery into a staging directory. |
| `s3-backup-restore immich\|nextcloud` | Restore that service's files. `--in-place` to overwrite live paths. |
| `s3-backup-restore db immich\|nextcloud` | Restore and verify a database dump, then print the load commands. |
| `s3-backup-restore-drill [--deep]` | Prove the backups restore. |

## Monitoring

Each run writes Prometheus metrics to `$METRICS_DIR/s3_backup.prom` (atomically,
so the collector never reads a half-written file). Point it at whatever
directory your Alloy `unix` exporter uses for the textfile collector.

| Metric | Meaning |
|---|---|
| `s3_backup_success` | 1 if the last run completed, 0 if it failed. |
| `s3_backup_last_success_timestamp_seconds` | Only updated on success; a failed run keeps the old value. |
| `s3_backup_duration_seconds` | Wall clock of the last run. |
| `s3_backup_phase_success{phase=…}` | Per-phase: `dumps`, `restic`, `immich`, `retention`. |
| `s3_backup_immich_remote_bytes` / `_files` | Size and object count of the S3 mirror. Absent when the run did not get to read it. |

The alert that matters is **staleness**, not failure, a backup that stops
running produces no failures at all:

```yaml
- alert: S3BackupStale
  expr: time() - s3_backup_last_success_timestamp_seconds > 172800
  for: 1h
  annotations:
    summary: "No successful Immich/Nextcloud backup in over 48h"

- alert: S3BackupFailing
  expr: s3_backup_success == 0
  for: 5m
```

Also alert on the metric being **absent** (`absent(s3_backup_success)`),
which catches the host going away entirely.

Set `HEALTHCHECK_URL` for an independent dead-man's switch (healthchecks.io or
similar). It pings `<url>` on success and `<url>/fail` on failure, so you get
told even when the whole monitoring stack is down.

## Retention

restic keeps 7 daily, 4 weekly, 6 monthly and 1 yearly snapshot by default.
`forget` runs nightly and is cheap; `prune` - which actually rewrites pack
files and reclaims space, runs only on `RESTIC_PRUNE_DAY` (Sunday), together
with a `--read-data-subset=1/52` check. Over a year that verifies the whole
repository without ever paying for a full download.

The keep policy applies across nights because `forget` groups snapshots by
host only (`--group-by host`). Each run is tagged with its date, so grouping by
tags would make every snapshot a group of one, and nothing would ever expire.
Grouping by `host,paths` is avoided too: enabling Nextcloud changes the path
set, and the old group would then be kept forever.

The Immich mirror has no snapshot history by design. Its protections are
`--backup-dir` (removed objects move to `_deleted/<date>/` for 90 days) and
bucket versioning.

## Tuning

| Setting | When to change it |
|---|---|
| `RCLONE_BWLIMIT` | The backup saturates your uplink. `"20M"` = 20 MiB/s. Supports a schedule: `"08:00,5M 23:00,off"`. |
| `RCLONE_TRANSFERS` | Raise for many small files, lower for a weak CPU or router. |
| `RCLONE_COMPARE` | How the Immich sync decides a file is unchanged: `size-only` (default), `modtime` or `checksum`. See [Immich comparison](#immich-comparison). |
| `NEXTCLOUD_EXCLUDE_PREVIEWS` | Set to 0 only if regenerating previews after a restore is unacceptable. They are large and Nextcloud rebuilds them. |
| `IMMICH_SYNC_DIRS` | `thumbs` and `encoded-video` are excluded because Immich regenerates them. Add them only if you want a restore to be instantly fast rather than instantly complete. `backups` is excluded too: it holds Immich's own nightly database dump, which duplicates this module's `pg_dumpall` (the restore path documented here) and, being a fresh file every night, was re-uploaded in full and then moved into `_deleted/`. Add it back only if you want Immich's native dump as a second copy. |
| `RESTIC_PRUNE_DAY` | Empty disables prune entirely (repo grows). |
| `EXTRA_BACKUP_PATHS` | Empty by default. Absolute paths, space or colon separated, that other tooling fills on this host; see [Extra paths](#extra-paths). |

## Extra paths

`EXTRA_BACKUP_PATHS` adds paths to the nightly restic backup, for files that
something else puts on this host. Each path that exists is bind-mounted
read-only at the same path in the runner and backed up in the same snapshot as
the staging dumps and Nextcloud, under the same retention. A path that is
relative or missing is warned about (`sudo s3-backup preflight` shows it) and
skipped: an extra path can never stop the main backup (`/` is refused). Paths
cannot contain spaces. The restic excludes for Nextcloud (`*/cache`, `*/uploads`,
`nextcloud.log*`, `updater-*/backups`) apply to the whole run, so they also drop
a directory of those names inside an extra path. `install.sh` creates `/var/lib/s3-backup/extra` as the conventional
parent; every subdirectory keeps its own owner and mode.

`restic backup` finds its parent snapshot by host alone (`--group-by host`), so adding
or removing a path does not make the next run re-read everything.

Today's user is the permanent network history: the `network_history` Ansible
role dumps that database on a workstation and copies it into
`/var/lib/s3-backup/extra/net-history` on this host over SSH. To turn it on
here, after `sudo ./install.sh` (re-run it with the flags you installed with,
for example `--secrets aws`), add one line to `/etc/s3-backup/backup.env`:

```bash
EXTRA_BACKUP_PATHS="/var/lib/s3-backup/extra/net-history"
```

Then `sudo s3-backup preflight` lists it under "extra backup paths". The
restore is in [Restore](restore.md#e-a-file-from-an-extra-path).

## Immich comparison

Each night `rclone sync` has to decide, for every object already in S3, whether
it is unchanged. `RCLONE_COMPARE` picks how:

| Value | Flag | Cost per night over N objects |
|---|---|---|
| `size-only` (default) | `--size-only` | Listings only (`--fast-list` batches them). No per-object request. |
| `modtime` | none (rclone default) | Size plus modification time. S3 listings do not carry the mtime rclone wrote, so this is **one HEAD request per object**. |
| `checksum` | `--checksum` | MD5. An S3 ETag is an MD5 only for single-part uploads; for multipart uploads rclone reads the MD5 it stored as object metadata, again **one HEAD per object**. |

Immich originals are written once and never edited in place, so a changed file
has a new path, and a size comparison catches every real change. The blind spot
of `size-only` is a file rewritten with identical length and different content
(bit rot is the realistic case; Immich does not do this). Run a one-off
`checksum` pass occasionally if you want to cover it: set
`RCLONE_COMPARE="checksum"`, run `sudo s3-backup run`, then set it back.
`s3-backup-restore-drill` independently checks that every local original in
`IMMICH_SYNC_DIRS` exists in S3 at the right size. Files uploaded after the last
backup are counted separately, and finding no original at all is a failure.

## Updating

`git pull` updates your checkout, not the deployment. The commands in
`/usr/local/bin` are symlinks into `/opt/s3-backup`, and only `install.sh`
writes there.

**Every command checks this automatically and warns**, so forgetting to
redeploy is now visible rather than silent:

```
[WARN ] the deployed copy in /opt/s3-backup is out of date with
        /home/you/homelab-infra/s3-backup - you likely ran 'git pull' without
        redeploying. Re-run: sudo /home/you/homelab-infra/s3-backup/install.sh --secrets aws
```

It compares a content fingerprint of `bin/ docker/ aws/ systemd/` between the
checkout and the deployment, so a docs-only pull does not nag. It fires before
any other check, on every command, including `install-canaries`, `preflight`,
`run`, `s3-backup-status`, `s3-backup-setup-aws` and `s3-backup-discover` - it
still warns even when the command goes on to fail for an unrelated reason.

Fix it the same way either way:

```bash
cd ~/homelab-infra/s3-backup
git pull
sudo ./install.sh --check          # reports stale vs up to date, changes nothing
sudo ./install.sh --secrets aws    # deploy
```

The image is rebuilt only when `docker/Dockerfile` or `docker/build.sh`
changed, so a routine update takes seconds. `s3-backup --version` prints the
deployed fingerprint and warns if files under `/opt/s3-backup` were edited by
hand since the last install.

## Routine tasks

**Rotate credentials.** All of it, S3 key, bootstrap key, restic password,
is in [Secrets](secrets.md#rotation). The one rule worth repeating here:
changing the stored restic password does not change the repository's password,
it just makes the repository unopenable. Use `restic key add` / `restic key
remove`.

**Upgrade restic or rclone.** Edit the defaults in `docker/build.sh`, rebuild,
bump `RUNNER_IMAGE` in `backup.env`. The image is pinned on purpose: an
unpinned backup tool is an unreviewed change to your recovery path.

**`preflight` fails right after `s3-backup-setup-aws`.** A freshly created IAM
access key is eventually consistent; using it seconds after creation can
briefly fail with `InvalidAccessKeyId`. `preflight` already retries that
specific case up to five times with backoff before giving up. If it still
fails, it prints the actual error from `rclone` (not a generic message) and a
diagnosis: `AccessDenied` means the policy was not attached, `NoSuchBucket`
means the bucket name or region is wrong, `SignatureDoesNotMatch` means the
secret key in the secret does not match its access key ID. The last two are
not retried, because retrying cannot fix them.

**A run failed.** `journalctl -u s3-backup.service -e`. If it died mid-run,
confirm Nextcloud is not stuck in maintenance mode, the trap should have
cleared it, but verify with
`docker exec -u www-data nextcloud php occ maintenance:mode`.

**A stale restic lock** after a hard kill: `s3-backup snapshots` will complain;
clear it with `restic unlock` via the runner image.
