#!/bin/sh
# Install (or remove) leaseflows, the per-destination traffic log of the leased VMs, on an
# OPNsense firewall.
#
# Run it ON THE FIREWALL, as root, from this directory. The login shell there is csh, so
# start it with sh and do not execute it directly:
#
#   sh install.sh                      dry run: prints what it would do, changes nothing
#   sh install.sh --apply              install
#   sh install.sh --uninstall          dry run of the removal
#   sh install.sh --uninstall --apply  remove it and put both settings back
#
# In order, with --apply:
#   1. copies leaseflows.py, actions_leaseflows.conf and leaseflows.inc into place
#   2. restarts configd, so it reads the new action and offers the program "leaseflow"
#   3. prints a preview of the lines (LEASEFLOWS_STDOUT=1) and checks the last is the run line
#   4. runs log-settings.php: forwards "leaseflow" in the remote syslog destination and makes
#      Suricata write server names to eve.json (its header says what restarts)
#   5. adds the every-minute cron job and reloads cron
#
# Safe to run again. --uninstall also deletes the state in /var/db/leaseflows, which holds only
# the position in the two logs and the names of recent connections.
#
# LEASEFLOWS_ROOT prefixes every absolute path below, so the offline test can run this against
# a scratch tree. Leave it unset on the firewall.
set -eu

usage() {
    echo "usage: sh install.sh [--uninstall] [--apply]" >&2
    echo "  no argument  dry run: print what would be done, change nothing" >&2
    echo "  --apply      install, check the lines, change the two log settings, add the cron job" >&2
    echo "  --uninstall  with --apply: remove the files, the state and the cron job, revert the settings" >&2
}

die() {
    echo "install.sh: $*" >&2
    exit 1
}

APPLY=0
UNINSTALL=0
for arg in "$@"; do
    case "$arg" in
        --apply) APPLY=1 ;;
        --uninstall) UNINSTALL=1 ;;
        -h | --help) usage; exit 0 ;;
        *) usage; exit 2 ;;
    esac
done

ROOT=${LEASEFLOWS_ROOT:-}
HERE=$(cd "$(dirname "$0")" && pwd)
SBIN=$ROOT/usr/local/sbin
ACTIONS=$ROOT/usr/local/opnsense/service/conf/actions.d
PLUGINS=$ROOT/usr/local/etc/inc/plugins.inc.d
MVC=$ROOT/usr/local/opnsense/mvc

[ -d "$ROOT/usr/local/opnsense" ] ||
    die "$ROOT/usr/local/opnsense does not exist: this is not an OPNsense firewall"
for dir in "$SBIN" "$ACTIONS" "$PLUGINS" "$MVC"; do
    [ -d "$dir" ] || die "$dir does not exist"
done
for f in leaseflows.py actions_leaseflows.conf leaseflows.inc add-leaseflows-cron.php log-settings.php; do
    [ -f "$HERE/$f" ] || die "$HERE/$f is missing"
done
if [ "$APPLY" -eq 1 ] && [ -z "$ROOT" ] && [ "$(id -u)" -ne 0 ]; then
    die "run as root"
fi

# Print the command; with --apply, run it too.
run() {
    if [ "$APPLY" -eq 1 ]; then
        echo "+ $*"
        "$@"
    else
        echo "would run: $*"
    fi
}

# The PHP helpers must start in the MVC directory, which their require_once needs.
run_php() {
    script=$1
    shift
    if [ "$APPLY" -eq 1 ]; then
        echo "+ cd $MVC && php $HERE/$script $*"
        (cd "$MVC" && php "$HERE/$script" "$@") || die "$script failed"
    else
        echo "would run: cd $MVC && php $HERE/$script $*"
    fi
}

if [ "$UNINSTALL" -eq 1 ]; then
    run_php add-leaseflows-cron.php remove
    run configctl template reload OPNsense/Cron
    run configctl cron restart
    run_php log-settings.php --revert --apply
    run rm -f "$SBIN/leaseflows.py" "$ACTIONS/actions_leaseflows.conf" "$PLUGINS/leaseflows.inc"
    run rm -rf "$ROOT/var/db/leaseflows"
    run service configd restart
    [ "$APPLY" -eq 1 ] || echo "dry run: nothing was changed. Run again with --uninstall --apply."
    exit 0
fi

run install -m 0755 "$HERE/leaseflows.py" "$SBIN/leaseflows.py"
run install -m 0644 "$HERE/actions_leaseflows.conf" "$ACTIONS/actions_leaseflows.conf"
run install -m 0644 "$HERE/leaseflows.inc" "$PLUGINS/leaseflows.inc"
run service configd restart

if [ "$APPLY" -eq 1 ]; then
    echo "+ LEASEFLOWS_STDOUT=1 $SBIN/leaseflows.py"
    lines=$(LEASEFLOWS_STDOUT=1 "$SBIN/leaseflows.py") || die "leaseflows.py failed"
    last=$(echo "$lines" | tail -n 1)
    echo "$last"
    case "$last" in
        '{"t":"run",'*) echo "ok: the last line is the run line the alert rule reads" ;;
        '{"t":"stale",'*) die "flowd.log or eve.json has not grown for 30 minutes: fix NetFlow or Suricata first" ;;
        *) die "the last line is not the run line, so the alert rule could not read it" ;;
    esac
else
    echo "would run: LEASEFLOWS_STDOUT=1 $SBIN/leaseflows.py, and check the last line is the run line"
fi
run_php log-settings.php --apply
run_php add-leaseflows-cron.php apply
run configctl template reload OPNsense/Cron
run configctl cron restart
[ "$APPLY" -eq 1 ] || echo "dry run: nothing was changed. Run again with --apply."
