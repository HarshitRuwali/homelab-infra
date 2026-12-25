#!/usr/bin/env bash
#
# lease-netlog-setup-test.sh - run lease-netlog-setup.sh in a scratch tree with stand-ins
# for systemctl and apt-get. Checks that the dry run changes nothing, what --apply writes
# and in which order, that --remove takes it all out, that the recorder keeps real
# connections and drops loopback, and that nothing records commands or logins.
#
#   ./tests/lease-netlog-setup-test.sh
set -uo pipefail
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." || exit 1

PASS=0; FAIL=0
check() { # check DESCRIPTION COMMAND...
  local what=$1; shift
  if "$@"; then PASS=$((PASS+1)); else FAIL=$((FAIL+1)); echo "FAIL $what"; fi
}
TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT
mkdir -p "$TMP/bin" "$TMP/root"
for name in systemctl apt-get modprobe sysctl nft; do
  printf '#!/bin/bash\necho "%s $*" >> "%s/calls"\n[ "%s" != nft ] || cat > "%s/nft"\n' "$name" "$TMP" "$name" "$TMP" > "$TMP/bin/$name"
done
cat > "$TMP/bin/conntrack" <<'FAKE'
#!/bin/bash
echo "[NEW] tcp 6 120 SYN_SENT src=127.0.0.1 dst=127.0.0.53 sport=1 dport=53"
echo "[NEW] udp 17 30 src=::1 dst=::1 sport=1 dport=53"
echo "[NEW] tcp 6 120 SYN_SENT src=100.64.0.1 dst=100.64.0.2 sport=1 dport=22"
FAKE
chmod +x "$TMP"/bin/*
setup() { : > "$TMP/calls"; PATH="$TMP/bin:$PATH" LEASE_NETLOG_ROOT="$TMP/root" LEASE_NETLOG_SETTLE=0 bash lease-netlog-setup.sh "$@" > "$TMP/out" 2>&1; }
files() { (cd "$TMP/root" && find . -type f | sort | tr '\n' ' '); }

setup; check "the dry run succeeds" test $? = 0
check "the dry run writes nothing" test -z "$(files)"
check "the dry run runs nothing" test ! -s "$TMP/calls"
setup --bogus; check "an unknown flag is refused" test $? = 2

setup --apply; check "--apply succeeds" test $? = 0
check "--apply writes three files" test "$(files)" = "./etc/systemd/system/lease-netlog.service ./etc/update-motd.d/01-network-recording ./usr/local/sbin/lease-netlog "
check "the service is enabled and restarted after the reload" test "$(grep -o 'daemon-reload\|enable\|restart' "$TMP/calls" | tr '\n' ' ')" = "daemon-reload enable restart "
check "the notice runs" sh "$TMP/root/etc/update-motd.d/01-network-recording" > "$TMP/notice"
check "the notice says it is recorded" grep -q "is recorded" "$TMP/notice"
check "the notice says commands are not" grep -q "commands you run are not recorded" "$TMP/notice"

PATH="$TMP/bin:$PATH" bash "$TMP/root/usr/local/sbin/lease-netlog" > "$TMP/lines"
check "loopback is left out, the rest kept" test "$(cat "$TMP/lines")" = "[NEW] tcp 6 120 SYN_SENT src=100.64.0.1 dst=100.64.0.2 sport=1 dport=22"
check "byte counting is switched on" grep -q "nf_conntrack_acct=1" "$TMP/calls"
check "its nftables rules block nothing" bash -c '! grep -Eq "drop|reject" "$1"' _ "$TMP/nft"
# The real parser, where a private network namespace is allowed (nft needs one even to check).
if command -v nft >/dev/null && unshare -rn true 2>/dev/null; then
  check "nft accepts its rules" unshare -rn "$(command -v nft)" -c -f "$TMP/nft"
else
  echo "skip: nft cannot be run here, its rules are not parsed"
fi
check "nothing records commands or logins" bash -c '! grep -Eiq "auditd|execve|snoopy|bash_history|pam_|PROMPT_COMMAND" lease-netlog-setup.sh'

setup --remove; check "the dry run of --remove keeps the files" test -n "$(files)"
setup --remove --apply; check "--remove --apply takes everything out" test -z "$(files)"
check "--remove stops the service" grep -q "disable --now lease-netlog.service" "$TMP/calls"

echo "$PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
