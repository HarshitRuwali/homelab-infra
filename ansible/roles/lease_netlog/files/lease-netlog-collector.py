#!/usr/bin/env python3
"""Fetch the connection records of leased VMs and write them to this host's journal.

A leased VM runs the recorder of proxmox/lease-netlog-setup.sh, which prints one line per
network connection opened or closed. The VM cannot reach the homelab, so this side fetches:
once a minute it logs in over SSH, reads the recorder's new journal lines and prints one JSON
line per VM address, peer, protocol and port:

  {"t":"conn","guest":...,"dir":"in|out|fwd","net":"tailnet|private|internet","vm":...,
   "peer":...,"proto":...,"port":...,"opened":n,"closed":n,"up":bytes,"down":bytes}

dir is who opened the connection (fwd: traffic the VM passed on, for example for its
containers). up is what the VM sent. Bytes are known when a connection closes. port is the
port that was connected to. A line {"t":"state",...} is printed when a VM starts or stops
answering; a VM that is switched off is normal.

EVERYTHING THE VM SENDS IS UNTRUSTED: its user has root there. Output is capped in size and
time, only complete conntrack lines are parsed, and only parsed addresses and numbers are
printed again. Its user can also stop or fake the records; the last successful fetch is a
metric, so silence raises an alert, and the firewall keeps its own records.

    lease-netlog-collector.py CONFIG.json           run until stopped
    lease-netlog-collector.py CONFIG.json --once    one round
"""
import ipaddress
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time

MAX_LINES = 40000             # recorder lines per VM and round; the rest waits for the next
MAX_BYTES = 24 * 1024 * 1024  # of output per VM and round
MAX_SECONDS = 45              # per VM and round
MAX_RECORDS = 300             # JSON lines per VM and round, largest first; the rest is summed
METRIC = "fleet_lease_netlog_last_success_timestamp_seconds"

CURSOR = re.compile(r"[A-Za-z0-9=;]{1,300}")
EVENT = re.compile(r"\s*\[(NEW|DESTROY)\]\s+([a-z0-9]{1,12})\s")
FIELD = re.compile(r"\b(src|dst|sport|dport|packets|bytes)=([0-9a-fA-F.:]{1,45})(?=\s|$)")
TAILNET = [ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48")]


def parse_event(line):
    """(kind, proto, src, dst, port, bytes sent by src, bytes sent by dst), or None."""
    head = EVENT.match(line)
    if not head:
        return None
    # Each field appears twice: first the direction of the opener, then the replies.
    fields = {}
    for name, value in FIELD.findall(line):
        fields.setdefault(name, []).append(value)
    try:
        src = ipaddress.ip_address(fields["src"][0])
        dst = ipaddress.ip_address(fields["dst"][0])
        port = int(fields.get("dport", ["0"])[0])
        sent, replied = ([int(v) for v in fields.get("bytes", [])] + [0, 0])[:2]
    except (KeyError, ValueError):
        return None
    if port > 65535 or max(sent, replied) >= 1 << 63:
        return None
    return head.group(1), head.group(2), src, dst, port, sent, replied


def network_of(address):
    if any(address.version == net.version and address in net for net in TAILNET):
        return "tailnet"
    return "internet" if address.is_global and not address.is_multicast else "private"


def summarise(lines, target, ignored):
    """The JSON records for one VM and round."""
    own = {ipaddress.ip_address(a) for a in target["addresses"]}
    groups = {}
    for line in lines:
        event = parse_event(line)
        if event is None:
            continue
        kind, proto, src, dst, port, sent, replied = event
        if src in own or dst not in own:
            way, vm, peer, up, down = ("out" if src in own else "fwd"), src, dst, sent, replied
        else:
            way, vm, peer, up, down = "in", dst, src, replied, sent
        if way == "in" and proto == "tcp" and port == 22 and peer in ignored:
            continue  # this collector's own logins
        entry = groups.setdefault((way, network_of(peer), str(vm), str(peer), proto, port), [0, 0, 0, 0])
        entry[0 if kind == "NEW" else 1] += 1
        entry[2] += up
        entry[3] += down
    ordered = sorted(groups.items(), key=lambda kv: (-(kv[1][2] + kv[1][3]), -kv[1][0]))
    rest = {}
    for (way, net, vm, _peer, _proto, _port), entry in ordered[MAX_RECORDS:]:
        total = rest.setdefault((way, net, vm, "other", "other", 0), [0, 0, 0, 0])
        for i, value in enumerate(entry):
            total[i] += value
    names = ("dir", "net", "vm", "peer", "proto", "port")
    return [{"t": "conn", "guest": target["guest"], **dict(zip(names, key)),
             "opened": e[0], "closed": e[1], "up": e[2], "down": e[3]}
            for key, e in ordered[:MAX_RECORDS] + list(rest.items())]


def fetch(target, cursor):
    """(exit code or None when stopped, output) of one read of the recorder's journal."""
    since = f"--after-cursor={shlex.quote(cursor)}" if cursor else "--since=-10min"
    remote = ("systemctl is-active lease-netlog.service && "
              f"journalctl -q -t lease-netlog -o cat --show-cursor -n +{MAX_LINES} {since}")
    command = ["ssh", "-T", "-a", "-x", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
               "-o", "ClearAllForwardings=yes", "-o", "StrictHostKeyChecking=yes", "-o", "UpdateHostKeys=no",
               "-o", "ControlMaster=no", "-o", "ControlPath=none", "-o", "LogLevel=ERROR",
               target["ssh_host"], remote]
    # stderr goes into the same capped pipe: a VM can flood that as well
    proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    timer = threading.Timer(MAX_SECONDS, proc.kill)
    timer.start()
    try:
        output = proc.stdout.read(MAX_BYTES + 1)
        if len(output) > MAX_BYTES:
            proc.kill()
            return None, ""
        code = proc.wait()
    finally:
        timer.cancel()
        proc.stdout.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    return (None if code < 0 else code), output.decode("utf-8", "replace")


def read_target(target, seen, ignored):
    """One VM, one round: (state word, records). Updates seen["cursor"] and seen["last_success"]."""
    code, output = fetch(target, seen.get("cursor"))
    lines = output.splitlines()
    if code == 255:
        return "unreachable", []
    if code is None:
        return "too much output or too slow", []
    if not lines or lines[0].strip() != "active":
        return "recorder not running", []
    if code != 0:
        # The journal was cleared, so the position means nothing any more.
        seen["cursor"] = None
        return "journal not readable", []
    lines = lines[1:]
    if lines and lines[-1].startswith("-- cursor: "):
        cursor = lines.pop()[len("-- cursor: "):].strip()
        if not CURSOR.fullmatch(cursor):
            return "bad cursor", []
        seen["cursor"] = cursor
    elif lines:
        return "bad output", []
    seen["last_success"] = int(time.time())
    return "recording", summarise(lines, target, ignored)


def write_metrics(path, targets, state):
    text = (f"# HELP {METRIC} When the connection records of a leased VM were last fetched; 0 is never.\n"
            f"# TYPE {METRIC} gauge\n")
    for target in targets:
        text += f'{METRIC}{{guest="{target["guest"]}"}} {state.get(target["guest"], {}).get("last_success", 0)}\n'
    # The directory belongs to root and the file to this user, so it is rewritten in place;
    # one small write, never emptied first.
    fd = os.open(path, os.O_WRONLY)
    try:
        os.write(fd, text.encode())
        os.ftruncate(fd, len(text.encode()))
    finally:
        os.close(fd)


def save_state(path, state):
    with open(path + ".tmp", "w") as fh:
        json.dump(state, fh)
    os.replace(path + ".tmp", path)


def say(record):
    print(json.dumps(record, separators=(",", ":")), flush=True)


def round_of(config, state):
    ignored = {ipaddress.ip_address(a) for a in config["ignore_ssh_from"]}
    for target in config["targets"]:
        seen = state.setdefault(target["guest"], {})
        word, records = read_target(target, seen, ignored)
        if word != seen.get("word"):
            say({"t": "state", "guest": target["guest"], "state": word})
            seen["word"] = word
        for record in records:
            say(record)
    save_state(config["state_file"], state)
    write_metrics(config["textfile"], config["targets"], state)


def main(argv):
    with open(argv[1]) as fh:
        config = json.load(fh)
    try:
        with open(config["state_file"]) as fh:
            state = json.load(fh)
    except (FileNotFoundError, ValueError):
        state = {}
    while True:
        started = time.monotonic()
        round_of(config, state)
        if "--once" in argv[2:]:
            return 0
        time.sleep(max(5, config["interval"] - (time.monotonic() - started)))


if __name__ == "__main__":
    sys.exit(main(sys.argv))
