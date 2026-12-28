#!/usr/local/bin/python3
"""What the leased VMs sent and received, per destination, as log lines.

The firewall's filter log says that a leased VM opened a connection. This adds how
much data went each way and, when it can be known, the site name. It reads two files
the firewall already writes:

  * /var/log/flowd.log, the NetFlow records (addresses, ports, bytes, packets);
  * /var/log/suricata/eve.json, for the TLS and QUIC server names and the HTTP host
    names Suricata saw on the two lease interfaces.

Run by cron every minute as root (configd action "leaseflows run"). Each run reads only
what was appended since the last one and writes JSON lines to syslog as the program
"leaseflow", which the remote syslog destination forwards to Loki (job="leaseflow"):

  {"t":"flow", ...}  one per VM, peer, protocol, port and name: up and down are bytes,
                     up is what the VM sent; side says whose port it is (vm or peer)
  {"t":"site", ...}  one per VM, name and peer: connections that named that site
  {"t":"run", ...}   always the last line, also when no lease had traffic. It is the
                     heartbeat the alert rule reads, so a run that fails does not write it,
                     and a run whose sources went quiet writes {"t":"stale", ...} instead

NetFlow reports a connection when it ends, or every 30 minutes while it lasts, so a long
download appears late and in pieces. Names come from the first packets of a connection
and are matched to its flow by addresses and ports. A name is what the client claimed.
Content is never read.

Only traffic between a leased VM and an address outside the inside segments is counted
once. Traffic between two captured segments is exported by both interfaces and would
count twice; the firewall blocks it for leases.

Environment overrides (tests; leave unset on the firewall):
  LEASEFLOWS_DIR          state directory             (default /var/db/leaseflows)
  LEASEFLOWS_NETFLOW_DIR  OPNsense netflow scripts    (default /usr/local/opnsense/scripts/netflow)
  LEASEFLOWS_FLOWD_LOG    flowd log                   (default /var/log/flowd.log)
  LEASEFLOWS_EVE_LOG      Suricata EVE log            (default /var/log/suricata/eve.json)
  LEASEFLOWS_STDOUT       when set, print the lines instead of logging them, keep no state
                          and read the last 256 KiB of both files
"""
import fcntl
import ipaddress
import json
import os
import re
import struct
import sys
import syslog
import tempfile
import time

STATE_DIR = os.environ.get("LEASEFLOWS_DIR", "/var/db/leaseflows")
NETFLOW_DIR = os.environ.get("LEASEFLOWS_NETFLOW_DIR", "/usr/local/opnsense/scripts/netflow")
FLOWD_LOG = os.environ.get("LEASEFLOWS_FLOWD_LOG", "/var/log/flowd.log")
EVE_LOG = os.environ.get("LEASEFLOWS_EVE_LOG", "/var/log/suricata/eve.json")
STDOUT = bool(os.environ.get("LEASEFLOWS_STDOUT"))
PREVIEW_BYTES = 256 * 1024

# LEASE (one VM per person) and SHARE (VMs that several people use in turns).
LEASE_NETS = (ipaddress.ip_network("10.10.90.0/24"), ipaddress.ip_network("10.10.100.0/24"))
LEASE_GATEWAYS = (ipaddress.ip_address("10.10.90.1"), ipaddress.ip_address("10.10.100.1"))  # the firewall itself, not a VM
LEASE_IFACES = ("vtnet5", "vtnet6")
# Most that is read from each file in one run; the rest waits for the next run.
MAX_READ = 24 * 1024 * 1024
# Lines per run and kind, largest first. What is left over is summed into one line per VM.
MAX_LINES = 400
# Names remembered for connections whose flow record has not arrived yet.
MAX_NAMES = 10000
NAME_TTL = 6 * 3600
# Both files collect every inside segment, so one that has not grown for this long has lost its
# writer (flowd, the NetFlow export or Suricata) and the leases would look idle.
STALE_AFTER = 1800
PROTO = {1: "icmp", 6: "tcp", 17: "udp"}


def is_lease(addr):
    try:
        address = ipaddress.ip_address(addr)
    except ValueError:
        return False
    return address not in LEASE_GATEWAYS and any(address in net for net in LEASE_NETS)


def clean_name(value):
    """A host name fit for a log line: the client chose it, so only host name characters pass."""
    if not isinstance(value, str):
        return ""
    return re.sub(r"[^a-z0-9._:-]", "_", value.strip().rstrip(".").lower())[:200]


# --- reading only what is new -----------------------------------------------------------------
def rotated_copy(path, inode):
    """The file that used to be `path`: newsyslog and flowd_aggregate rename it beside itself."""
    folder, base = os.path.split(path)
    for name in os.listdir(folder):
        if name.startswith(base + "."):
            full = os.path.join(folder, name)
            try:
                if os.stat(full).st_ino == inode:
                    return full
            except OSError:
                pass
    return None


def read_from(path, offset, usable):
    """(bytes, new offset) of the whole records in `path` after `offset`, MAX_READ at most."""
    with open(path, "rb") as fh:
        fh.seek(offset)
        data = fh.read(MAX_READ)
    size = usable(data)
    return data[:size], offset + size


def read_new(path, position, usable):
    """New whole records of a growing, rotated file, as (list of byte strings, new position).

    `position` is [inode, offset], or None on the first run, which starts at the end: history
    is not replayed. `usable` returns how many bytes of a buffer are whole records.
    """
    now = os.stat(path)
    if position is None:
        return [], [now.st_ino, now.st_size]
    inode, offset = position
    chunks = []
    if inode != now.st_ino:
        old = rotated_copy(path, inode)
        if old:
            data, reached = read_from(old, offset, usable)
            chunks.append(data)
            if len(data) >= MAX_READ // 2:  # more may be left in it: stay with this file
                return chunks, [inode, reached]
        offset = 0
    elif offset > now.st_size:  # truncated in place
        offset = 0
    data, offset = read_from(path, offset, usable)
    chunks.append(data)
    return chunks, [now.st_ino, offset]


def whole_lines(data):
    return data.rfind(b"\n") + 1


def whole_flows(data):
    """flowd records: an 8 byte header whose second byte is the length of the rest in words."""
    at = 0
    while at + 8 <= len(data):
        _version, words, _reserved, _fields = struct.unpack_from("!BBHI", data, at)
        if at + 8 + words * 4 > len(data):
            break
        at += 8 + words * 4
    return at


# --- names ------------------------------------------------------------------------------------
def names_in(chunk):
    """(vm, vm port, peer, peer port, name, how it was seen) for each named lease connection."""
    for line in chunk.splitlines():
        if not any(iface.encode() in line for iface in LEASE_IFACES):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("in_iface") not in LEASE_IFACES:
            continue
        kind = event.get("event_type")
        key = {"tls": "sni", "quic": "sni", "http": "hostname"}.get(kind)
        if key is None or not isinstance(event.get(kind), dict):
            continue
        name = clean_name(event[kind].get(key))
        src, dst = event.get("src_ip"), event.get("dest_ip")
        sport, dport = event.get("src_port"), event.get("dest_port")
        if not name or not isinstance(sport, int) or not isinstance(dport, int):
            continue
        # The side that sent the packet is not always the client, so look at the address.
        if is_lease(src):
            yield src, sport, dst, dport, name, kind
        elif is_lease(dst):
            yield dst, dport, src, sport, name, kind


# --- flows ------------------------------------------------------------------------------------
def flow_records(chunk):
    """Records of one buffer, through OPNsense's own parser, which only reads files."""
    if NETFLOW_DIR not in sys.path:
        sys.path.insert(0, NETFLOW_DIR)
    from lib.flowparser import FlowParser  # noqa: E402
    with tempfile.NamedTemporaryFile(dir=STATE_DIR if not STDOUT else None, prefix="tail.") as fh:
        fh.write(chunk)
        fh.flush()
        yield from FlowParser(fh.name)


def add_flow(flows, rec, names):
    src, dst = rec["src_addr"], rec["dst_addr"]
    sport, dport = rec.get("src_port", 0), rec.get("dst_port", 0)
    if is_lease(src):
        vm, vport, peer, pport, way = src, sport, dst, dport, 0
    elif is_lease(dst):
        vm, vport, peer, pport, way = dst, dport, src, sport, 1
    else:
        return
    proto = rec.get("protocol", 0)
    if proto not in (6, 17):
        port, side = 0, "peer"
    elif pport <= vport:  # the lower port is the service
        port, side = pport, "peer"
    else:
        port, side = vport, "vm"
    known = names.get(f"{vm}|{vport}|{peer}|{pport}")
    key = (vm, peer, PROTO.get(proto, str(proto)), port, side, known[0] if known else "")
    entry = flows.setdefault(key, [0, 0, 0, 0, 0])
    entry[way] += rec["octets"]
    entry[2 + way] += rec["packets"]
    entry[4] += 1


def flow_lines(flows):
    ordered = sorted(flows.items(), key=lambda kv: -(kv[1][0] + kv[1][1]))
    rest = {}
    for (vm, _peer, _proto, _port, _side, _name), entry in ordered[MAX_LINES:]:
        total = rest.setdefault((vm, "other", "other", 0, "peer", ""), [0, 0, 0, 0, 0])
        for i, value in enumerate(entry):
            total[i] += value
    for (vm, peer, proto, port, side, name), e in ordered[:MAX_LINES] + list(rest.items()):
        yield {"t": "flow", "vm": vm, "peer": peer, "proto": proto, "port": port, "side": side, "name": name,
               "up": e[0], "down": e[1], "up_pkts": e[2], "down_pkts": e[3], "records": e[4]}


def site_lines(sites):
    ordered = sorted(sites.items(), key=lambda kv: -kv[1])
    for (vm, name, peer, port, via), count in ordered[:MAX_LINES]:
        yield {"t": "site", "vm": vm, "name": name, "peer": peer, "port": port, "via": via, "n": count}


# --- one run ----------------------------------------------------------------------------------
def load_state(path):
    try:
        with open(path) as fh:
            state = json.load(fh)
        if state["version"] == 1:
            return state
    except FileNotFoundError:
        pass
    except (ValueError, OSError, KeyError, TypeError) as exc:
        print(f"leaseflows: state unreadable, starting at the end of the logs: {exc}", file=sys.stderr)
    return {"version": 1, "flowd": None, "eve": None, "names": {}}


def save_state(path, state):
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(state, fh)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def emit(lines):
    if STDOUT:
        for line in lines:
            print(json.dumps(line, separators=(",", ":")))
        return
    syslog.openlog("leaseflow")
    for line in lines:
        syslog.syslog(syslog.LOG_NOTICE, json.dumps(line, separators=(",", ":")))


def preview_position(path):
    """For LEASEFLOWS_STDOUT: near the end of the log, on a record boundary."""
    size = os.stat(path).st_size
    start = max(0, size - PREVIEW_BYTES)
    if start and path == FLOWD_LOG:  # records cannot be found backwards: walk from the front
        with open(path, "rb") as fh:
            start = whole_flows(fh.read(start))
    return [os.stat(path).st_ino, start]


def run():
    now = int(time.time())
    state_path = os.path.join(STATE_DIR, "state.json")
    if STDOUT:
        state = {"version": 1, "flowd": preview_position(FLOWD_LOG), "eve": preview_position(EVE_LOG), "names": {}}
    else:
        state = load_state(state_path)

    # Names first, so a connection that began and ended since the last run finds its own.
    names, sites = state["names"], {}
    chunks, state["eve"] = read_new(EVE_LOG, state["eve"], whole_lines)
    for chunk in chunks:
        for vm, vport, peer, pport, name, via in names_in(chunk):
            names[f"{vm}|{vport}|{peer}|{pport}"] = [name, now]
            site = (vm, name, peer, pport, via)
            sites[site] = sites.get(site, 0) + 1

    flows, records = {}, 0
    chunks, state["flowd"] = read_new(FLOWD_LOG, state["flowd"], whole_flows)
    for chunk in chunks:
        for rec in flow_records(chunk):
            records += 1
            add_flow(flows, rec, names)

    fresh = [(k, v) for k, v in names.items() if v[1] > now - NAME_TTL]
    state["names"] = dict(sorted(fresh, key=lambda kv: kv[1][1])[-MAX_NAMES:])

    lines = list(flow_lines(flows)) + list(site_lines(sites))
    ages = {f"{name}_age": max(0, now - int(os.stat(path).st_mtime))
            for name, path in (("flowd", FLOWD_LOG), ("eve", EVE_LOG))}
    lines.append({"t": "stale" if max(ages.values()) > STALE_AFTER else "run", **ages, "records": records, "flows": len(flows), "sites": len(sites),
                  "flows_cut": max(0, len(flows) - MAX_LINES), "sites_cut": max(0, len(sites) - MAX_LINES)})
    # State before lines: a crash between the two loses a minute instead of counting it twice.
    if not STDOUT:
        save_state(state_path, state)
    emit(lines)


def main():
    if STDOUT:
        run()
        return 0
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    with open(os.path.join(STATE_DIR, "lock"), "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("leaseflows: another run is still going", file=sys.stderr)
            return 0
        run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
