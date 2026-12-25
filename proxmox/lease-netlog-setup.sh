#!/usr/bin/env bash
# Record the network connections of a leased VM, inside the VM.
#
# The home firewall sees everything a lease exchanges with the internet, but the traffic in
# its Tailscale tunnel is one encrypted flow there. This records connections in the VM itself,
# where the tunnel ends: addresses, ports, times and bytes, in and out. Nothing else: no
# content, no commands, no logins.
#
# Run it IN THE VM (Debian or Ubuntu), as root. From the machine that holds its key:
#
#   ssh <vm> sudo bash -s            < lease-netlog-setup.sh     dry run, changes nothing
#   ssh <vm> sudo bash -s -- --apply < lease-netlog-setup.sh     install
#   ssh <vm> sudo bash -s -- --remove --apply < lease-netlog-setup.sh
#
# It installs the packages conntrack and nftables if they are missing, the service
# lease-netlog (one journal line per connection opened and closed) and a login notice that
# says the recording is there. The journal line has the kernel's conntrack format;
# ansible/roles/lease_netlog reads it from the admin host.
#
# A leaseholder with sudo can stop it. The monitoring raises an alert when it goes quiet
# while the VM runs, and the firewall's own records do not depend on it.
#
# LEASE_NETLOG_ROOT prefixes every path, for the offline test.
set -euo pipefail

APPLY=0
REMOVE=0
for arg in "$@"; do
    case "$arg" in
        --apply) APPLY=1 ;;
        --remove) REMOVE=1 ;;
        *) echo "usage: lease-netlog-setup.sh [--remove] [--apply]" >&2; exit 2 ;;
    esac
done

ROOT=${LEASE_NETLOG_ROOT:-}
PROGRAM=$ROOT/usr/local/sbin/lease-netlog
UNIT=$ROOT/etc/systemd/system/lease-netlog.service
NOTICE=$ROOT/etc/update-motd.d/01-network-recording

if [ "$APPLY" -eq 1 ] && [ -z "$ROOT" ] && [ "$(id -u)" -ne 0 ]; then
    echo "lease-netlog-setup.sh: run as root" >&2
    exit 1
fi

run() {
    if [ "$APPLY" -eq 1 ]; then
        echo "+ $*"
        "$@"
    else
        echo "would run: $*"
    fi
}

# put MODE PATH, content on stdin
put() {
    if [ "$APPLY" -eq 1 ]; then
        echo "+ write $2"
        install -D -m "$1" /dev/stdin "$2"
    else
        echo "would write $2:"
        sed 's/^/    /'
    fi
}

if [ "$REMOVE" -eq 1 ]; then
    run systemctl disable --now lease-netlog.service
    run rm -f "$UNIT" "$PROGRAM" "$NOTICE"
    run systemctl daemon-reload
    [ "$APPLY" -eq 1 ] || echo "dry run: nothing was changed. Run again with --remove --apply."
    exit 0
fi

if ! command -v conntrack >/dev/null || ! command -v nft >/dev/null; then
    # This script may arrive on stdin, which a child must not read.
    run env DEBIAN_FRONTEND=noninteractive apt-get update -q </dev/null
    run env DEBIAN_FRONTEND=noninteractive apt-get install -y -q conntrack nftables </dev/null
fi

put 0755 "$PROGRAM" <<'PROGRAM'
#!/bin/bash
# Prints one line per network connection opened or closed. Installed by lease-netlog-setup.sh.
set -euo pipefail

# The kernel tracks connections only while some rule asks for it: these two rules do, and
# neither blocks anything. nf_conntrack_acct adds the byte counts to the closing line.
modprobe nf_conntrack
sysctl -q -w net.netfilter.nf_conntrack_acct=1
nft -f - <<'NFT'
table inet lease_netlog
delete table inet lease_netlog
table inet lease_netlog {
    chain input {
        type filter hook input priority 300; policy accept;
        ct state new counter
    }
    chain output {
        type filter hook output priority 300; policy accept;
        ct state new counter
    }
}
NFT

# Loopback connections stay in the VM and are left out.
conntrack -E -e NEW,DESTROY -b 8388608 | grep --line-buffered -Ev 'src=(127\.|::1 )'
PROGRAM

put 0644 "$UNIT" <<'UNIT'
[Unit]
Description=Record network connections (addresses, ports, times, bytes)
After=network-pre.target

[Service]
ExecStart=/usr/local/sbin/lease-netlog
ExecStopPost=-/usr/sbin/nft delete table inet lease_netlog
SyslogIdentifier=lease-netlog
Restart=always
RestartSec=5
# A scan or a flood must not fill the disk: past this rate journald drops lines and says so.
LogRateLimitIntervalSec=30s
LogRateLimitBurst=20000
NoNewPrivileges=yes
ProtectHome=yes
PrivateTmp=yes
MemoryMax=256M

[Install]
WantedBy=multi-user.target
UNIT

put 0755 "$NOTICE" <<'NOTICE'
#!/bin/sh
cat <<'TEXT'

  Network activity on this VM is recorded, in the VM and at the home firewall:
  addresses, ports, times, amounts of data and site names. The records are kept
  for 30 days, daily totals per destination for longer.
  The content of the traffic and the commands you run are not recorded.

TEXT
NOTICE

run systemctl daemon-reload
run systemctl enable lease-netlog.service
run systemctl restart lease-netlog.service
if [ "$APPLY" -eq 1 ]; then
    sleep "${LEASE_NETLOG_SETTLE:-3}"
    systemctl is-active --quiet lease-netlog.service || {
        echo "lease-netlog-setup.sh: the service did not stay up: journalctl -u lease-netlog" >&2
        exit 1
    }
    echo "ok: lease-netlog is running"
else
    echo "dry run: nothing was changed. Run again with --apply."
fi
