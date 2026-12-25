#!/usr/bin/env python3
"""Test roles/lease_netlog: the collector against a fake ssh, and the role's text.

    python3 -I ansible/tests/lease-netlog-test.py

Covers: direction, network, port and byte counts; the collector's own logins are left out;
the journal position moves only with good output; a VM that is off, a stopped recorder, a
cleared journal, endless output, a hanging VM and forged lines; the metric is rewritten in
place; the service cannot write elsewhere; defaults, variables page and playbook agree.
"""
import importlib.util
import json
import os
import pathlib
import re
import stat
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
ROLE = ROOT / "ansible" / "roles" / "lease_netlog"
errors = []


def check(cond, msg):
    if not cond:
        errors.append(msg)


spec = importlib.util.spec_from_file_location("collector", ROLE / "files" / "lease-netlog-collector.py")
c = importlib.util.module_from_spec(spec)
sys.dont_write_bytecode = True
spec.loader.exec_module(c)

NEW_OUT = "    [NEW] tcp      6 120 SYN_SENT src=10.10.90.10 dst=192.0.2.1 sport=40000 dport=443 [UNREPLIED] src=192.0.2.1 dst=10.10.90.10 sport=443 dport=40000"
END_OUT = "[DESTROY] tcp      6 src=10.10.90.10 dst=8.8.8.8 sport=40000 dport=443 packets=5 bytes=700 src=8.8.8.8 dst=10.10.90.10 sport=443 dport=40000 packets=9 bytes=9000 [ASSURED]"
END_IN = "[DESTROY] tcp      6 src=100.64.0.7 dst=100.64.0.10 sport=50000 dport=22 packets=5 bytes=300 src=100.64.0.10 dst=100.64.0.7 sport=22 dport=50000 packets=9 bytes=4000 [ASSURED]"
OWN_SSH = "    [NEW] tcp      6 120 SYN_SENT src=100.64.0.5 dst=100.64.0.10 sport=50000 dport=22 [UNREPLIED] src=100.64.0.10 dst=100.64.0.5 sport=22 dport=50000"
END_V6 = "[DESTROY] udp      17 src=fd7a:115c:a1e0::7 dst=fd7a:115c:a1e0::10 sport=1 dport=53 packets=1 bytes=60 src=fd7a:115c:a1e0::10 dst=fd7a:115c:a1e0::7 sport=53 dport=1 packets=1 bytes=90"
FWD = "    [NEW] icmp     1 30 src=172.17.0.2 dst=8.8.8.8 type=8 code=0 id=5 [UNREPLIED] src=8.8.8.8 dst=10.10.90.10 type=0 code=0 id=5"
FORGED = ['[NEW] tcp 6 src=1.2.3.4"} dst=10.10.90.10 sport=1 dport=2', "[NEW] tcp 6 src=1.2.3.4 dst=10.10.90.10 sport=1 dport=99999",
          "[NEW] <b> 6 src=1.2.3.4 dst=10.10.90.10", "[DESTROY] tcp 6 src=1.2.3.4 dst=10.10.90.10 dport=1 bytes=" + "9" * 40,
          "[NEW] tcp src=1.2.3.4", '{"t":"conn","guest":"other"}', "", "[NEW] tcp 6 dst=10.10.90.10 src=:::::"]
TARGET = {"guest": "vm-a", "ssh_host": "vm-a", "addresses": ["10.10.90.10", "100.64.0.10", "fd7a:115c:a1e0::10"]}
CURSOR = "s=0a1b;i=2f;b=33;m=4;t=5;x=6"

with tempfile.TemporaryDirectory() as tmp:
    tmp = pathlib.Path(tmp)
    ssh = tmp / "ssh"
    ssh.write_text(f'#!/bin/sh\nfor a in "$@"; do last=$a; done\necho "$*" >> "{tmp}/calls"\n. "{tmp}/answer"\n')
    ssh.chmod(0o755)
    os.environ["PATH"] = f"{tmp}:{os.environ['PATH']}"
    prom = tmp / "lease-netlog.prom"
    prom.write_text("x" * 4000)
    config = {"targets": [TARGET], "ignore_ssh_from": ["100.64.0.5"], "interval": 60,
              "state_file": str(tmp / "state.json"), "textfile": str(prom)}
    said = []
    c.say = said.append
    state = {}

    def answer(text="", code=0, first="active", cursor=CURSOR, extra=""):
        (tmp / "out").write_text(first + "\n" + text + (f"\n-- cursor: {cursor}\n" if cursor else ""))
        (tmp / "answer").write_text(f'cat "{tmp}/out"\n{extra}\nexit {code}\n')
        (tmp / "calls").write_text("")
        said.clear()
        inode = prom.stat().st_ino
        c.round_of(config, state)
        check(prom.stat().st_ino == inode, "the metrics file was replaced; the service may only rewrite it")
        return (tmp / "calls").read_text()

    call = answer("\n".join([NEW_OUT, END_OUT, END_IN, OWN_SSH, END_V6, FWD] + FORGED))
    check("--since=-10min" in call and "-n +40000" in call, "the first round does not start from recent lines: " + call)
    for option in ("BatchMode=yes", "StrictHostKeyChecking=yes", "ClearAllForwardings=yes", " -a ", " -x "):
        check(option in call, f"ssh runs without {option.strip()}")
    rows = {(r["dir"], r["net"], r["peer"], r["proto"], r["port"]): (r["opened"], r["closed"], r["up"], r["down"])
            for r in said if r["t"] == "conn"}
    want = {("out", "private", "192.0.2.1", "tcp", 443): (1, 0, 0, 0),
            ("out", "internet", "8.8.8.8", "tcp", 443): (0, 1, 700, 9000),
            ("in", "tailnet", "100.64.0.7", "tcp", 22): (0, 1, 4000, 300),
            ("in", "tailnet", "fd7a:115c:a1e0::7", "udp", 53): (0, 1, 90, 60),
            ("fwd", "internet", "8.8.8.8", "icmp", 0): (1, 0, 0, 0)}
    check(rows == want, f"records:\n  got  {rows}\n  want {want}")
    check(said[0] == {"t": "state", "guest": "vm-a", "state": "recording"}, f"no state line: {said[:1]}")
    text = prom.read_text()
    check(re.search(r'^fleet_lease_netlog_last_success_timestamp_seconds\{guest="vm-a"\} \d{10}$', text, re.M)
          and "x" not in text.split("}")[-1] and len(text) < 400, "the metric is wrong: " + text[-200:])

    call = answer("")
    check(f"--after-cursor='{CURSOR}'" in call, "the next round does not go on from the position: " + call)
    check(not said, f"a quiet round printed something: {said}")
    # nft flush ruleset in the VM: the service is active and nothing comes any more
    state["vm-a"]["last_success"] = int(time.time()) - 1000
    was = state["vm-a"]["last_success"]
    answer("")
    check(said == [{"t": "state", "guest": "vm-a", "state": "recorder silent"}] and state["vm-a"]["last_success"] == was,
          f"a recorder that records nothing counts as healthy: {said}")
    answer(OWN_SSH)
    check(state["vm-a"]["last_success"] > was and [r["t"] for r in said] == ["state"],
          "the collector's own login does not prove that the recorder works, or is printed")

    good = dict(state["vm-a"])
    state["vm-a"]["last_success"] = 5
    for what, kwargs, word in (
            ("off", {"code": 255, "first": "ssh: connect: timed out", "cursor": None}, "unreachable"),
            ("recorder stopped", {"code": 3, "first": "inactive", "cursor": None}, "recorder not running"),
            ("no cursor", {"text": NEW_OUT, "cursor": None}, "bad output"),
            ("a longer line than any record", {"text": "[NEW] tcp " + "src=1 " * 300}, "too much output or too slow"),
            ("hostile cursor", {"text": NEW_OUT, "cursor": "x'; reboot #"}, "bad cursor")):
        answer(**kwargs)
        check(said == [{"t": "state", "guest": "vm-a", "state": word}], f"{what}: {said}")
        check(state["vm-a"]["last_success"] == 5 and state["vm-a"]["cursor"] == good["cursor"], f"{what} counted as a success")
    answer(code=1, cursor=None)
    check(state["vm-a"]["cursor"] is None and state["vm-a"]["last_success"] == 5, "a cleared journal keeps a dead position")

    c.MAX_SECONDS = 2
    for what, extra in (("endless output", "exec yes '[NEW] tcp'"), ("a hanging VM", "exec sleep 60")):
        began = time.monotonic()
        answer(extra=extra)
        check(time.monotonic() - began < 10 and state["vm-a"]["word"] == "too much output or too slow", f"{what} was not cut off")

    many = [NEW_OUT.replace("192.0.2.1", f"192.0.{i // 250}.{i % 250 + 1}") for i in range(1000)]
    def summarise(lines):
        now = c.Round(TARGET, set())
        for line in ["active"] + lines:
            now.take(line)
        return now.records()

    records = summarise(many)
    # 300 lines and one remainder per network (192.0.2.0/24 is private, its neighbours are not)
    check(len(records) == 302 and sum(r["opened"] for r in records) == 1000, f"the cap lost connections: {len(records)}")
    forged = summarise([f"[NEW] tcp 6 src=10.10.{i // 250}.{i % 250} dst=1.1.1.1 dport={i}" for i in range(20000)])
    check(len(forged) <= 309 and sum(r["opened"] for r in forged) == 20000, f"invented sources get past the cap: {len(forged)}")
    check(all(r["vm"] == "" for r in forged), "an invented source is printed as the VM")

    # A hostile VM next to an honest one: the honest one's round is kept whatever the other sends.
    (tmp / "answer").write_text(f'case "$*" in *vm-b*) exec yes "[NEW] tcp" ;; esac\ncat "{tmp}/out"\n')
    (tmp / "out").write_text(f"active\n{NEW_OUT}\n-- cursor: {CURSOR}\n")
    two = {**config, "targets": [TARGET, {**TARGET, "guest": "vm-b", "ssh_host": "vm-b"}]}
    fresh = {}
    c.round_of(two, fresh)
    text = prom.read_text()
    check(fresh["vm-b"]["word"] == "too much output or too slow" and fresh["vm-a"]["cursor"] == CURSOR
          and re.search(r'"vm-a"\} \d{10}\n.*"vm-b"\} 0\n', text), f"one VM's output cost another's round: {fresh} {text}")

check(c.network_of(c.ipaddress.ip_address("239.255.255.250")) == "private", "local multicast counts as internet")

# --- the role ----------------------------------------------------------------------------------
unit = (ROLE / "templates" / "lease-netlog-collector.service.j2").read_text()
for needle in ("User={{ lease_netlog_user }}", "NoNewPrivileges=yes", "ProtectSystem=strict", "ProtectHome=read-only",
               "ReadWritePaths={{ lease_netlog_textfile }}\n", "CapabilityBoundingSet=\n", "MemoryMax="):
    check(needle in unit, f"the service lost {needle.strip()}")
defaults = (ROLE / "defaults" / "main.yml").read_text()
page = (ROOT / "ansible/docs/reference/variables.md").read_text()
section = page.split("## Lease connection records")[1].split("\n## ")[0]
names = re.findall(r"^(lease_netlog_\w+):", defaults, re.M)
rows = re.findall(r"^\| `(lease_netlog_\w+)` \|", section, re.M)
check(sorted(names) == sorted(rows) and names, f"defaults {names} and variables.md {rows} differ")
for path in ("ansible/README.md", "ansible/docs/reference/playbooks.md"):
    check("`lease-netlog.yml`" in (ROOT / path).read_text(), f"{path} does not list lease-netlog.yml")
play = (ROOT / "ansible/playbooks/lease-netlog.yml").read_text()
check("hosts: bastions" in play and "- lease_netlog" in play, "the playbook does not run the role on the bastions")
check("lease-netlog" not in (ROOT / "ansible/playbooks/site.yml").read_text(), "site.yml imports it, the docs say it does not")
check(c.METRIC in (ROOT / "monitoring/docs/reference/metrics.md").read_text(), "metrics.md does not list the metric")
setup = (ROOT / "proxmox/lease-netlog-setup.sh").read_text()
check("SyslogIdentifier=lease-netlog\n" in setup and "-t lease-netlog " in (ROLE / "files/lease-netlog-collector.py").read_text(),
      "the recorder and the collector use different journal names")

if errors:
    print("\n".join("FAIL " + e for e in errors))
    sys.exit(1)
print("ok: lease_netlog")
