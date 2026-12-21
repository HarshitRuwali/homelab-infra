#!/usr/bin/env python3
"""Test the off-site backup of the network history database (roles/network_history,
tasks/backup.yml, templates/net-history-backup.*), the s3-backup timer ordering, the
Grafana alert rule and the docs that describe them.

    python3 -I ansible/tests/net-history-backup-test.py

Needs jinja2 and pyyaml (both come with ansible-core) and bash. The real-PostgreSQL
section needs Docker and the postgres:16-alpine image (a throwaway container on
127.0.0.1, set up with the role's own provisioning SQL so the reader role is the real
one: read-only sessions, 30 s statement_timeout); without them it is SKIPPED and the
output says so.

Checks:
  * defaults: the backup is off by default, every default has a row in variables.md
  * tasks/backup.yml: units, script and the pinned known_hosts are installed only inside
    the block guarded by network_history_backup_enabled; only a client host that has it off
    gets the removal block (units, script and metrics file), so other hosts never need sudo;
    the metrics are seeded with the deploy time once (never overwritten); the dedicated SSH key is
    generated only when missing (creates:), the receiver is installed on cloud-services and the
    key is authorised there (not exclusive) with restrict,from=...,command=<receiver>, the from list
    is validated; the incoming directory must be outside the destination; the playbook runs it; the host key is only written after an assert
    against the pinned fingerprint; the destination directory is created on the
    cloud-services host; the whole role stays fact-free
  * templates: the Managed header, bash -n, the unit hardening, the timer fires, with its
    jitter, at least 30 minutes before the earliest start of s3-backup.timer
  * script, with a fake docker and a fake ssh: the reader password is in no argument list
    and no environment, only in a 0400 pgpass file that is mounted read-only (and is
    escaped); pg_dump is -Fc --schema=net of the configured database only, sets
    statement_timeout; the dump is verified with pg_restore --list before it is moved into
    place, atomically; a failed dump or a failed verification leaves no file; local
    pruning keeps the newest N and nothing else; the off-site copy streams one file over
    ssh with BatchMode, IdentitiesOnly, strict host-key checking against the pinned file,
    checks the sha256 on the far side, keeps the newest M there; the metrics file for a
    good run, a failed dump and a failed copy (the last success timestamp survives)
  * receiver (templates/net-history-receive.sh.j2), run locally against temp directories: a good
    "<name> <sha256>" places the file and prunes to N; a wrong sha leaves nothing; malformed requests
    (extra or missing field, metacharacters, traversal, bad name, bad sha, empty) write nothing;
    old part files are cleaned; the client sends exactly "<name> <sha256>" and no shell script
  * real PostgreSQL: pg_dump -Fc --schema=net as the real reader role works under its
    30 s statement_timeout and read-only sessions, pg_restore --list verifies it, the
    dump contains no other database's data, and both documented restores work
  * monitoring: the alert rule parses, follows rules-backup.yaml's conventions and its
    query reads the metric the script writes; metrics.md and alerting.md document them
"""
import os
import pathlib
import re
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time

import jinja2
import yaml

sys.dont_write_bytecode = True
ANSIBLE = pathlib.Path(__file__).resolve().parent.parent
REPO = ANSIBLE.parent
ROLE = ANSIBLE / "roles" / "network_history"
errors = []
skipped = []
PASSWORD = "S3cr:et\\pw-UNIQUE-4711"


def check(cond, msg):
    if not cond:
        errors.append(msg)


# ---------------------------------------------------------------- templating ---
def jenv():
    e = jinja2.Environment(keep_trailing_newline=True, undefined=jinja2.StrictUndefined,
                           loader=jinja2.FileSystemLoader(str(ROLE / "templates")))
    e.filters["quote"] = lambda v: shlex.quote(str(v))
    e.filters["bool"] = lambda v: str(v).lower() in ("1", "true", "yes")
    e.filters["dirname"] = os.path.dirname
    import datetime
    e.globals["now"] = lambda utc=False: datetime.datetime.now(datetime.timezone.utc if utc else None)
    return e


DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())


def resolved(**extra):
    v = dict(DEFAULTS)
    v.update({"alloy_textfile_dir": "/var/lib/node_exporter/textfile_collector", "ansible_user": "agent",
              "network_history_backup_ssh_dest": "agent@203.0.113.7",
              "network_history_backup_ssh_host_fingerprint": "SHA256:abc",
              "hostvars": {"memory": {"ansible_host": "10.10.50.126"}}})
    v.update(extra)
    e = jenv()
    for _ in range(6):
        for k, val in list(v.items()):
            if isinstance(val, str) and "{{" in val:
                v[k] = e.from_string(val).render(**v)
    return v


def render(name, **extra):
    return jenv().get_template(name).render(**resolved(**extra))


V = resolved()
BK = {k: v for k, v in DEFAULTS.items() if k.startswith("network_history_backup_")}

# ------------------------------------------------------------- 1. the defaults ---
check(DEFAULTS.get("network_history_backup_enabled") is False, "the backup must be off by default")
check(DEFAULTS["network_history_backup_keep"] == 30, "30 dumps are kept locally")
check(DEFAULTS["network_history_backup_remote_keep"] == 14, "14 dumps are kept on cloud-services")
check(DEFAULTS["network_history_backup_dir"] == "/var/backups/net-history", "default local directory")
check(DEFAULTS["network_history_backup_remote_dir"] == "/var/lib/s3-backup/extra/net-history", "default remote directory")
check(DEFAULTS["network_history_backup_ssh_dest"] == "" and DEFAULTS["network_history_backup_ssh_host_fingerprint"] == "",
      "the destination and the pinned fingerprint have no default (they are required when enabled)")
check(DEFAULTS["network_history_backup_ssh_key"] == "/etc/net-history-backup/id_ed25519", "the dedicated key lives next to the pinned known_hosts")
check(DEFAULTS["network_history_backup_ssh_from"] == [], "the source list has no default (required when enabled)")
check(DEFAULTS["network_history_backup_receiver"] == "/usr/local/libexec/net-history-receive", "default receiver path")
check("infra-worker" not in (ROLE / "defaults" / "main.yml").read_text(), "the fleet key is not referenced by the role defaults")
variables_md = (ANSIBLE / "docs" / "reference" / "variables.md").read_text()
for name in BK:
    check("`" + name + "`" in variables_md, name + " has no row in docs/reference/variables.md")

# ------------------------------------------------------------ 2. tasks/backup.yml ---
tasks = yaml.safe_load((ROLE / "tasks" / "backup.yml").read_text())
check(len(tasks) == 2 and all("block" in t for t in tasks), "backup.yml is an install block and a removal block")
def walk(blocks):
    for t in blocks:
        if "block" in t:
            yield from walk(t["block"])
        else:
            yield t


def module(t):
    return next(k for k in t if k.startswith(("ansible.builtin.", "ansible.posix.")))


install, removal = tasks[0], tasks[1]
installed = [(module(t), t) for t in walk(install["block"])]
check("network_history_backup_enabled | bool" in str(install.get("when")) and "not" not in str(install.get("when")),
      "the install block is guarded by network_history_backup_enabled")
check("network_history_client_enabled | bool" in str(removal.get("when")) and "not (network_history_backup_enabled | bool)" in str(removal.get("when")),
      "the removal block runs only on a client host that has the backup off (no sudo anywhere else)")
check(any(m == "ansible.builtin.file" and "network_history_backup_textfile" in str(t[m].get("path")) and t[m].get("state") == "absent"
          for m, t in [(module(x), x) for x in walk(removal["block"])]), "the removal block deletes the metrics file")
seed = next((t for m, t in installed if m == "ansible.builtin.copy" and "network_history_backup_textfile" in str(t[m].get("dest"))), None)
check(seed is not None and seed["ansible.builtin.copy"].get("force") is False, "the install block seeds the metrics file and never overwrites it (force: false)")
if seed:
    body = jenv().from_string(seed["ansible.builtin.copy"]["content"]).render(**V)
    m_seed = re.search(r"^net_history_backup_last_success_timestamp_seconds (\d+)$", body, re.M)
    check(m_seed and abs(int(m_seed.group(1)) - time.time()) < 60, "the seed carries the deploy time as the last success: %r" % body)
    check("last_run_success" not in body, "the seed does not claim a run happened")
keygen = next((t for m, t in installed if m == "ansible.builtin.command" and "ssh-keygen" in str(t[m].get("argv")) and "-l" not in t[m]["argv"]), None)
check(keygen is not None and "network_history_backup_ssh_key" in str(keygen["ansible.builtin.command"].get("creates"))
      and "ed25519" in keygen["ansible.builtin.command"]["argv"] and "" in keygen["ansible.builtin.command"]["argv"],
      "the key is generated (ed25519, empty passphrase) only when missing (creates:), never regenerated")
check(not any(m == "ansible.builtin.stat" and "ssh_key" in str(t) for m, t in installed), "no stat/fail on a missing key any more: the role makes it")
perm = next((t for m, t in installed if m == "ansible.builtin.file" and "ssh_key" in str(t.get("loop"))), None)
check(perm is not None and "0600" in str(perm["loop"]) and "0644" in str(perm["loop"]) and perm["ansible.builtin.file"].get("owner") == "root",
      "the private key is root 0600 and the .pub 0644")
slurp = next((t for m, t in [(k, x) for x in walk(install["block"]) for k in x if k == "ansible.builtin.slurp"]), None)
check(slurp is not None and str(slurp["ansible.builtin.slurp"]["src"]).endswith(".pub"), "only the public key is read from the client")
auth = next((t for x in walk(install["block"]) for k, t in [(k, x) for k in x if k == "ansible.posix.authorized_key"]), None)
check(auth is not None, "the key is authorised with ansible.posix.authorized_key")
if auth:
    a_ = auth["ansible.posix.authorized_key"]
    check(a_.get("key_options") == 'restrict,from="{{ network_history_backup_ssh_from | join(",") }}",command="{{ network_history_backup_receiver }}"',
          "authorized_key options are exactly restrict,from=\"<addresses>\",command=\"<receiver>\": %r" % a_.get("key_options"))
    check(a_.get("exclusive") in (False, None) and a_.get("exclusive") is not True, "authorized_key is never exclusive")
    check(a_.get("comment") == "net-history-backup@{{ inventory_hostname }}", "the key comment names the client host")
    check("network_history_backup_remote_host" in str(auth.get("delegate_to")), "the key is authorised on the remote host")
    check("network_history_backup_ssh_dest.split('@')[0]" in str(a_.get("user")), "authorised for the user of ssh_dest")
    opts = jenv().from_string(a_["key_options"]).render(**resolved(network_history_backup_ssh_from=["198.51.100.4", "10.0.0.0/24"]))
    check(opts == 'restrict,from="198.51.100.4,10.0.0.0/24",command="/usr/local/libexec/net-history-receive"', "rendered options: " + opts)
recv_task = next((t for m, t in installed if m == "ansible.builtin.template" and t[m].get("src") == "net-history-receive.sh.j2"), None)
check(recv_task is not None and "network_history_backup_remote_host" in str(recv_task.get("delegate_to"))
      and recv_task["ansible.builtin.template"].get("mode") == "0755" and recv_task["ansible.builtin.template"].get("owner") == "root",
      "the receiver is installed on cloud-services, root 0755")
# the from list is validated: every entry IPv4 or IPv4 CIDR, never /0
from_assert = next((t for m, t in installed if m == "ansible.builtin.assert" and "ssh_from" in str(t) and "loop" in t), None)
check(from_assert is not None, "every entry of network_history_backup_ssh_from is validated")
check("ssh_from | length > 0" in str(install["block"][0]), "the main assert requires a non-empty from list")
if from_assert:
    rx = re.compile(from_assert["vars"]["nh_backup_ipv4_regex"])
    for good in ("100.100.10.20", "192.168.1.0/24", "10.0.0.1/32"):
        check(rx.match(good) and not good.endswith("/0"), "from entry accepted: " + good)
    for bad in ("0.0.0.0/0", "10.0.0.0/0", "300.1.1.1", "10.0.0.1/33", "host.example", "10.0.0.1,10.0.0.2", '10.0.0.1"', "::1", "10.0.0", ""):
        ok = rx.match(bad) and not bad.endswith("/0")
        check(not ok, "from entry refused: %r" % bad)
    check("/0" in str(from_assert["ansible.builtin.assert"]["that"]) and "0.0.0.0" in str(from_assert["ansible.builtin.assert"]["that"]), "the assert names the /0 and 0.0.0.0 refusals")
check("network_history_backup_remote_incoming_dir" in str(install["block"][0]), "the assert covers the incoming directory")
inc = DEFAULTS["network_history_backup_remote_incoming_dir"]
check(not (inc + "/").startswith(DEFAULTS["network_history_backup_remote_dir"] + "/") and inc != DEFAULTS["network_history_backup_remote_dir"],
      "the default incoming directory is outside the destination directory (and so outside EXTRA_BACKUP_PATHS)")
check(any("loop" in t and "network_history_backup_remote_incoming_dir" in str(t["loop"]) and "delegate_to" in t for _, t in installed),
      "the incoming directory is created on cloud-services next to the destination")
check("--secrets aws" not in (ROLE / "tasks" / "backup.yml").read_text(), "backup.yml does not tell the operator to re-run install.sh with fixed flags")


inst_text = str([t for _, t in installed])
for needle in ("net-history-backup.sh.j2", "network_history_backup_script", "known_hosts", "net-history-backup.service", "net-history-backup.timer"):
    check(needle in inst_text, "the install block installs " + needle)
check(not any("net-history-backup" in str(t[1]) and t[0] in ("ansible.builtin.template", "ansible.builtin.copy") for t in [(module(x), x) for x in walk(removal["block"])]),
      "the removal block installs nothing")
check(any(m == "ansible.builtin.systemd" and t[m].get("name") == "net-history-backup.timer" and t[m].get("enabled") is True for m, t in installed),
      "the install block enables the timer")
check(any(m == "ansible.builtin.systemd" and t[m].get("enabled") is False for m, t in [(module(x), x) for x in walk(removal["block"])]),
      "the removal block disables the timer")
# fingerprint pinning
names = [t.get("name", "") for _, t in installed]
i_assert = next((i for i, n in enumerate(names) if "not the pinned one" in n), -1)
i_pin = next((i for i, n in enumerate(names) if n == "Pin the host key"), -1)
check(0 <= i_assert < i_pin, "the host key is written only after the fingerprint assert")
check("network_history_backup_ssh_host_fingerprint" in str(installed[i_assert][1]), "the assert compares with the pinned fingerprint")
check(any(m == "ansible.builtin.command" and "ssh-keyscan" in str(t) for m, t in installed), "the key is fetched with ssh-keyscan")
check(any("delegate_to" in t and "network_history_backup_remote_host" in str(t["delegate_to"]) and "network_history_backup_remote_dir" in str(t)
          for _, t in installed), "the destination directory is created on the cloud-services host")
check(any("EXTRA_BACKUP_PATHS" in str(t) for _, t in installed), "the deploy checks that s3-backup includes the directory")
# fact-free
for f in list(ROLE.rglob("*.yml")) + list(ROLE.rglob("*.j2")):
    check("ansible_facts" not in f.read_text() and not re.search(r"\bansible_(os_family|distribution|architecture|hostname|fqdn|default_ipv4)\b", f.read_text()),
          str(f.relative_to(ANSIBLE)) + " reads a fact (roles are fact-free)")
play = yaml.safe_load((ANSIBLE / "playbooks" / "network-history.yml").read_text())
check(any(p.get("hosts") == "monitored" and p.get("gather_facts") is False and "backup.yml" in str(p) for p in play),
      "network-history.yml has a fact-free play on monitored hosts that runs backup.yml")
check("network-history.yml" in (ANSIBLE / "playbooks" / "site.yml").read_text(), "site.yml imports network-history.yml")

# ----------------------------------------------------------------- 3. templates ---
for t in ("net-history-backup.sh.j2", "net-history-backup.service.j2", "net-history-backup.timer.j2"):
    lines = (ROLE / "templates" / t).read_text().splitlines()
    head = lines[1] if lines[0].startswith("#!") else lines[0]
    check(head.startswith("# Managed by ansible/roles/network_history. Do not edit by hand."), t + " needs the Managed header")
svc = render("net-history-backup.service.j2")
check("Type=oneshot" in svc and "ExecStart=/usr/local/sbin/net-history-backup" in svc, "the service runs the script once")
for h in ("NoNewPrivileges=true", "ProtectSystem=strict", "ProtectHome=read-only", "PrivateTmp=true", "RuntimeDirectory=net-history-backup", "RuntimeDirectoryMode=0700"):
    check(h in svc, "the service has " + h)
check("ReadWritePaths=/var/backups/net-history -/var/lib/node_exporter/textfile_collector" in svc,
      "only the dump and textfile directories are writable, the optional textfile one with a leading - so a missing directory cannot stop the unit")
tmr = render("net-history-backup.timer.j2")
check("Persistent=true" in tmr and "RandomizedDelaySec=15min" in tmr and "OnCalendar=*-*-* 00:30:00 UTC" in tmr, "the timer is nightly, persistent and jittered")
check("Unit=net-history-backup.service" in tmr, "the timer names the service")


def minutes(spec):
    n = int(re.match(r"(\d+)", spec).group(1))
    return n * (60 if "h" in spec and "min" not in spec else 1) if "min" in spec or "m" in spec else n


s3_timer = (REPO / "s3-backup" / "systemd" / "s3-backup.timer").read_text()
m = re.search(r"OnCalendar=\*-\*-\* (\d\d):(\d\d):00", s3_timer)
s3_start = int(m.group(1)) * 60 + int(m.group(2))
mine = re.search(r"OnCalendar=\*-\*-\* (\d\d):(\d\d):00", tmr)
my_start = int(mine.group(1)) * 60 + int(mine.group(2))
my_jitter = int(re.search(r"RandomizedDelaySec=(\d+)min", tmr).group(1))
check(my_start + my_jitter + 30 <= s3_start, "the dump timer must finish its window at least 30 minutes before s3-backup.timer starts (%d+%d vs %d)" % (my_start, my_jitter, s3_start))

# ------------------------------------------------------------------- 4. script ---
TMP = pathlib.Path(tempfile.mkdtemp(prefix="nh-backup-test-"))


def make_env(name, **extra):
    """Render the script into a private sandbox with a fake docker and ssh on PATH."""
    root = TMP / name
    for d in ("bin", "backups", "remote", "incoming", "textfile", "cfg", "run"):
        (root / d).mkdir(parents=True, exist_ok=True)
    pw = root / "reader.password"
    pw.write_text(PASSWORD + "\n")
    pw.chmod(0o600)
    kh = root / "cfg" / "known_hosts"
    kh.write_text("203.0.113.7 ssh-ed25519 AAAAFAKE\n")
    params = dict(network_history_backup_dir=str(root / "backups"), network_history_backup_remote_dir=str(root / "remote"), network_history_backup_remote_incoming_dir=str(root / "incoming"),
                  network_history_backup_textfile=str(root / "textfile" / "net-history-backup.prom"),
                  network_history_backup_password_file=str(pw), network_history_backup_config_dir=str(root / "cfg"),
                  network_history_backup_ssh_key=str(root / "key"), network_history_backup_container_user="%d:%d" % (os.getuid(), os.getgid()))
    params.update(extra)
    script = root / "net-history-backup"
    script.write_text(render("net-history-backup.sh.j2", **params))
    script.chmod(0o755)
    (root / "receive").write_text(render("net-history-receive.sh.j2", **params))
    (root / "bin" / "docker").write_text(FAKE_DOCKER)
    (root / "bin" / "ssh").write_text(FAKE_SSH)
    for b in ("docker", "ssh"):
        (root / "bin" / b).chmod(0o755)
    return root, script


def run_script(root, script, env_extra=None, args=()):
    env = {"PATH": "%s:/usr/bin:/bin" % (root / "bin"), "HOME": str(root), "FAKE_LOG": str(root / "calls.log"),
           "FAKE_ENVLOG": str(root / "env.log"), "FAKE_RECEIVER": str(root / "receive"), "RUNTIME_DIRECTORY": str(root / "run"), "TMPDIR": str(root / "run")}
    env.update(env_extra or {})
    return subprocess.run(["bash", str(script)] + list(args), env=env, capture_output=True, text=True)


FAKE_DOCKER = r'''#!/bin/bash
# Stand-in for docker: records argv and environment, and plays pg_dump / pg_restore.
{ printf '%s\x1f' "$@"; echo; } >> "$FAKE_LOG"
env >> "$FAKE_ENVLOG"
mount=""
for a in "$@"; do case "$a" in *:/pgpass:ro) mount="${a%%:/pgpass:ro}";; esac; done
if [[ -n "$mount" ]]; then
  { echo "pgpass-mode $(stat -c %a "$mount")"; echo "pgpass-content $(cat "$mount")"; } >> "$FAKE_LOG.pgpass"
fi
case " $* " in
  *" pg_dump "*)
    [[ -n "${FAKE_DUMP_FAIL:-}" ]] && { echo "pg_dump: error: connection failed" >&2; exit 1; }
    printf 'PGDMP\x01\x0e\x00fake dump of %s\n' "$*"; head -c 2048 /dev/urandom; exit 0 ;;
  *" pg_restore "*)
    cat > /dev/null
    if [[ " $* " == *" -f /dev/null "* ]]; then
      [[ -n "${FAKE_DECODE_FAIL:-}" ]] && { echo "pg_restore: error: could not decompress data" >&2; exit 1; }
      exit 0
    fi
    [[ -n "${FAKE_TOC_BAD:-}" ]] && { echo "; Archive created"; exit 0; }
    echo "; Archive created at fake"
    echo "9; 2615 16385 SCHEMA - net net_history_writer"
    echo "200; 1259 16400 TABLE net internet_daily net_history_writer"
    echo "3000; 0 16400 TABLE DATA net internet_daily net_history_writer"
    exit 0 ;;
esac
echo "fake docker: unhandled $*" >&2; exit 2
'''

FAKE_SSH = r'''#!/bin/bash
# Stand-in for ssh: records the options, then runs the remote command with /bin/sh,
# exactly as a login shell would receive it, with stdin as the file stream.
{ printf '%s\x1f' "$@"; echo; } >> "$FAKE_LOG.ssh"
[[ -n "${FAKE_SSH_FAIL:-}" ]] && { echo "ssh: connect: refused" >&2; exit 255; }
last="${@: -1}"
# sshd runs the forced command (the receiver) with the client's command in SSH_ORIGINAL_COMMAND.
export SSH_ORIGINAL_COMMAND="$last"
if [[ -n "${FAKE_SSH_CORRUPT:-}" ]]; then { cat; echo junk; } | /bin/sh "$FAKE_RECEIVER"; else /bin/sh "$FAKE_RECEIVER"; fi
'''


def calls(root, suffix=""):
    p = pathlib.Path(str(root / "calls.log") + suffix)
    return [l.rstrip("\n").split("\x1f")[:-1] for l in p.read_text().splitlines()] if p.exists() and not suffix == ".pgpass" else (p.read_text() if p.exists() else "")


def prom(root):
    out = {}
    p = root / "textfile" / "net-history-backup.prom"
    if p.exists():
        for l in p.read_text().splitlines():
            if l and not l.startswith("#"):
                k, v = l.split()
                out[k] = float(v)
    return out


src = render("net-history-backup.sh.j2")
r = subprocess.run(["bash", "-n"], input=src, capture_output=True, text=True)
check(r.returncode == 0, "the rendered script has a syntax error: " + r.stderr)
for bad in ("PGPASSWORD", "--password", " -W ", "sshpass", "StrictHostKeyChecking=no", "accept-new", "UserKnownHostsFile=/dev/null"):
    check(bad not in src, "the script must not contain " + bad.strip())
check("{{" not in src and "{%" not in src, "no Jinja left in the script")
check(re.search(r"^set -euo pipefail$", src, re.M) is not None and "umask 077" in src, "the script is strict and private")

# 4a. a good run
root, script = make_env("good")
(root / "remote").mkdir(exist_ok=True)
for d in ("20260101T000000Z", "20260102T000000Z", "20260103T000000Z"):  # 3 old remote dumps
    (root / "remote" / ("net_history-%s.dump" % d)).write_text("old")
(root / "remote" / "unrelated.txt").write_text("keep me")
r = run_script(root, script)
check(r.returncode == 0, "good run exits 0: " + r.stderr[-400:])
dumps = sorted((root / "backups").glob("net_history-*.dump"))
check(len(dumps) == 1 and re.fullmatch(r"net_history-\d{8}T\d{6}Z\.dump", dumps[0].name), "one dump named net_history-YYYYMMDDTHHMMSSZ.dump: %s" % dumps)
check(not list((root / "backups").glob(".*")) , "no temporary file is left in the dump directory")
check(stat.S_IMODE(os.stat(root / "backups").st_mode) == 0o700, "the dump directory is 0700")
check(dumps and stat.S_IMODE(os.stat(dumps[0]).st_mode) == 0o600, "the dump is 0600")
remote = sorted(p.name for p in (root / "remote").iterdir())
check(dumps and dumps[0].name in remote and (root / "remote" / dumps[0].name).read_bytes() == dumps[0].read_bytes(), "the dump arrived byte for byte")
check("unrelated.txt" in remote and not [n for n in remote if n.startswith(".")], "remote: unrelated files stay, no .part file is left")
m = prom(root)
check(m.get("net_history_backup_last_run_success") == 1 and m.get("net_history_backup_offsite_copy_success") == 1, "metrics: run and copy succeeded: %s" % m)
check(dumps and m.get("net_history_backup_size_bytes") == dumps[0].stat().st_size, "metrics: size matches the dump")
check(abs(m.get("net_history_backup_last_success_timestamp_seconds", 0) - time.time()) < 60, "metrics: last success is now")
check(stat.S_IMODE(os.stat(root / "textfile" / "net-history-backup.prom").st_mode) == 0o644, "the textfile is world-readable for Alloy")
check(not list((root / "textfile").glob("*.prom.*")), "no temporary metrics file is left")
# docker command lines
dock = calls(root)
dump_call = next((c for c in dock if "pg_dump" in c), [])
check(dump_call[:2] == ["run", "--rm"] and "--cap-drop" in dump_call and "--read-only" in dump_call and "no-new-privileges" in dump_call, "pg_dump runs in a locked-down container")
check(all(x in dump_call for x in ("--format=custom", "--schema=net", "--no-password")), "pg_dump is custom format, schema net only, never asks for a password")
check(dump_call[dump_call.index("--dbname") + 1] == "net_history" and dump_call[dump_call.index("--username") + 1] == "net_history_reader", "dumps net_history as net_history_reader")
check(dump_call[dump_call.index("--host") + 1] == "10.10.50.126" and dump_call[dump_call.index("--port") + 1] == "5432", "connects to the PostgreSQL host")
check("PGOPTIONS=-c statement_timeout=0" in dump_call and "PGPASSFILE=/pgpass" in dump_call, "the session lifts statement_timeout and reads PGPASSFILE")
check("postgres:16-alpine" in dump_call, "uses the pinned client image")
check(not any(a in ("--schema=public", "--all", "-a") or a.startswith("--dbname=") for a in dump_call), "no other schema or database is named")
check(any("pg_restore" in c and "--list" in c and "-i" in c for c in dock), "the finished dump is verified with pg_restore --list")
check(any("pg_restore" in c and "-f" in c and "/dev/null" in c and "-i" in c for c in dock), "...and decoded in full with pg_restore -f /dev/null")
i_dump = next((i for i, c in enumerate(dock) if "pg_dump" in c), -1)
i_list = next((i for i, c in enumerate(dock) if "pg_restore" in c), -1)
check(0 <= i_dump < i_list, "verification comes after the dump")
# the password
allargs = (root / "calls.log").read_text() + (root / "calls.log.ssh").read_text()
check(PASSWORD not in allargs and "S3cr" not in allargs, "the password is in no docker or ssh argument list")
check("S3cr" not in (root / "env.log").read_text(), "the password is in no environment")
check("S3cr" not in r.stdout + r.stderr, "the password is not logged")
pg = (root / "calls.log.pgpass").read_text()
check("pgpass-mode 400" in pg, "the pgpass file is 0400: " + pg)
check("pgpass-content 10.10.50.126:5432:net_history:net_history_reader:S3cr\\:et\\\\pw-UNIQUE-4711" in pg, "pgpass escapes ':' and '\\' in the password")
check(not list((root / "run").glob("*")), "the runtime directory (with the pgpass file) is empty afterwards")
# ssh
ssh = calls(root, ".ssh")[0] if (root / "calls.log.ssh").exists() else []
opts = " ".join(ssh)
for o in ("IdentitiesOnly=yes", "BatchMode=yes", "StrictHostKeyChecking=yes", "PasswordAuthentication=no", "GlobalKnownHostsFile=/dev/null"):
    check(o in opts, "ssh option " + o)
check("-F /dev/null" in opts and ("-i " + str(root / "key")) in opts, "ssh ignores root's config and names the key")
check(("UserKnownHostsFile=" + str(root / "cfg" / "known_hosts")) in opts, "ssh trusts only the pinned known_hosts file")
check("agent@203.0.113.7" in ssh and len([c for c in calls(root, ".ssh")]) == 1, "one ssh session to the destination")
check(dumps and ssh and ssh[-1] == "%s %s" % (dumps[0].name, __import__("hashlib").sha256(dumps[0].read_bytes()).hexdigest()),
      "the remote command is exactly '<name> <sha256>': %r" % (ssh[-1:] ,))
check("sh -c" not in src and "REMOTE_INCOMING" not in src, "the client no longer builds a remote shell script")

# 4b. remote retention: 14 kept, newest first
root, script = make_env("remote-prune", network_history_backup_remote_keep=4)
for n in range(1, 10):
    (root / "remote" / ("net_history-202601%02dT000000Z.dump" % n)).write_text("old")
(root / "remote" / "net_history-notes.txt").write_text("x")
r = run_script(root, script)
left = sorted(p.name for p in (root / "remote").iterdir())
check(r.returncode == 0 and len([n for n in left if n.endswith(".dump")]) == 4, "remote keeps exactly the newest 4: %s" % left)
check("net_history-20260109T000000Z.dump" in left and "net_history-20260105T000000Z.dump" not in left, "the remote pruning drops the oldest")
check("net_history-notes.txt" in left, "the remote pruning never touches other names")

# 4c. checksum mismatch in transit
root, script = make_env("corrupt")
prev = int(time.time()) - 86400
(root / "textfile" / "net-history-backup.prom").write_text("net_history_backup_last_success_timestamp_seconds %d\n" % prev)
r = run_script(root, script, {"FAKE_SSH_CORRUPT": "1"})
check(r.returncode != 0 and "checksum mismatch" in r.stderr, "a corrupted copy fails the run")
check(not [p for p in (root / "remote").iterdir()], "nothing is left on the far side after a checksum mismatch")
m = prom(root)
check(m.get("net_history_backup_last_run_success") == 0 and m.get("net_history_backup_offsite_copy_success") == 0, "metrics: copy failed: %s" % m)
check(m.get("net_history_backup_last_success_timestamp_seconds") == prev, "the last success timestamp survives a failed run")
check(m.get("net_history_backup_size_bytes", 0) > 0 and len(list((root / "backups").glob("net_history-*.dump"))) == 1, "the local dump is kept when only the copy failed")

# 4d. ssh down
root, script = make_env("ssh-down")
r = run_script(root, script, {"FAKE_SSH_FAIL": "1"})
check(r.returncode != 0 and prom(root).get("net_history_backup_offsite_copy_success") == 0, "ssh failure fails the run and sets offsite_copy_success 0")

# 4e. dump fails
root, script = make_env("dump-fail")
r = run_script(root, script, {"FAKE_DUMP_FAIL": "1"})
check(r.returncode != 0, "a failed pg_dump fails the run")
check(not list((root / "backups").iterdir()), "a failed dump leaves no file behind: %s" % list((root / "backups").iterdir()))
check(not (root / "calls.log.ssh").exists(), "nothing is copied after a failed dump")
m = prom(root)
check(m.get("net_history_backup_last_run_success") == 0 and m.get("net_history_backup_size_bytes") == 0
      and "net_history_backup_last_success_timestamp_seconds" not in m, "metrics after a first failed run: %s" % m)

# 4f. verification fails
root, script = make_env("toc-bad")
r = run_script(root, script, {"FAKE_TOC_BAD": "1"})
check(r.returncode != 0 and "no schema net" in r.stderr, "a dump without schema net is rejected")
check(not list((root / "backups").iterdir()) and not (root / "calls.log.ssh").exists(), "a rejected dump is neither kept nor copied")

# 4f2. a dump that lists fine but cannot be decoded
root, script = make_env("decode-bad")
r = run_script(root, script, {"FAKE_DECODE_FAIL": "1"})
check(r.returncode != 0 and "could not decode" in r.stderr, "a dump that cannot be decoded is rejected")
check(not list((root / "backups").iterdir()) and not (root / "calls.log.ssh").exists(), "...and neither kept nor copied")

# 4f3. the part file lives outside the destination, stale ones are pruned, fresh ones stay
root, script = make_env("incoming2")
inc_dir = root / "incoming"
old, fresh = inc_dir / "net_history-20260101T000000Z.dump.part", inc_dir / "net_history-20260102T000000Z.dump.part"
old.write_text("x"); fresh.write_text("y")
os.utime(old, (time.time() - 3 * 86400,) * 2)
r = run_script(root, script)
check(r.returncode == 0, "run with an incoming directory: " + r.stderr[-300:])
check(not old.exists() and fresh.exists(), "a part file older than a day is pruned, a fresh one is left")
check(not [p for p in (root / "remote").iterdir() if p.name.endswith(".part") or p.name.startswith(".")], "no part file is ever left in the destination directory")
root, script = make_env("incoming3")
r = run_script(root, script, {"FAKE_SSH_CORRUPT": "1"})
check(r.returncode != 0 and not list((root / "incoming").iterdir()), "after a failed copy the part file is removed from the incoming directory")

# 4j. the receiver, executed locally against temp directories (what sshd runs as the forced command)
import hashlib

RECV_NAME = "net_history-20260301T000000Z.dump"


def recv_env(name, **extra):
    root = TMP / name
    for d in ("remote", "incoming"):
        (root / d).mkdir(parents=True, exist_ok=True)
    f = root / "receive"
    f.write_text(render("net-history-receive.sh.j2", network_history_backup_remote_dir=str(root / "remote"),
                        network_history_backup_remote_incoming_dir=str(root / "incoming"), **extra))
    return root, f


def recv_run(root, f, request, data=b"payload-bytes\n"):
    env = {"PATH": "/usr/bin:/bin", "HOME": str(root)}
    if request is not None:
        env["SSH_ORIGINAL_COMMAND"] = request
    return subprocess.run(["/bin/sh", str(f)], input=data, env=env, capture_output=True)


def tree(root):
    return sorted(str(p.relative_to(root)) for d in ("remote", "incoming") for p in (root / d).rglob("*"))


rsrc = render("net-history-receive.sh.j2")
check(subprocess.run(["/bin/sh", "-n"], input=rsrc.encode(), capture_output=True).returncode == 0, "the receiver has a syntax error")
check("{{" not in rsrc and "{%" not in rsrc and re.search(r"^set -eu$", rsrc, re.M) and "umask 077" in rsrc, "the receiver is strict and private, no Jinja left")
check("sudo" not in rsrc, "the receiver needs no sudo")
good = b"payload-bytes\n"
gsum = hashlib.sha256(good).hexdigest()

root, f = recv_env("recv-good", network_history_backup_remote_keep=3)
for n in range(1, 6):
    (root / "remote" / ("net_history-202602%02dT000000Z.dump" % n)).write_text("old")
(root / "remote" / "unrelated.txt").write_text("keep")
r = recv_run(root, f, "%s %s" % (RECV_NAME, gsum), good)
left = sorted(p.name for p in (root / "remote").iterdir())
check(r.returncode == 0, "receiver accepts a good request: %r" % r.stderr)
check((root / "remote" / RECV_NAME).is_file() and (root / "remote" / RECV_NAME).read_bytes() == good, "the dump is placed byte for byte")
check([n for n in left if n.endswith(".dump")] == ["net_history-20260204T000000Z.dump", "net_history-20260205T000000Z.dump", RECV_NAME],
      "the receiver keeps exactly the newest 3: %s" % left)
check("unrelated.txt" in left and not list((root / "incoming").iterdir()), "other names stay, no part file is left")
check((root / "remote" / RECV_NAME).exists() and stat.S_IMODE(os.stat(root / "remote" / RECV_NAME).st_mode) == 0o600, "the placed dump is 0600")

root, f = recv_env("recv-badsum")
r = recv_run(root, f, "%s %s" % (RECV_NAME, "0" * 64), good)
check(r.returncode != 0 and b"checksum mismatch" in r.stderr, "a wrong sha256 is refused")
check(tree(root) == [], "a wrong sha256 leaves no file and no part file: %s" % tree(root))

rejects = {
    "extra field": "%s %s extra" % (RECV_NAME, gsum),
    "missing sha": RECV_NAME,
    "missing name": " " + gsum,
    "metacharacters": "name;rm -rf / %s" % gsum,
    "metacharacters in sum": "%s %s;touch /tmp/x" % (RECV_NAME, gsum),
    "command substitution": "$(touch x).dump %s" % gsum,
    "path traversal": "../x %s" % gsum,
    "traversal in a name": "../net_history-20260301T000000Z.dump %s" % gsum,
    "slash in name": "sub/%s %s" % (RECV_NAME, gsum),
    "name not matching": "other.dump %s" % gsum,
    "name with suffix": "%s.part %s" % (RECV_NAME, gsum),
    "uppercase sha": "%s %s" % (RECV_NAME, gsum.upper()),
    "short sha": "%s %s" % (RECV_NAME, gsum[:63]),
    "long sha": "%s %sa" % (RECV_NAME, gsum),
    "double space": "%s  %s" % (RECV_NAME, gsum),
    "newline": "%s\n%s" % (RECV_NAME, gsum),
    "newline after a valid name": "%s\nfoo %s" % (RECV_NAME, gsum),
    "newline after a valid sha": "%s %s\nfoo" % (RECV_NAME, gsum),
    "tab": "%s\t%s" % (RECV_NAME, gsum),
    "shell command": "sh -c 'cat /etc/passwd'",
    "empty": "",
    "dot name": ". " + gsum,
}
for label, req in rejects.items():
    root, f = recv_env("recv-rej")
    for p in list((root / "remote").iterdir()) + list((root / "incoming").iterdir()):
        p.unlink()
    r = recv_run(root, f, req, good)
    check(r.returncode != 0 and r.stderr, "receiver refuses (%s) with a message: rc=%d" % (label, r.returncode))
    check(tree(root) == [], "refused request (%s) writes nothing: %s" % (label, tree(root)))
root, f = recv_env("recv-unset")
r = recv_run(root, f, None, good)
check(r.returncode != 0 and tree(root) == [], "no SSH_ORIGINAL_COMMAND (an interactive login) is refused")

root, f = recv_env("recv-parts")
old, fresh = root / "incoming" / "net_history-20260101T000000Z.dump.part", root / "incoming" / "net_history-20260102T000000Z.dump.part"
old.write_text("x"); fresh.write_text("y")
os.utime(old, (time.time() - 3 * 86400,) * 2)
r = recv_run(root, f, "%s %s" % (RECV_NAME, gsum), good)
check(r.returncode == 0 and not old.exists() and fresh.exists(), "old part files are cleaned, fresh ones stay")
root, f = recv_env("recv-parts2")
old = root / "incoming" / "net_history-20260101T000000Z.dump.part"
old.write_text("x")
os.utime(old, (time.time() - 3 * 86400,) * 2)
recv_run(root, f, "bad request", good)
check(old.exists(), "a refused request does nothing at all (not even cleaning)")

# 4g. local pruning: source the script and call prune_local
root, script = make_env("prune")
for n in range(1, 8):
    (root / "backups" / ("net_history-202601%02dT010203Z.dump" % n)).write_text("d")
(root / "backups" / "notes.txt").write_text("keep")
(root / "backups" / "net_history-latest.dump").write_text("keep")
(root / "backups" / ".net_history-20260101T000000Z.dump.tmp").write_text("junk")
r = subprocess.run(["bash", "-c", 'source "$1"; prune_local "$2" 3', "x", str(script), str(root / "backups")], capture_output=True, text=True)
left = sorted(p.name for p in (root / "backups").iterdir())
check(r.returncode == 0, "prune_local runs: " + r.stderr)
check([n for n in left if re.fullmatch(r"net_history-\d{8}T\d{6}Z\.dump", n)] == ["net_history-20260105T010203Z.dump", "net_history-20260106T010203Z.dump", "net_history-20260107T010203Z.dump"],
      "local pruning keeps exactly the newest 3: %s" % left)
check("notes.txt" in left and "net_history-latest.dump" in left, "local pruning leaves other names alone")
check(".net_history-20260101T000000Z.dump.tmp" not in left, "a leftover temporary file is removed")
r = subprocess.run(["bash", "-c", 'source "$1"; prune_local "$2" 3', "x", str(script), str(root / "backups")], capture_output=True, text=True)
check(r.returncode == 0 and len(list((root / "backups").glob("net_history-2*"))) == 3, "pruning again is a no-op")
# a failed run still prunes nothing it should not: fewer than N files
root, script = make_env("prune-few")
(root / "backups" / "net_history-20260101T010203Z.dump").write_text("d")
subprocess.run(["bash", "-c", 'source "$1"; prune_local "$2" 30', "x", str(script), str(root / "backups")], capture_output=True)
check(len(list((root / "backups").glob("net_history-2*"))) == 1, "fewer dumps than the keep count: none removed")

# 4h. the full run prunes at the configured count
root, script = make_env("keep2", network_history_backup_keep=2)
for n in range(1, 5):
    (root / "backups" / ("net_history-202601%02dT010203Z.dump" % n)).write_text("d")
r = run_script(root, script)
check(r.returncode == 0 and len(list((root / "backups").glob("net_history-2*"))) == 2, "a run keeps the newest network_history_backup_keep dumps")

# 4i. missing password file
root, script = make_env("nopw")
(root / "reader.password").unlink()
r = run_script(root, script)
check(r.returncode != 0 and "cannot read" in r.stderr and not (root / "calls.log").exists(), "a missing reader password fails before any docker call")

# ------------------------------------------------- 5. real PostgreSQL, if possible ---
def have_docker():
    if shutil.which("docker") is None:
        return False
    if subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
        return False
    return subprocess.run(["docker", "image", "inspect", "postgres:16-alpine"], capture_output=True).returncode == 0


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Pg:
    def __init__(self):
        self.name = "nhb-test-%d" % os.getpid()
        self.port = free_port()
        subprocess.run(["docker", "run", "--rm", "-d", "--name", self.name, "-p", "127.0.0.1:%d:5432" % self.port,
                        "-e", "POSTGRES_USER=jarvis", "-e", "POSTGRES_PASSWORD=su", "postgres:16-alpine"], check=True, capture_output=True)
        for _ in range(60):
            if subprocess.run(["docker", "exec", self.name, "psql", "-U", "jarvis", "-h", "127.0.0.1", "-c", "select 1"], capture_output=True).returncode == 0:
                break
            time.sleep(1)
        else:
            raise RuntimeError("postgres did not start")
        time.sleep(1)

    def psql(self, sql, db="postgres", user="jarvis"):
        return subprocess.run(["docker", "exec", "-i", self.name, "psql", "-U", user, "-d", db, "-v", "ON_ERROR_STOP=1", "-X", "-A", "-t", "-f", "-"],
                              input=sql, capture_output=True, text=True)

    def stop(self):
        subprocess.run(["docker", "rm", "-f", self.name], capture_output=True)


REAL = {}
if not have_docker():
    skipped.append("real PostgreSQL checks (needs docker and the postgres:16-alpine image)")
else:
    pg = Pg()
    try:
        prov = render("db-provision.sql.j2", network_history_reader_password="rdpw", network_history_writer_password="wrpw")
        r = pg.psql(prov)
        check(r.returncode == 0, "the role's provisioning SQL runs on the throwaway database: " + r.stderr[-300:])
        r = pg.psql("""
            SET ROLE net_history_writer;
            CREATE TABLE net.internet_daily (day date PRIMARY KEY, up_seconds bigint NOT NULL, note text);
            COMMENT ON TABLE net.internet_daily IS 'one row per day';
            INSERT INTO net.internet_daily SELECT d::date, 86400, 'row ' || d FROM generate_series('2026-01-01'::date, '2026-03-31', '1 day') d;
            CREATE TABLE net.outage_events (id text PRIMARY KEY, started timestamptz NOT NULL);
            INSERT INTO net.outage_events VALUES ('a', now()), ('b', now());
            CREATE VIEW net.monthly_internet AS SELECT date_trunc('month', day) AS month, sum(up_seconds) AS up FROM net.internet_daily GROUP BY 1;
            """, db="net_history")
        check(r.returncode == 0, "the throwaway net schema is created: " + r.stderr[-300:])
        # a second database that must never end up in a dump
        r = pg.psql("CREATE DATABASE jarvis_memory_stand_in; ")
        r = pg.psql("CREATE TABLE secret_memory (t text); INSERT INTO secret_memory VALUES ('NEVER-IN-THE-DUMP');", db="jarvis_memory_stand_in")
        r = pg.psql("CREATE TABLE net.leak (t text);", db="net_history")  # dropped again below; proves --schema works only if public/other are absent
        pg.psql("DROP TABLE net.leak;", db="net_history")
        r = pg.psql("CREATE SCHEMA other; CREATE TABLE other.t (t text); INSERT INTO other.t VALUES ('OTHER-SCHEMA-ROW');", db="net_history")

        # the reader's real limits, and the override
        def reader(sql, opts=None):
            env = {"PGPASSWORD": "rdpw"}
            cmd = ["docker", "run", "--rm", "--network", "host", "-e", "PGPASSWORD=rdpw"]
            if opts:
                cmd += ["-e", "PGOPTIONS=" + opts]
            cmd += ["postgres:16-alpine", "psql", "-h", "127.0.0.1", "-p", str(pg.port), "-U", "net_history_reader", "-d", "net_history", "-X", "-A", "-t", "-c", sql]
            return subprocess.run(cmd, capture_output=True, text=True)

        r = reader("SHOW statement_timeout")
        check(r.stdout.strip() == "30s", "the reader's session timeout is 30 s as provisioned: %r" % r.stdout)
        r = reader("SHOW default_transaction_read_only")
        check(r.stdout.strip() == "on", "the reader's sessions are read-only: %r" % r.stdout)
        r = reader("SHOW statement_timeout", "-c statement_timeout=0")
        check(r.stdout.strip() == "0", "a startup option overrides the role's statement_timeout: %r" % (r.stdout + r.stderr))
        pg.psql("ALTER ROLE net_history_reader SET statement_timeout = '1s';")
        r = reader("SELECT pg_sleep(2)")
        check(r.returncode != 0 and "statement timeout" in r.stderr, "with a 1 s role timeout a 2 s query is cancelled (proof the timeout bites)")
        r = reader("SELECT pg_sleep(2)", "-c statement_timeout=0")
        check(r.returncode == 0, "...and the dump's PGOPTIONS lets it finish: " + r.stderr)
        pg.psql("ALTER ROLE net_history_reader SET statement_timeout = '30s';")

        # run the real script against it (only ssh is faked)
        root, script = make_env("real", network_history_db_address="127.0.0.1", network_history_db_port=pg.port)
        (root / "reader.password").write_text("rdpw\n")
        (root / "bin" / "docker").unlink()  # the real docker
        (root / "bin" / "docker").symlink_to(shutil.which("docker"))
        r = run_script(root, script, {"DOCKER_CONFIG": str(root / ".docker")})
        REAL["out"] = r.stderr
        check(r.returncode == 0, "the real script dumps, verifies and copies: " + r.stderr[-600:])
        dumps = sorted((root / "backups").glob("net_history-*.dump"))
        check(len(dumps) == 1 and dumps[0].stat().st_size > 500, "a real dump file exists")
        if dumps:
            dump = dumps[0]
            toc = subprocess.run(["docker", "run", "--rm", "-i", "postgres:16-alpine", "pg_restore", "--list"], stdin=open(dump, "rb"), capture_output=True, text=True)
            REAL["toc"] = toc.stdout
            check(toc.returncode == 0 and re.search(r" SCHEMA - net ", toc.stdout) and re.search(r" TABLE DATA net internet_daily ", toc.stdout),
                  "pg_restore --list shows schema net and its table data")
            check("secret_memory" not in toc.stdout and "other" not in re.findall(r"SCHEMA - (\w+)", toc.stdout) and "jarvis_memory" not in toc.stdout,
                  "the dump lists only schema net objects")
            raw = dump.read_bytes()
            check(b"NEVER-IN-THE-DUMP" not in raw and b"OTHER-SCHEMA-ROW" not in raw, "no other database's or schema's data is in the dump")
            m = prom(root)
            check(m.get("net_history_backup_last_run_success") == 1, "real run metrics: %s" % m)
            # decoding catches damage that --list does not
            cut = TMP / "truncated.dump"
            raw_dump = bytearray(dump.read_bytes())
            mid = len(raw_dump) - 120
            raw_dump[mid:mid + 60] = b"\xff" * 60  # damage inside the compressed data blocks, the table of contents is intact
            cut.write_bytes(bytes(raw_dump))
            lst = subprocess.run(["docker", "run", "--rm", "-i", "postgres:16-alpine", "pg_restore", "--list"], stdin=open(cut, "rb"), capture_output=True)
            dec = subprocess.run(["docker", "run", "--rm", "-i", "postgres:16-alpine", "pg_restore", "-f", "/dev/null"], stdin=open(cut, "rb"), capture_output=True)
            REAL["trunc"] = "list rc=%d decode rc=%d (%s)" % (lst.returncode, dec.returncode, dec.stderr.decode("utf-8", "replace").strip()[:80])
            check(lst.returncode == 0, "pg_restore --list alone does not notice damage inside the data blocks")
            check(dec.returncode != 0, "a dump damaged inside its data blocks fails pg_restore -f /dev/null: " + REAL["trunc"])
            good = subprocess.run(["docker", "run", "--rm", "-i", "postgres:16-alpine", "pg_restore", "-f", "/dev/null"], stdin=open(dump, "rb"), capture_output=True, text=True)
            check(good.returncode == 0, "the good dump decodes: " + good.stderr)
            # restore 1: into a NEW database for inspection (the documented command)
            pg.psql("CREATE DATABASE net_history_restore;")
            rs = subprocess.run(["docker", "run", "--rm", "-i", "--network", "host", "-e", "PGPASSWORD=su", "postgres:16-alpine", "pg_restore", "-h", "127.0.0.1", "-p", str(pg.port),
                                 "-U", "jarvis", "-d", "net_history_restore", "--no-owner", "--no-privileges", "--single-transaction"], stdin=open(dump, "rb"), capture_output=True, text=True)
            check(rs.returncode == 0, "restore into a new database works: " + rs.stderr[-300:])
            n = pg.psql("SELECT count(*) FROM net.internet_daily; SELECT count(*) FROM net.monthly_internet;", db="net_history_restore").stdout.split()
            check(n == ["90", "3"], "the restored copy has the rows and the view: %s" % n)
            # restore 2: over the live database with --clean --if-exists, after data loss
            def restore_live(*extra):
                return subprocess.run(["docker", "run", "--rm", "-i", "--network", "host", "-e", "PGPASSWORD=su", "postgres:16-alpine", "pg_restore", "-h", "127.0.0.1", "-p", str(pg.port),
                                       "-U", "jarvis", "-d", "net_history"] + list(extra), stdin=open(dump, "rb"), capture_output=True, text=True)
            pg.psql("DELETE FROM net.internet_daily WHERE day < '2026-03-01'; DROP VIEW net.monthly_internet;", db="net_history")
            rs = restore_live("--clean", "--if-exists", "--single-transaction")
            check(rs.returncode == 0, "--clean --if-exists restore over net_history works: " + rs.stderr[-300:])
            n = pg.psql("SELECT count(*) FROM net.internet_daily;", db="net_history").stdout.split()
            check(n == ["90"], "the data lost after the dump is back: %s" % n)
            # an object created after the dump stops --clean from dropping the schema: documented, so prove it
            pg.psql("CREATE TABLE net.post_dump_table (x int);", db="net_history")
            rs = restore_live("--clean", "--if-exists", "--single-transaction")
            check(rs.returncode != 0 and "cannot drop schema net" in rs.stderr, "--clean cannot drop schema net while it holds an object the dump does not know")
            check(pg.psql("SELECT to_regclass('net.post_dump_table') IS NOT NULL AND (SELECT count(*) FROM net.internet_daily) = 90;", db="net_history").stdout.strip() == "t",
                  "with --single-transaction the failed restore left net_history exactly as it was")
            pg.psql("DROP SCHEMA net CASCADE;", db="net_history")
            rs = restore_live("--single-transaction")
            check(rs.returncode == 0, "after DROP SCHEMA net CASCADE a plain pg_restore into net_history works: " + rs.stderr[-300:])
            check(pg.psql("SELECT to_regclass('net.post_dump_table') IS NULL;", db="net_history").stdout.strip() == "t", "the object created after the dump is gone")
            n = pg.psql("SELECT count(*) FROM net.internet_daily;", db="net_history").stdout.split()
            check(n == ["90"], "the data is back after the drop and restore: %s" % n)
            check(pg.psql("SELECT has_table_privilege('net_history_reader', 'net.internet_daily', 'SELECT');", db="net_history").stdout.strip() == "t",
                  "the reader's SELECT privilege is restored with the dump")
            check(pg.psql("SELECT count(*) FROM secret_memory;", db="jarvis_memory_stand_in").stdout.strip() == "1", "the other database was never touched")
    finally:
        pg.stop()

# -------------------------------------------------------------- 6. the alert rule ---
rules_text = (REPO / "monitoring" / "grafana" / "provisioning" / "alerting" / "rules-backup.yaml").read_text()
doc = yaml.safe_load(rules_text)
group = doc["groups"][0]
check(doc["apiVersion"] == 1 and group["folder"] == "Fleet" and group["name"] == "backup" and group["interval"] == "5m", "rules-backup.yaml keeps its folder, group and interval")
rule = next((r for r in group["rules"] if r["uid"] == "fleet-net-history-backup-stale"), None)
check(rule is not None, "the alert rule fleet-net-history-backup-stale exists")
uids = [r["uid"] for r in group["rules"]]
check(len(uids) == len(set(uids)), "alert rule uids are unique")
if rule:
    check(rule["title"] == "Network History Backup Stale", "title")
    check(rule["condition"] == "C" and [d["refId"] for d in rule["data"]] == ["A", "B", "C"], "the A, B, C pipeline of the other rules")
    check(rule["labels"]["severity"] in ("warning", "critical"), "routed by a severity label the policies know")
    check(rule["noDataState"] == "OK" and rule["execErrState"] == "Error", "no data is fine (the host may have the backup off), errors error")
    expr = rule["data"][0]["model"]["expr"]
    check("net_history_backup_last_success_timestamp_seconds" in expr and "max_over_time" in expr and "[7d]" in expr, "the query reads the last-success metric through max_over_time[7d]")
    check(rule["data"][2]["model"]["conditions"][0]["evaluator"] == {"type": "gt", "params": [180000]}, "the threshold is 50 h (180000 s): one failed night (about 48 h) does not page, two do")
    check(rule["data"][0]["datasourceUid"] == "prometheus" and rule["data"][0]["model"]["instant"] is True, "instant query on the prometheus datasource")
    check(rule["annotations"].get("summary") and rule["annotations"].get("runbook") and "net-history-backup" in rule["annotations"]["runbook"], "summary and runbook")
    check(isinstance(rule["for"], str) and rule["for"].endswith(("m", "h")), "has a for:")
for r in group["rules"]:
    check(r["noDataState"] == "OK", r["uid"] + " has noDataState OK (this file's header promises it)")
check("noDataState: Alerting" not in rules_text.split("groups:")[0], "the header no longer describes an Alerting exception")
check("36 h" not in rules_text and "never trips" not in rules_text, "no stale 36 h claim in the rule comments")
check("net_history_backup_last_success_timestamp_seconds" in src and "last_run_success" in src and "size_bytes" in src and "offsite_copy_success" in src,
      "the script writes the metrics the rule and docs name")

# ------------------------------------------------------------------- 7. the docs ---
metrics_md = (REPO / "monitoring" / "docs" / "reference" / "metrics.md").read_text()
for mname in re.findall(r"HELP (net_history_backup_\w+)", src):
    check("`" + mname + "`" in metrics_md, mname + " is not documented in monitoring/docs/reference/metrics.md")
alerting_md = (REPO / "monitoring" / "docs" / "monitoring" / "alerting.md").read_text()
check("fleet-net-history-backup-stale" in alerting_md, "alerting.md lists the rule")
tabs = re.split(r'^=== "', alerting_md, flags=re.M)
backup_tab = next((t for t in tabs if t.startswith("Backup (6)")), "")
storage_tab = next((t for t in tabs if t.startswith("Storage")), "")
check("fleet-net-history-backup-stale" in backup_tab and "50 hours" in backup_tab, "alerting.md lists the rule on the Backup tab with the 50 h threshold")
check("network history" not in storage_tab and "fleet-net-history" not in storage_tab and "every rule uses `noDataState: OK`" in storage_tab, "the Storage tab keeps its original text")
check("36" not in alerting_md.split('=== "Backup (6)"')[1].split('=== "Network')[0], "alerting.md has no 36 h claim")
retention_md = (REPO / "monitoring" / "docs" / "operations" / "retention.md").read_text()
check(retention_md.count("--single-transaction") >= 3, "both restore commands use --single-transaction")
check("`-j`" in retention_md and "standard input" in retention_md, "retention.md says parallel restore is not available")
check("pg_restore -f /dev/null" in retention_md, "retention.md describes the full-decode verification")
for needle in ("pg_restore", "--clean --if-exists", "schema `net`", "net_history_restore", "s3-backup-restore files", "/var/lib/s3-backup/extra/net-history"):
    check(needle in retention_md, "retention.md restore section mentions " + needle)
playbooks_md = (ANSIBLE / "docs" / "reference" / "playbooks.md").read_text()
pl = playbooks_md.split("\n")
bi = next((i for i, l in enumerate(pl) if l.startswith("| Backs up the database off-site |")), -1)
check(bi > 0 and pl[bi - 1].startswith("|") and pl[bi + 1].strip() == "", "the backup row sits inside the role's table, not on its own")
check("--secrets aws" not in playbooks_md.split("Enable the off-site backup")[1].split("```")[2] if "Enable the off-site backup" in playbooks_md else False,
      "playbooks.md does not tell the operator to re-run install.sh with fixed flags")
check("restrict,from=" in playbooks_md and "network_history_backup_ssh_key" in playbooks_md, "playbooks.md documents a restricted dedicated key")
check("net-history-receive" in playbooks_md and "network_history_backup_ssh_from" in playbooks_md and "authorized_keys" in playbooks_md
      and "roll back" in playbooks_md.lower(), "playbooks.md documents the receiver, the from list and the rollback")
check("infra-worker" not in playbooks_md.split("Backs up the database off-site")[1].split("Coverage:")[0] and "infra-worker" not in variables_md.split("network_history_backup_ssh_key")[1][:600],
      "the docs no longer name the fleet key as the backup key")
check("network_history_backup_enabled" in playbooks_md and "net-history-backup.timer" in playbooks_md, "playbooks.md documents the backup")
dataflow_md = (REPO / "monitoring" / "docs" / "architecture" / "data-flow.md").read_text()
check("net_history_backup_" in dataflow_md and "retention.md" in dataflow_md or "Restore the network history" in dataflow_md, "data-flow.md points at the backup and the restore")
s3_ops = (REPO / "s3-backup" / "docs" / "operations.md").read_text()
check("EXTRA_BACKUP_PATHS" in s3_ops and "net-history" in s3_ops, "s3-backup docs name the extra path")
check(not (ROLE / "templates" / "net-history-backup.sh.j2").read_text().count("\u2014"), "no em dash in the script")

shutil.rmtree(TMP, ignore_errors=True)
if os.environ.get("NH_VERBOSE"):
    print("truncated dump:", REAL.get("trunc"))
if skipped:
    print("SKIPPED: " + "; ".join(skipped))
if errors:
    print("FAILED: %d problem(s)" % len(errors))
    for e in errors:
        print("  - " + e)
    sys.exit(1)
print("ok")
