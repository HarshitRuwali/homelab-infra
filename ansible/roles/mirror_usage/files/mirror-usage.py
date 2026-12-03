#!/usr/bin/env python3
"""Count home internet usage per device from a switch port mirror.

The home router mirrors the switch uplink port (ingress and egress) onto a
port cabled to this host's spare NIC. On that NIC every frame between a LAN
device and the router is seen once: UPLOAD frames have the router as
destination MAC, DOWNLOAD frames have it as source MAC. The device is the
other MAC. Frames between two LAN devices stay inside the switch and are not
mirrored.

Per frame (ethernet, up to two 802.1Q/802.1ad tags, IPv4 or IPv6):

  * the router MAC is the destination: upload; the source: download;
  * only INTERNET traffic is counted: the remote address must be public (IPv4
    outside 0/8, 10/8, 100.64/10, 127/8, 169.254/16, 172.16/12, 192.168/16,
    multicast and above, and outside --local-cidr; IPv6 in 2000::/3);
  * bytes are IP bytes (IPv4 total length, or 40 + IPv6 payload length), read
    from the header, so a frame is never copied whole;
  * private remotes behind the router (inter-VLAN routing, traffic to the
    router itself) are counted in one total, mirror_usage_routed_private_bytes_total.

Device names come from --name MAC=NAME, else the DHCP hostname (option 12, or
option 81, first label) learned passively from DHCP requests, else empty.

Outputs:
  * Prometheus textfile metrics to --textfile (tmp file and rename) every
    --textfile-every seconds;
  * logfmt journal lines, the first word being the event: start, new_device,
    hostname, stats (hourly), error;
  * the ledger --data-dir/usage.db (SQLite, WAL): hourly rows per device
    (hour = start of the IST hour, unix seconds), a devices table and an
    events table. Deltas are flushed every --flush-every seconds.
  * The exported counters are the COMMITTED ones: what the ledger holds as of
    the last good flush (up to --flush-every behind live traffic). A restart,
    clean or not, seeds from the ledger, so an exported counter never drops
    after an unclean exit. Traffic of the last seconds before a crash is lost,
    never double counted. If the ledger cannot be opened or read at start the
    process logs an error line and exits 1 instead of exporting unseeded counters.

The socket is promiscuous only while this process runs (a packet-socket
membership, not a persistent interface flag). SIGTERM and SIGINT only set a
flag; the receive loop (1 s socket timeout) then flushes the ledger, writes a
last textfile and exits 0. Periodic work is scheduled on the monotonic clock;
the wall clock is used for hour buckets and timestamps only.

Memory is bounded: only devices seen within --stale-days are kept, idle ones
are evicted (their totals stay in the ledger and are re-read when the MAC
returns), and the device, hostname and event tables have fixed caps.

  mirror-usage.py --interface nic0 --router-mac 30:de:4b:fa:f0:d9 --site home \\
      --textfile /var/lib/node_exporter/textfile_collector/mirror-usage.prom
  mirror-usage.py --data-dir DIR --report devices [--days N]
  mirror-usage.py --data-dir DIR --report hour [--days N]
  mirror-usage.py --data-dir DIR --report day [--days N]
  mirror-usage.py --data-dir DIR --report month [--days N]
"""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import os
import re
import signal
import socket
import sqlite3
import struct
import sys
import time
from collections import deque

IST_OFFSET = 19800  # Asia/Kolkata, UTC+5:30, no daylight saving
IST = dt.timezone(dt.timedelta(seconds=IST_OFFSET), "IST")

DEFAULT_LOCAL_CIDRS = ["10.10.0.0/24", "192.168.0.0/16", "10.10.1.0/24", "10.10.2.0/24"]
FRAME_BUF = 2048          # whole frame, so a DHCP request can be parsed
RCVBUF = 32 * 1024 * 1024
ACTIVE_WINDOW = 600.0     # a device is "active" when seen this recently
MAX_DEVICES = 4096        # devices held in memory; further new MACs count as kind device_cap
MAX_HOSTNAMES = 4096      # learned DHCP hostnames; the oldest is dropped
MAX_EVENTS = 5000         # events waiting for a ledger write; the oldest is dropped
TICK_EVERY = 1.0          # seconds between periodic checks (monotonic)
EVICT_EVERY = 600.0       # seconds between evictions of idle devices (monotonic)
ERROR_EVERY = 600.0
PUB_CACHE_MAX = 65536
BCAST = b"\xff" * 6

SOL_PACKET = getattr(socket, "SOL_PACKET", 263)
PACKET_ADD_MEMBERSHIP = 1
PACKET_MR_PROMISC = 1
PACKET_STATISTICS = 6
PACKET_IGNORE_OUTGOING = 23
PACKET_OUTGOING = 4
SO_RCVBUFFORCE = 33
ETH_P_ALL = 0x0003

MAC_RE = re.compile(r"^([0-9a-f]{2}:){5}[0-9a-f]{2}$")
HOST_BAD = re.compile(r"[^A-Za-z0-9._-]")


# ------------------------------------------------------------ small tools ---

STOP = [False]


def _stop(signum, frame):
    """Signal handler: only sets a flag. The receive loop sees it within one
    socket timeout and shuts down in order; nothing is raised here, so a signal
    can never interrupt a ledger commit halfway."""
    STOP[0] = True


def _esc(v) -> str:
    return str(v).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _labels(**kv) -> str:
    return "{" + ",".join(f'{k}="{_esc(v)}"' for k, v in kv.items()) + "}"


def _logfmt(event: str, **kv) -> str:
    def q(v):
        v = str(v).replace('"', "'")
        return f'"{v}"' if (not v or any(c in v for c in ' "=')) else v
    return event + " " + " ".join(f"{k}={q(v)}" for k, v in kv.items())


def _print_line(line: str) -> None:
    print(line, flush=True)


def hour_start(epoch: float) -> int:
    """Start of the IST hour holding epoch (the boundary is at :30 UTC)."""
    return (int(epoch) + IST_OFFSET) // 3600 * 3600 - IST_OFFSET


def parse_mac(text: str) -> bytes:
    t = text.strip().lower()
    if not MAC_RE.match(t):
        raise ValueError(f"not a MAC address: {text!r}")
    return bytes.fromhex(t.replace(":", ""))


def mac_str(mac: bytes) -> str:
    return mac.hex(":")


def parse_ip4(text: str) -> int:
    parts = text.split(".")
    if len(parts) != 4 or not all(p.isdigit() and int(p) <= 255 for p in parts):
        raise ValueError(f"not an IPv4 address: {text!r}")
    ip = 0
    for p in parts:
        ip = ip << 8 | int(p)
    return ip


def parse_cidr(text: str):
    """(network int, mask int) of an IPv4 CIDR."""
    net, _, bits = text.partition("/")
    if not bits.isdigit() or not 0 <= int(bits) <= 32:
        raise ValueError(f"not an IPv4 CIDR: {text!r}")
    mask = (0xFFFFFFFF << (32 - int(bits))) & 0xFFFFFFFF
    return parse_ip4(net) & mask, mask


def ip4_str(ip: int) -> str:
    return f"{ip >> 24}.{ip >> 16 & 255}.{ip >> 8 & 255}.{ip & 255}"


def sanitise_hostname(raw) -> str:
    """Letters, digits, dot, underscore and dash; anything else becomes a dash;
    at most 63 characters; empty when nothing is left."""
    if isinstance(raw, (bytes, bytearray)):
        raw = bytes(raw).decode("ascii", "replace")
    s = HOST_BAD.sub("-", raw.replace("\x00", "")).strip("-._")
    return s[:63].strip("-._")


def parse_dhcp_request(buf, start: int, n: int):
    """(client MAC bytes, hostname or "") from a BOOTP/DHCP request whose BOOTP
    header begins at buf[start]; None when it is not a request or too short.
    Option 12 wins over option 81 (client FQDN: flags, rcode1, rcode2, name,
    ASCII or, with the E flag, wire-encoded labels; the first label is kept)."""
    if n < start + 240 or buf[start] != 1:
        return None
    if bytes(buf[start + 236:start + 240]) != b"\x63\x82\x53\x63":
        return None
    if buf[start + 1] != 1 or buf[start + 2] != 6:
        return None
    mac = bytes(buf[start + 28:start + 34])
    i, host, fqdn = start + 240, "", ""
    while i < n:
        code = buf[i]
        if code == 255:
            break
        if code == 0:
            i += 1
            continue
        if i + 1 >= n:
            break
        ln = buf[i + 1]
        data = bytes(buf[i + 2:min(i + 2 + ln, n)])  # never past what was received
        i += 2 + ln
        if code == 12 and not host:
            host = sanitise_hostname(data)
        elif code == 81 and not fqdn and len(data) > 3:
            flags, name = data[0], data[3:]
            if flags & 0x04:  # E flag: wire-encoded labels
                first = name[1:1 + name[0]] if name and name[0] < len(name) else b""
            else:
                first = name.split(b".")[0]
            fqdn = sanitise_hostname(first)
    return mac, host or fqdn


# --------------------------------------------------------------- capture ---

class Capture:
    """All counting state. process() is the hot path: one call per frame."""

    def __init__(self, site, router_macs, local_cidrs=None, names=None, stale_days=7.0,
                 interface="", log=_print_line, clock=time.time, ledger=None):
        self.site = site
        self.routers = frozenset(router_macs)
        self.local = [parse_cidr(c) for c in (local_cidrs if local_cidrs is not None else DEFAULT_LOCAL_CIDRS)]
        self.names = dict(names or {})        # MAC bytes -> name
        self.stale = stale_days * 86400.0
        self.interface = interface
        self.log = log
        self.clock = clock
        self.ledger = ledger                   # read for the totals of a MAC that is not in memory
        self.devs: dict = {}                   # MAC bytes -> [dl_b, ul_b, dl_p, ul_p, ip int, last_seen]
        self.hostnames: dict = {}              # MAC bytes -> DHCP hostname
        self.first_seen: dict = {}
        self.base: dict = {}                   # MAC bytes -> counters at the last good flush
        self.pub: dict = {}                    # IPv4 int -> 2 public, 1 private, 0 other
        self.new_macs: list = []
        self.dirty: set = set()                # MACs whose devices row needs a write
        self.events: deque = deque(maxlen=MAX_EVENTS)  # (ts, event, mac text, detail)
        self.counted = self.lan = self.other = self.non_ip = self.device_cap = 0
        self.routed_bytes = 0
        self.kernel_drops = 0
        self.last_frame = 0.0
        self.start_time = clock()
        self.ledger_ok = 1
        self.last_flush = self.start_time
        self.last_stats = self.start_time
        self._last_error = 0.0

    # ------------------------------------------------------- hot path ---
    def _v4class(self, ip: int) -> int:
        for net, mask in self.local:
            if ip & mask == net:
                return 1
        a = ip >> 24
        if a == 10 or ip >> 20 == 0xAC1 or ip >> 16 == 0xC0A8:
            return 1
        if a == 0 or a == 127 or a >= 224 or ip >> 22 == 0x191 or ip >> 16 == 0xA9FE:
            return 0
        return 2

    def _new(self, mac: bytes, now: float):
        """A device that is not in memory: new, evicted or unseeded. Its totals
        are read from the ledger first, so its counter continues and never
        restarts at 0. None when the frame cannot be counted (device cap, or the
        ledger cannot be read)."""
        if len(self.devs) >= MAX_DEVICES:
            self.device_cap += 1
            return None
        tot, row = None, None
        if self.ledger is not None:
            try:
                tot, row = self.ledger.totals(mac), self.ledger.device(mac)
            except (sqlite3.Error, OSError) as e:
                self.ledger_ok = 0
                self._error(now, op="reseed", error=e)
                self.other += 1
                return None
        dev = [*(tot or (0, 0, 0, 0)), 0, now]
        self.devs[mac] = dev
        if tot is not None:
            self.base[mac] = tuple(tot)  # committed already
        else:
            self.new_macs.append(mac)
            self.dirty.add(mac)
        self.first_seen[mac] = row[2] if row and row[2] else now
        if row and row[1] and mac not in self.hostnames:
            self._put_hostname(mac, row[1])
        return dev

    def _put_hostname(self, mac: bytes, host: str) -> None:
        if mac not in self.hostnames and len(self.hostnames) >= MAX_HOSTNAMES:
            del self.hostnames[next(iter(self.hostnames))]
        self.hostnames[mac] = host

    def evict(self, now: float) -> int:
        """Drop devices idle longer than stale_days from memory. Only a device
        whose counters are all committed goes; its totals stay in the ledger."""
        cutoff = now - self.stale
        gone = 0
        for mac in [m for m, d in self.devs.items() if d[5] < cutoff]:
            d = self.devs[mac]
            if mac in self.dirty or self.base.get(mac) != (d[0], d[1], d[2], d[3]):
                continue
            del self.devs[mac]
            self.base.pop(mac, None)
            self.first_seen.pop(mac, None)
            gone += 1
        return gone

    def process(self, buf, n: int, now: float) -> None:
        """Classify and count one frame held in buf[:n]."""
        if n < 14:
            self.other += 1
            return
        dst, src, et = struct.unpack_from(">6s6sH", buf, 0)
        routers = self.routers
        if src in routers:
            if dst in routers or dst[0] & 1:
                self.other += 1
                return
            mac, i = dst, 0          # download
        elif dst in routers:
            if src[0] & 1:
                self.other += 1
                return
            mac, i = src, 1          # upload
        else:
            self.other += 1
            if dst == BCAST:
                self._dhcp_broadcast(buf, n)
            return
        off = 14
        if et == 0x8100 or et == 0x88A8:
            if n < 18:
                self.non_ip += 1
                return
            et = (buf[16] << 8) | buf[17]
            off = 18
            if et == 0x8100 or et == 0x88A8:
                if n < 22:
                    self.non_ip += 1
                    return
                et = (buf[20] << 8) | buf[21]
                off = 22
        if et == 0x0800:
            if n < off + 20:
                self.non_ip += 1
                return
            vihl, _tos, tl, _id, _fr, _ttl, proto, _ck, sip, dip = struct.unpack_from(">BBHHHBBHII", buf, off)
            if vihl >> 4 != 4:
                self.non_ip += 1
                return
            if i:
                lip, rip = sip, dip
                if proto == 17:
                    self._dhcp_unicast(buf, n, off + (vihl & 15) * 4)
            else:
                lip, rip = dip, sip
            cls = self.pub.get(rip)
            if cls is None:
                if len(self.pub) >= PUB_CACHE_MAX:
                    self.pub.clear()
                cls = self.pub[rip] = self._v4class(rip)
            if cls != 2:
                self.lan += 1
                if cls == 1:
                    self.routed_bytes += tl
                return
        elif et == 0x86DD:
            if n < off + 40:
                self.non_ip += 1
                return
            tl = 40 + ((buf[off + 4] << 8) | buf[off + 5])
            lip = 0
            if (buf[off + 8 + 16 * i] & 0xE0) != 0x20:   # remote: source of a download, destination of an upload
                self.lan += 1
                return
        else:
            self.non_ip += 1
            return
        dev = self.devs.get(mac)
        if dev is None:
            dev = self._new(mac, now)
            if dev is None:
                return
        dev[i] += tl
        dev[i + 2] += 1
        if lip:
            dev[4] = lip
        dev[5] = now
        self.counted += 1

    # ----------------------------------------------------------- DHCP ---
    def _dhcp_broadcast(self, buf, n: int) -> None:
        """A client broadcast (DISCOVER, first REQUEST): not router-addressed."""
        et, off = (buf[12] << 8) | buf[13], 14
        while (et == 0x8100 or et == 0x88A8) and off < 22 and n >= off + 4:
            et = (buf[off + 2] << 8) | buf[off + 3]
            off += 4
        if et != 0x0800 or n < off + 20 or buf[off + 9] != 17:
            return
        self._dhcp_unicast(buf, n, off + (buf[off] & 15) * 4)

    def _dhcp_unicast(self, buf, n: int, udp: int) -> None:
        """buf[udp:] is a UDP header; learn a hostname when it is a DHCP request."""
        if n < udp + 8 or ((buf[udp] << 8) | buf[udp + 1]) != 68 or ((buf[udp + 2] << 8) | buf[udp + 3]) != 67:
            return
        got = parse_dhcp_request(buf, udp + 8, n)
        if got and got[1]:
            self.note_hostname(got[0], got[1])

    def note_hostname(self, mac: bytes, host: str) -> None:
        if self.hostnames.get(mac) != host:
            self._put_hostname(mac, host)
            self.dirty.add(mac)
            self.events.append((self.clock(), "hostname", mac_str(mac), host))
            self.log(_logfmt("hostname", site=self.site, mac=mac_str(mac), hostname=host))

    # ---------------------------------------------------------- state ---
    def name_of(self, mac: bytes) -> str:
        return self.names.get(mac) or self.hostnames.get(mac) or ""

    def seed(self, usage: dict, devices: list) -> None:
        """usage: MAC text -> [dl_b, ul_b, dl_p, ul_p]; devices: ledger rows
        (mac, ip, hostname, name, first_seen, last_seen)."""
        for mt, v in usage.items():
            mac = parse_mac(mt)
            self.devs[mac] = [v[0], v[1], v[2], v[3], 0, 0.0]
            self.base[mac] = tuple(v)
        for mt, ip, host, _name, first, last in devices:
            try:
                mac = parse_mac(mt)
            except ValueError:
                continue
            dev = self.devs.setdefault(mac, [0, 0, 0, 0, 0, 0.0])
            self.base.setdefault(mac, (0, 0, 0, 0))
            if ip:
                try:
                    dev[4] = parse_ip4(ip)
                except ValueError:
                    pass
            dev[5] = last or 0.0
            self.first_seen[mac] = first or last or 0.0
            if host:
                self._put_hostname(mac, host)

    def _error(self, now: float, **kv) -> None:
        if now - self._last_error >= ERROR_EVERY:
            self._last_error = now
            self.log(_logfmt("error", site=self.site, **kv))

    def drain_new(self, now: float) -> None:
        """Log and record the devices first seen since the last call."""
        for mac in self.new_macs:
            dev = self.devs[mac]
            ip = ip4_str(dev[4]) if dev[4] else ""
            self.events.append((now, "new_device", mac_str(mac), ip))
            self.log(_logfmt("new_device", site=self.site, mac=mac_str(mac), ip=ip, hostname=self.hostnames.get(mac, "")))
        self.new_macs = []

    def flush(self, ledger, now: float) -> bool:
        """Write the deltas since the last good flush into the IST hour of the
        previous flush. On an error nothing is lost: the base only moves on success."""
        self.drain_new(now)
        bucket = hour_start(self.last_flush)
        rows, drows, newbase = [], [], {}
        for mac, d in self.devs.items():
            cur = (d[0], d[1], d[2], d[3])
            b = self.base.get(mac, (0, 0, 0, 0))
            if cur != b:
                ip = ip4_str(d[4]) if d[4] else ""
                rows.append((bucket, mac_str(mac), ip, cur[0] - b[0], cur[1] - b[1], cur[2] - b[2], cur[3] - b[3]))
                newbase[mac] = cur
                self.dirty.add(mac)
        for mac in self.dirty:
            d = self.devs.get(mac)
            if d is None:
                continue
            drows.append((mac_str(mac), ip4_str(d[4]) if d[4] else "", self.hostnames.get(mac, ""), self.names.get(mac, ""),
                          self.first_seen.get(mac, now), d[5] or now))
        events = list(self.events)
        self.last_flush = now
        if ledger is None:
            self.ledger_ok = 0
            return False
        try:
            ledger.write(rows, drows, events)
        except (sqlite3.Error, OSError) as e:
            self.ledger_ok = 0
            self._error(now, op="flush", error=e)
            return False
        self.base.update(newbase)
        self.dirty.clear()
        self.events.clear()
        self.ledger_ok = 1
        return True

    def active_devices(self, now: float) -> int:
        return sum(1 for d in self.devs.values() if now - d[5] <= ACTIVE_WINDOW)

    def render(self, now: float, link_speed: int = -1) -> str:
        out: dict = {k: [] for k in HELP}
        s = self.site

        def add(metric, value, **labels):
            out[metric].append(f"{metric}{_labels(site=s, **labels)} {value}")

        # Only committed values: what the ledger holds. A device never flushed has none yet.
        for mac in sorted(self.base):
            d, b = self.devs.get(mac), self.base[mac]
            if d is None or now - d[5] > self.stale or not any(b):
                continue
            lab = dict(mac=mac_str(mac), ip=ip4_str(d[4]) if d[4] else "", name=self.name_of(mac))
            add("mirror_usage_bytes_total", b[0], **lab, direction="download")
            add("mirror_usage_bytes_total", b[1], **lab, direction="upload")
            add("mirror_usage_packets_total", b[2], **lab, direction="download")
            add("mirror_usage_packets_total", b[3], **lab, direction="upload")
        for kind, v in (("counted", self.counted), ("lan", self.lan), ("other", self.other), ("non_ip", self.non_ip),
                        ("device_cap", self.device_cap)):
            add("mirror_usage_frames_total", v, kind=kind)
        add("mirror_usage_routed_private_bytes_total", self.routed_bytes)
        add("mirror_usage_kernel_drops_total", self.kernel_drops)
        add("mirror_usage_link_speed_mbps", link_speed, interface=self.interface)
        add("mirror_usage_last_frame_timestamp_seconds", f"{self.last_frame:.3f}")
        add("mirror_usage_devices", self.active_devices(now))
        add("mirror_usage_ledger_ok", self.ledger_ok)
        add("mirror_usage_start_time_seconds", f"{self.start_time:.3f}")
        add("mirror_usage_timestamp_seconds", f"{now:.3f}")
        lines = []
        for metric, rows in out.items():
            if rows:
                typ, text = HELP[metric]
                lines += [f"# HELP {metric} {text}", f"# TYPE {metric} {typ}"] + rows
        return "\n".join(lines) + "\n"

    def stats_line(self) -> str:
        down = sum(d[0] for d in self.devs.values())
        up = sum(d[1] for d in self.devs.values())
        return _logfmt("stats", site=self.site, counted=self.counted, lan=self.lan, other=self.other, non_ip=self.non_ip, device_cap=self.device_cap,
                       routed_private_bytes=self.routed_bytes, kernel_drops=self.kernel_drops, devices=len(self.devs),
                       download_bytes=down, upload_bytes=up, ledger_ok=self.ledger_ok)


HELP = {
    "mirror_usage_bytes_total": ("counter", "Internet IP bytes per device and direction (download is router to device), from the port mirror. Committed values: they follow the ledger (up to the flush interval behind live traffic) and a restart seeds from it, so an unclean exit does not lower them."),
    "mirror_usage_packets_total": ("counter", "Internet packets per device and direction (wire packets, GRO off), from the port mirror; committed values like mirror_usage_bytes_total."),
    "mirror_usage_frames_total": ("counter", "Frames seen since the process started, by kind: counted, lan (router frames whose remote is not public), other (not to or from the router), non_ip, device_cap (a new device dropped because the in-memory device table was full)."),
    "mirror_usage_routed_private_bytes_total": ("counter", "IP bytes between a device and a private address through the router (inter-VLAN, and traffic to the router itself); not per device."),
    "mirror_usage_kernel_drops_total": ("counter", "Frames the kernel dropped from the capture socket since the process started; a non-zero rate means usage is undercounted."),
    "mirror_usage_link_speed_mbps": ("gauge", "Negotiated speed of the mirror interface in Mb/s, -1 when unknown. Below 1000 the mirror drops frames."),
    "mirror_usage_last_frame_timestamp_seconds": ("gauge", "Unix time of the last frame received on the mirror, 0 if none yet."),
    "mirror_usage_devices": ("gauge", "Devices with a counted frame in the last 10 minutes."),
    "mirror_usage_ledger_ok": ("gauge", "1 if the last ledger write succeeded, 0 if it failed or there is no ledger."),
    "mirror_usage_start_time_seconds": ("gauge", "Unix time the process started."),
    "mirror_usage_timestamp_seconds": ("gauge", "Unix time this file was written."),
}


def write_atomic(path: str, text: str) -> None:
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w") as f:
        f.write(text)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


# ----------------------------------------------------------------- ledger ---

SCHEMA = """
CREATE TABLE IF NOT EXISTS usage (
    hour INTEGER NOT NULL,            -- start of the IST hour, unix seconds
    mac TEXT NOT NULL,
    ip TEXT NOT NULL DEFAULT '',
    download_bytes INTEGER NOT NULL DEFAULT 0,
    upload_bytes INTEGER NOT NULL DEFAULT 0,
    download_packets INTEGER NOT NULL DEFAULT 0,
    upload_packets INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (hour, mac)
);
CREATE TABLE IF NOT EXISTS devices (
    mac TEXT PRIMARY KEY, ip TEXT, hostname TEXT, name TEXT,
    first_seen REAL, last_seen REAL
);
CREATE TABLE IF NOT EXISTS events (ts REAL, event TEXT, mac TEXT, detail TEXT);
"""


class Ledger:
    def __init__(self, data_dir: str):
        os.makedirs(data_dir, exist_ok=True)
        self.db = sqlite3.connect(os.path.join(data_dir, "usage.db"), timeout=5.0)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)

    def seed(self, since=None):
        """(usage by MAC, device rows) for the devices seen at or after `since`
        (unix seconds); every device when since is None."""
        if since is None:
            usage_sql = "SELECT mac, SUM(download_bytes), SUM(upload_bytes), SUM(download_packets), SUM(upload_packets) FROM usage GROUP BY mac"
            dev_sql, args = "SELECT mac, ip, hostname, name, first_seen, last_seen FROM devices", ()
        else:
            usage_sql = ("SELECT mac, SUM(download_bytes), SUM(upload_bytes), SUM(download_packets), SUM(upload_packets) FROM usage "
                         "WHERE mac IN (SELECT mac FROM devices WHERE last_seen >= ?) GROUP BY mac")
            dev_sql, args = "SELECT mac, ip, hostname, name, first_seen, last_seen FROM devices WHERE last_seen >= ?", (since,)
        usage = {r[0]: list(r[1:]) for r in self.db.execute(usage_sql, args)}
        return usage, self.db.execute(dev_sql, args).fetchall()

    def totals(self, mac: bytes):
        """(download_bytes, upload_bytes, download_packets, upload_packets) summed over the ledger, or None."""
        row = self.db.execute(
            "SELECT SUM(download_bytes), SUM(upload_bytes), SUM(download_packets), SUM(upload_packets), count(*) FROM usage WHERE mac = ?",
            (mac_str(mac),)).fetchone()
        return tuple(row[:4]) if row[4] else None

    def device(self, mac: bytes):
        return self.db.execute("SELECT ip, hostname, first_seen FROM devices WHERE mac = ?", (mac_str(mac),)).fetchone()

    def write(self, rows, drows, events) -> None:
        with self.db:
            self.db.executemany(
                "INSERT INTO usage(hour, mac, ip, download_bytes, upload_bytes, download_packets, upload_packets) "
                "VALUES (?,?,?,?,?,?,?) ON CONFLICT(hour, mac) DO UPDATE SET "
                "ip=CASE WHEN excluded.ip != '' THEN excluded.ip ELSE ip END, "
                "download_bytes=download_bytes+excluded.download_bytes, upload_bytes=upload_bytes+excluded.upload_bytes, "
                "download_packets=download_packets+excluded.download_packets, upload_packets=upload_packets+excluded.upload_packets",
                rows)
            self.db.executemany(
                "INSERT INTO devices(mac, ip, hostname, name, first_seen, last_seen) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(mac) DO UPDATE SET ip=CASE WHEN excluded.ip != '' THEN excluded.ip ELSE ip END, "
                "hostname=CASE WHEN excluded.hostname != '' THEN excluded.hostname ELSE hostname END, "
                "name=excluded.name, last_seen=excluded.last_seen", drows)
            self.db.executemany("INSERT INTO events(ts, event, mac, detail) VALUES (?,?,?,?)", events)

    def close(self) -> None:
        try:
            self.db.close()
        except sqlite3.Error:
            pass


# ---------------------------------------------------------------- reports ---

def human(b) -> str:
    b = float(b)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(b) < 1000 or unit == "TB":
            return f"{b:.0f} {unit}" if unit == "B" else f"{b:.2f} {unit}"
        b /= 1000


def _table(header, rows) -> str:
    cells = [header] + rows
    widths = [max(len(str(r[i])) for r in cells) for i in range(len(header))]
    return "\n".join("  ".join(str(c).ljust(w) for c, w in zip(r, widths)).rstrip() for r in cells) + "\n"


def _open_ro(data_dir: str):
    path = os.path.join(data_dir, "usage.db")
    if not os.path.exists(path):
        raise FileNotFoundError(f"no ledger at {path}")
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def _ist(ts: float, fmt: str) -> str:
    return dt.datetime.fromtimestamp(ts, IST).strftime(fmt)


def report(data_dir: str, kind: str, days: int, now: float) -> str:
    db = _open_ro(data_dir)
    try:
        since = now - days * 86400
        if kind == "devices":
            info = {r[0]: r[1:] for r in db.execute("SELECT mac, ip, hostname, name, last_seen FROM devices")}
            rows = []
            for mac, ip, d, u in db.execute(
                    "SELECT mac, MAX(ip), SUM(download_bytes), SUM(upload_bytes) FROM usage WHERE hour >= ? GROUP BY mac",
                    (hour_start(since),)):
                dip, host, name, last = info.get(mac, ("", "", "", None))
                rows.append((d + u, [name or host or "-", host or "-", dip or ip or "-", mac, human(d), human(u), human(d + u),
                                     _ist(last, "%Y-%m-%d %H:%M") if last else "-"]))
            if not rows:
                return f"no usage in the last {days} days\n"
            rows.sort(key=lambda r: -r[0])
            return _table(["name", "hostname", "ip", "mac", "download", "upload", "total", "last_seen_ist"], [r[1] for r in rows])
        fmt = {"hour": "%Y-%m-%d %H:00", "day": "%Y-%m-%d", "month": "%Y-%m"}[kind]
        agg: dict = {}
        for hour, mac, d, u in db.execute("SELECT hour, mac, download_bytes, upload_bytes FROM usage WHERE hour >= ? ORDER BY hour",
                                          (hour_start(since),)):
            a = agg.setdefault(_ist(hour, fmt), [0, 0, set()])
            a[0] += d
            a[1] += u
            a[2].add(mac)
        if not agg:
            return f"no usage in the last {days} days\n"
        return _table([kind + " (IST)", "download", "upload", "total", "devices"],
                      [[k, human(v[0]), human(v[1]), human(v[0] + v[1]), len(v[2])] for k, v in sorted(agg.items())])
    finally:
        db.close()


# ------------------------------------------------------------------- main ---

def link_speed(interface: str) -> int:
    try:
        with open(f"/sys/class/net/{interface}/speed") as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return -1


def open_socket(interface: str, rcvbuf: int = RCVBUF):
    """(socket, ignore_outgoing). Promiscuous through a packet membership.
    Created with protocol 0 and bound with ETH_P_ALL, so no frame from another
    interface is queued before the bind."""
    s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, 0)
    s.bind((interface, ETH_P_ALL))
    s.setsockopt(SOL_PACKET, PACKET_ADD_MEMBERSHIP,
                 struct.pack("iHH8s", socket.if_nametoindex(interface), PACKET_MR_PROMISC, 0, b""))
    for opt in (SO_RCVBUFFORCE, socket.SO_RCVBUF):
        try:
            s.setsockopt(socket.SOL_SOCKET, opt, rcvbuf)
            break
        except OSError:
            continue
    try:
        s.setsockopt(SOL_PACKET, PACKET_IGNORE_OUTGOING, 1)
        ignore = True
    except OSError:
        ignore = False
    s.settimeout(1.0)
    return s, ignore


def kernel_drops(s) -> int:
    try:
        _packets, drops = struct.unpack("II", s.getsockopt(SOL_PACKET, PACKET_STATISTICS, 8))
        return drops
    except (OSError, struct.error):
        return 0


def lock_data_dir(data_dir: str):
    os.makedirs(data_dir, exist_ok=True)
    f = open(os.path.join(data_dir, "mirror-usage.lock"), "a")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def run(args, names, routers) -> int:
    try:
        lock = lock_data_dir(args.data_dir)
    except OSError as e:
        _print_line(_logfmt("error", site=args.site, op="lock", error=e))
        return 1
    if lock is None:
        _print_line(_logfmt("error", site=args.site, error="another mirror-usage holds the lock"))
        return 1
    # Without a readable ledger there is nothing to seed the counters from, and
    # exporting unseeded ones would make Prometheus count lifetime totals as new
    # usage: stop here and let systemd retry.
    try:
        ledger = Ledger(args.data_dir)
        cap = Capture(args.site, routers, args.local_cidr or DEFAULT_LOCAL_CIDRS, names, args.stale_days, args.interface, ledger=ledger)
        cap.seed(*ledger.seed(time.time() - args.stale_days * 86400))
    except (sqlite3.Error, OSError) as e:
        _print_line(_logfmt("error", site=args.site, op="open", error=e))
        return 1
    try:
        sock, ignore = open_socket(args.interface, args.rcvbuf)
    except OSError as e:
        _print_line(_logfmt("error", site=args.site, op="open_socket", interface=args.interface, error=e))
        return 1
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    _print_line(_logfmt("start", site=args.site, interface=args.interface, routers=",".join(mac_str(m) for m in routers),
                        devices=len(cap.devs), rcvbuf_requested=args.rcvbuf, rcvbuf=sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF),
                        link_mbps=link_speed(args.interface), ledger="ok"))

    buf = bytearray(FRAME_BUF)
    recv_into = sock.recv_into
    recvfrom_into = sock.recvfrom_into
    process = cap.process
    clock = time.time          # buckets and timestamps
    mono = time.monotonic      # every schedule below
    m0 = mono()
    next_tick = 0.0
    next_text = 0.0
    next_flush = m0 + args.flush_every
    next_evict = m0 + EVICT_EVERY
    next_stats = m0 + 3600.0

    def tick(now: float, m: float) -> None:
        nonlocal next_text, next_flush, next_evict, next_stats
        cap.kernel_drops += kernel_drops(sock)
        if m >= next_flush or hour_start(now) != hour_start(cap.last_flush):
            next_flush = m + args.flush_every
            cap.flush(ledger, now)
        if m >= next_text:
            next_text = m + args.textfile_every
            cap.drain_new(now)
            try:
                write_atomic(args.textfile, cap.render(now, link_speed(args.interface)))
            except OSError as e:
                cap._error(now, op="textfile", error=e)
        if m >= next_evict:
            next_evict = m + EVICT_EVERY
            cap.evict(now)
        if m >= next_stats:
            next_stats = m + 3600.0
            cap.log(cap.stats_line())

    while not STOP[0]:
        try:
            if ignore:
                n = recv_into(buf)
            else:
                n, addr = recvfrom_into(buf)
                if addr[2] == PACKET_OUTGOING:
                    n = 0
        except TimeoutError:
            n = 0
        except OSError as e:  # link flap: report it and keep going
            cap._error(clock(), op="recv", error=e)
            time.sleep(1.0)
            n = 0
        now = clock()
        if n:
            cap.last_frame = now
            try:
                process(buf, n, now)
            except (struct.error, IndexError, ValueError):
                cap.other += 1
        m = mono()
        if m >= next_tick:
            next_tick = m + TICK_EVERY
            tick(now, m)
    # Shut down in order. A signal now only sets the flag again.
    now = clock()
    cap.kernel_drops += kernel_drops(sock)
    cap.flush(ledger, now)
    try:
        write_atomic(args.textfile, cap.render(now, link_speed(args.interface)))
    except OSError as e:
        cap.log(_logfmt("error", site=args.site, op="textfile", error=e))
    cap.log(cap.stats_line())
    ledger.close()
    sock.close()
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--interface", default="nic0", help="the mirror interface")
    p.add_argument("--router-mac", action="append", default=[], metavar="MAC", help="router MAC, repeatable; required when capturing")
    p.add_argument("--local-cidr", action="append", default=[], metavar="CIDR",
                   help="IPv4 range that is LAN, never internet, repeatable; default " + " ".join(DEFAULT_LOCAL_CIDRS))
    p.add_argument("--name", action="append", default=[], metavar="MAC=NAME", help="device name, repeatable")
    p.add_argument("--site", default="home", help="value of the site label")
    p.add_argument("--textfile", default="", help="metrics file for the textfile collector; required when capturing")
    p.add_argument("--textfile-every", type=float, default=15.0, help="seconds between metrics writes")
    p.add_argument("--flush-every", type=float, default=60.0, help="seconds between ledger flushes")
    p.add_argument("--rcvbuf", type=int, default=RCVBUF, help="requested socket receive buffer in bytes (the kernel caps it at net.core.rmem_max)")
    p.add_argument("--stale-days", type=float, default=7.0, help="devices unseen this long leave the metrics (never the ledger)")
    p.add_argument("--data-dir", default="/var/lib/mirror-usage", help="holds the ledger usage.db")
    p.add_argument("--report", choices=["devices", "hour", "day", "month"], help="print a report from the ledger and exit")
    p.add_argument("--days", type=int, default=None, help="report: how many days back (default: hour 1, devices and day 30, month 365)")
    args = p.parse_args(argv)

    if args.report:
        days = args.days or {"hour": 1, "devices": 30, "day": 30, "month": 365}[args.report]
        try:
            sys.stdout.write(report(args.data_dir, args.report, days, time.time()))
        except (FileNotFoundError, sqlite3.Error) as e:
            print(f"cannot read the ledger: {e}", file=sys.stderr)
            return 1
        return 0

    try:
        routers = [parse_mac(m) for m in args.router_mac]
        for c in args.local_cidr:
            parse_cidr(c)
        names = {}
        for spec in args.name:
            mac, sep, name = spec.partition("=")
            if not sep or not name.strip() or "\n" in name:
                raise ValueError(f"--name wants MAC=NAME, got {spec!r}")
            names[parse_mac(mac)] = name.strip()
    except ValueError as e:
        p.error(str(e))
    if not routers:
        p.error("--router-mac is required when capturing")
    if not args.textfile:
        p.error("--textfile is required when capturing")
    return run(args, names, routers)


if __name__ == "__main__":
    sys.exit(main())
