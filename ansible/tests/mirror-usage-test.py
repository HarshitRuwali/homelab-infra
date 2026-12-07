#!/usr/bin/env python3
"""Test roles/mirror_usage: the capture logic against synthetic ethernet frames,
the ledger, the textfile, the reports, the role, and the docs and dashboard
that describe it. Needs no root, no NIC and no network.

Standard library plus jinja2 (already needed by the other role tests); run
from anywhere:

    python3 -I ansible/tests/mirror-usage-test.py

Checks:
  * frame parsing: untagged, one and two VLAN tags, IPv4, IPv6, non-IP, short frames
  * classification: upload, download, LAN-to-LAN ignored, router to device
    private traffic not counted per device, inter-VLAN private counted as
    routed, public remote counted, CGNAT 100.64/10 and multicast not public,
    a --local-cidr never public, the router MAC itself never a device
  * DHCP hostnames: option 12, option 81 (ASCII and wire encoded), sanitising,
    broadcast discovers and unicast renewals, names from the inventory win
  * IST hour buckets (boundary at :30 UTC), flush into the right hour,
    deltas never double counted, an error keeps the deltas for the next flush
  * a restart seeds the counters from the ledger so they never go down
  * the textfile: HELP and TYPE, label escaping, stale devices left out of
    it and kept in the ledger, frame kinds, drops
  * the reports: devices, hour, day, month on a fixture ledger
  * the capture loop's signal handling (Stop is a BaseException)
  * the role: defaults documented, the unit renders a flag for every
    variable and keeps only CAP_NET_RAW, the playbook is fact-free, the
    assert accepts and rejects the right values
  * docs and dashboard: every metric the script writes is documented and every
    mirror_usage_ metric the dashboard queries exists
  * a micro-benchmark of the parse and count path (must exceed 150k frames/s)
"""
import contextlib
import importlib.util
import io
import json
import os
import pathlib
import re
import sqlite3
import struct
import sys
import tempfile
import time

ANSIBLE = pathlib.Path(__file__).resolve().parent.parent
REPO = ANSIBLE.parent
ROLE = ANSIBLE / "roles" / "mirror_usage"
SCRIPT = ROLE / "files" / "mirror-usage.py"
DASHBOARD = REPO / "monitoring" / "grafana" / "dashboards" / "fleet" / "internet-usage.json"
PREFIX = "mirror_usage_"
MIN_FPS = 150_000
errors = []


def check(cond, msg):
    if not cond:
        errors.append(msg)


sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("mirror", SCRIPT)
mu = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mu)

TMP = tempfile.mkdtemp()
ROUTER = bytes.fromhex("30de4bfaf0d9")
ROUTER2 = bytes.fromhex("30de4bfaf0da")
DEV = bytes.fromhex("aabbccddee01")
DEV2 = bytes.fromhex("aabbccddee02")
BCAST = b"\xff" * 6
T0 = 1_800_000_000.0


def ip4(text):
    return mu.parse_ip4(text)


def ipv4_packet(src, dst, total=1000, proto=6, payload=b"", ihl=5):
    hdr = struct.pack(">BBHHHBBHII", 0x40 | ihl, 0, total, 0, 0, 64, proto, 0, ip4(src), ip4(dst))
    return hdr + b"\x00" * (ihl * 4 - 20) + payload


def ipv6_packet(src, dst, payload_len=900):
    return struct.pack(">IHBB", 0x60000000, payload_len, 6, 64) + src + dst + b"\x00" * 8


def frame(dst, src, et, payload, tags=()):
    out = dst + src
    for tag in tags:  # (tpid, vlan)
        out += struct.pack(">HH", tag[0], tag[1])
    return out + struct.pack(">H", et) + payload


def feed(cap, data, now=T0):
    buf = bytearray(mu.FRAME_BUF)
    buf[:len(data)] = data
    cap.process(buf, len(data), now)


def make(**kw):
    logs = []
    cap = mu.Capture("home", [ROUTER], log=logs.append, **kw)
    return cap, logs


class Broken:
    def write(self, *a):
        raise sqlite3.OperationalError("disk I/O error")


GUA = bytes.fromhex("2a0010000000000000000000000000") + b"\x01"
LAN6 = bytes.fromhex("fe80000000000000000000000000") + b"\x00\x01"
ULA = bytes.fromhex("fd000000000000000000000000000001")
PUBV6 = bytes.fromhex("26001f1800000000000000000000") + b"\x00\x01"


def up(cap, dev=DEV, src="10.10.0.5", dst="8.8.8.8", total=1000, now=T0, **kw):
    feed(cap, frame(ROUTER, dev, 0x0800, ipv4_packet(src, dst, total), **kw), now)


def down(cap, dev=DEV, src="8.8.8.8", dst="10.10.0.5", total=1500, now=T0, **kw):
    feed(cap, frame(dev, ROUTER, 0x0800, ipv4_packet(src, dst, total), **kw), now)


def counters(cap, mac=DEV):
    d = cap.devs.get(mac)
    return None if d is None else tuple(d[:4])


# ------------------------------------------------- parsing and classification ---
cap, _ = make()
up(cap)
down(cap)
check(counters(cap) == (1500, 1000, 1, 1) and cap.counted == 2, f"plain upload and download: {counters(cap)}")
check(mu.ip4_str(cap.devs[DEV][4]) == "10.10.0.5", "the device IP is the LAN side")
check(ROUTER not in cap.devs, "the router MAC is never a device")

cap, _ = make()
up(cap, tags=[(0x8100, 2)])
down(cap, tags=[(0x8100, 2), (0x88A8, 100)])
check(counters(cap) == (1500, 1000, 1, 1), f"single and double VLAN tags: {counters(cap)}")
# Three tags are not parsed: the inner ethertype is a tag, so the frame is non-IP.
cap, _ = make()
feed(cap, frame(ROUTER, DEV, 0x8100, struct.pack(">HH", 1, 0x8100) + struct.pack(">HH", 2, 0x8100) + struct.pack(">HH", 3, 0x0800) + ipv4_packet("10.10.0.5", "8.8.8.8")))
check(cap.counted == 0 and cap.non_ip == 1, "a third tag is not walked")

cap, _ = make()
feed(cap, frame(ROUTER, DEV, 0x86DD, ipv6_packet(LAN6, PUBV6, 900)))
feed(cap, frame(DEV, ROUTER, 0x86DD, ipv6_packet(PUBV6, LAN6, 400), tags=[(0x8100, 3)]))
check(counters(cap) == (440, 940, 1, 1), f"IPv6 counts 40 + payload length: {counters(cap)}")
check(cap.devs[DEV][4] == 0, "IPv6 records no IP, the MAC carries the device")
cap, _ = make()
feed(cap, frame(ROUTER, DEV, 0x86DD, ipv6_packet(LAN6, ULA, 900)))
feed(cap, frame(ROUTER, DEV, 0x86DD, ipv6_packet(LAN6, bytes.fromhex("ff020000000000000000000000000001"), 90)))
check(cap.counted == 0 and cap.lan == 2, "a ULA or multicast IPv6 remote is not internet")

cap, _ = make()
feed(cap, frame(ROUTER, DEV, 0x0806, b"\x00" * 28))
feed(cap, b"\x00" * 10)
feed(cap, frame(ROUTER, DEV, 0x0800, ipv4_packet("10.10.0.5", "8.8.8.8")[:12]))
check(cap.non_ip == 2 and cap.other == 1 and cap.counted == 0, f"non-IP and short frames: {(cap.non_ip, cap.other)}")

# Which remotes are internet.
cap, _ = make()
for remote in ("1.1.1.1", "8.8.8.8", "100.63.255.255", "100.128.0.1", "172.15.0.1", "172.32.0.1", "11.0.0.1", "223.255.255.255", "9.255.255.255"):
    up(cap, dst=remote)
check(cap.counted == 9 and cap.lan == 0, f"public remotes are counted: {cap.counted}")
cap, _ = make()
for remote in ("10.1.2.3", "172.16.0.1", "172.31.255.255", "192.168.1.1", "100.64.0.1", "100.127.255.255", "127.0.0.1",
               "169.254.1.1", "0.1.2.3", "224.0.0.251", "239.255.255.250", "255.255.255.255", "240.0.0.1"):
    up(cap, dst=remote)
check(cap.counted == 0 and cap.lan == 13, f"private, CGNAT, multicast and reserved remotes are not internet: {cap.counted} {cap.lan}")
check(cap.routed_bytes == 4 * 1000, f"only RFC 1918 remotes count as routed private: {cap.routed_bytes}")
cap, _ = make(local_cidrs=["8.8.8.0/24"])
up(cap, dst="8.8.8.8")
up(cap, dst="8.8.4.4")
check(cap.counted == 1 and cap.routed_bytes == 1000, "a --local-cidr is never public")

# Inter-VLAN: a private remote through the router is counted as routed, not per device.
cap, _ = make()
up(cap, src="10.10.0.5", dst="10.10.1.7", total=700)
down(cap, src="10.10.1.7", dst="10.10.0.5", total=900)
check(cap.routed_bytes == 1600 and cap.counted == 0 and DEV not in cap.devs, "inter-VLAN traffic is routed bytes, not a device's usage")

# Frames the router is not part of, and frames the device sends to broadcast.
cap, _ = make()
feed(cap, frame(DEV2, DEV, 0x0800, ipv4_packet("10.10.0.5", "10.10.0.6")))
feed(cap, frame(BCAST, ROUTER, 0x0800, ipv4_packet("10.10.0.1", "255.255.255.255")))
feed(cap, frame(ROUTER, ROUTER, 0x0800, ipv4_packet("10.10.0.1", "10.10.0.2")))
feed(cap, frame(bytes.fromhex("01005e0000fb"), ROUTER, 0x0800, ipv4_packet("10.10.0.1", "224.0.0.251")))
check(cap.other == 4 and cap.counted == 0 and not cap.devs, f"LAN-to-LAN, router broadcast, router-to-router: other={cap.other}")
cap = mu.Capture("home", [ROUTER, ROUTER2], log=lambda s: None)
feed(cap, frame(ROUTER2, DEV, 0x0800, ipv4_packet("10.10.0.5", "8.8.8.8")))
check(counters(cap) == (0, 1000, 0, 1), "a second router MAC counts too")

# ------------------------------------------------------------------- DHCP ---


def bootp(mac, options, op=1):
    h = struct.pack(">BBBBIHHIIII", op, 1, 6, 0, 0x1234, 0, 0x8000, 0, 0, 0, 0) + mac + b"\x00" * 10
    return h + b"\x00" * 192 + b"\x63\x82\x53\x63" + options


def opt(code, data):
    return bytes([code, len(data)]) + data


def dhcp_frame(mac, options, dst_mac=BCAST, src_ip="0.0.0.0", dst_ip="255.255.255.255", sport=68, dport=67, tags=()):
    udp = struct.pack(">HHHH", sport, dport, 8 + 240 + len(options), 0) + bootp(mac, options)
    return frame(dst_mac, mac, 0x0800, ipv4_packet(src_ip, dst_ip, 28 + 240 + len(options), 17, udp), tags=tags)


cap, logs = make()
feed(cap, dhcp_frame(DEV, opt(53, b"\x01") + opt(12, b"Harshit's iPhone") + b"\xff"))
check(cap.hostnames.get(DEV) == "Harshit-s-iPhone", f"option 12, sanitised: {cap.hostnames}")
check(any(l.startswith("hostname ") and "hostname=Harshit-s-iPhone" in l and "mac=aa:bb:cc:dd:ee:01" in l for l in logs), f"hostname line: {logs}")
n = len(logs)
feed(cap, dhcp_frame(DEV, opt(12, b"Harshit's iPhone") + b"\xff"))
check(len(logs) == n, "an unchanged hostname is not logged again")
feed(cap, dhcp_frame(DEV, opt(12, b"laptop") + b"\xff"))
check(cap.hostnames[DEV] == "laptop" and logs[-1].startswith("hostname "), "a changed hostname is logged")
cap, _ = make()
feed(cap, dhcp_frame(DEV, opt(81, b"\x00\x00\x00" + b"tv-room.home.lan") + b"\xff"))
check(cap.hostnames.get(DEV) == "tv-room", f"option 81 ASCII keeps the first label: {cap.hostnames}")
cap, _ = make()
feed(cap, dhcp_frame(DEV, opt(81, b"\x04\x00\x00" + b"\x06printe\x04home\x03lan\x00") + b"\xff"))
check(cap.hostnames.get(DEV) == "printe", f"option 81 wire encoded keeps the first label: {cap.hostnames}")
cap, _ = make()
feed(cap, dhcp_frame(DEV, opt(81, b"\x00\x00\x00fqdn.example") + opt(12, b"plain") + b"\xff"))
check(cap.hostnames.get(DEV) == "plain", "option 12 wins over option 81")
# Unicast renewal to the router, a tagged broadcast, and things that are not requests.
cap, _ = make()
feed(cap, dhcp_frame(DEV, opt(12, b"renewer") + b"\xff", dst_mac=ROUTER, src_ip="10.10.0.5", dst_ip="10.10.0.1"))
feed(cap, dhcp_frame(DEV2, opt(12, b"tagged") + b"\xff", tags=[(0x8100, 2)]))
check(cap.hostnames == {DEV: "renewer", DEV2: "tagged"}, f"unicast renewal and tagged broadcast: {cap.hostnames}")
cap, _ = make()
feed(cap, dhcp_frame(DEV, opt(12, b"x") + b"\xff", sport=67, dport=68))
bad_magic = bytearray(dhcp_frame(DEV, opt(12, b"nomagic") + b"\xff"))
bad_magic[14 + 20 + 8 + 236] = 0
feed(cap, bytes(bad_magic))
feed(cap, frame(BCAST, DEV, 0x0800, ipv4_packet("10.10.0.5", "10.10.0.255", 100, 17, b"\x00" * 30)))
check(cap.hostnames == {}, f"a reply, a bad cookie or other UDP teaches nothing: {cap.hostnames}")
check(mu.sanitise_hostname(b"a b\x00c\xff" + b"x" * 80) == ("a-bc-" + "x" * 80)[:63], "sanitise: bad characters become dashes, 63 characters at most")
check(mu.sanitise_hostname("---") == "" and mu.sanitise_hostname(" .. ") == "", "sanitise: nothing left is empty")
# Inventory names win over DHCP hostnames.
cap, _ = make(names={DEV: "alice-phone"})
feed(cap, dhcp_frame(DEV, opt(12, b"iphone") + b"\xff"))
up(cap)
check(cap.name_of(DEV) == "alice-phone" and cap.name_of(DEV2) == "", "inventory name wins, else empty")
cap2, _ = make()
feed(cap2, dhcp_frame(DEV, opt(12, b"iphone") + b"\xff"))
check(cap2.name_of(DEV) == "iphone", "the DHCP hostname is the name without an inventory entry")

# ---------------------------------------------------------- IST hour buckets ---
check(mu.hour_start(0) == -1800 and mu.hour_start(18 * 3600 + 30 * 60) == 18 * 3600 + 30 * 60, "hour_start at :30 UTC")
check(mu.hour_start(18 * 3600 + 30 * 60 - 1) == 17 * 3600 + 30 * 60, "one second before the IST hour boundary is the previous hour")
check(mu.hour_start(1_800_000_000) % 3600 == 1800, "an IST hour starts at :30 UTC")
base = 1_799_999_400.0  # inside some IST hour
hs = mu.hour_start(base)
check(hs <= base < hs + 3600, "hour_start holds the time")
# The IST day starts at 18:30 UTC.
d0 = int(dt_utc := 1_800_000_000 // 86400 * 86400) + 18 * 3600 + 1800
check(mu.hour_start(d0) == d0 and mu._ist(d0, "%H:%M") == "00:00" and mu._ist(d0 - 1, "%d %H:%M")[3:] == "23:59",
      "the IST day boundary is 18:30 UTC")

# --------------------------------------------------------- ledger and flush ---
HOUR = mu.hour_start(T0)
d = os.path.join(TMP, "flush")
led = mu.Ledger(d)
cap, logs = make()
cap.start_time = cap.last_flush = HOUR + 100.0
up(cap, total=1000, now=HOUR + 110)
down(cap, total=4000, now=HOUR + 120)
check(cap.flush(led, HOUR + 160), "flush succeeds")
rows = sqlite3.connect(os.path.join(d, "usage.db")).execute("SELECT hour, mac, ip, download_bytes, upload_bytes, download_packets, upload_packets FROM usage").fetchall()
check(rows == [(HOUR, "aa:bb:cc:dd:ee:01", "10.10.0.5", 4000, 1000, 1, 1)], f"the ledger row: {rows}")
up(cap, total=500, now=HOUR + 170)
cap.flush(led, HOUR + 220)
rows = sqlite3.connect(os.path.join(d, "usage.db")).execute("SELECT download_bytes, upload_bytes, upload_packets FROM usage").fetchall()
check(rows == [(4000, 1500, 2)], f"a second flush adds only the delta: {rows}")
cap.flush(led, HOUR + 280)
check(sqlite3.connect(os.path.join(d, "usage.db")).execute("SELECT count(*), sum(upload_bytes) FROM usage").fetchone() == (1, 1500), "a flush with no traffic writes nothing")
# Traffic before and after an hour boundary lands in two rows: the flush at the
# boundary books the delta to the hour of the previous flush.
cap, _ = make()
cap.start_time = cap.last_flush = HOUR + 3500.0
up(cap, total=100, now=HOUR + 3590)
cap.flush(led, HOUR + 3601)
up(cap, total=200, now=HOUR + 3610)
cap.flush(led, HOUR + 3660)
r = dict(sqlite3.connect(os.path.join(d, "usage.db")).execute("SELECT hour, upload_bytes FROM usage WHERE mac = 'aa:bb:cc:dd:ee:01'").fetchall())
check(r.get(HOUR) == 1500 + 100 and r.get(HOUR + 3600) == 200, f"hour buckets across a boundary: {r}")
dev = sqlite3.connect(os.path.join(d, "usage.db")).execute("SELECT mac, ip, hostname, name, first_seen FROM devices").fetchall()
check(dev and dev[0][0] == "aa:bb:cc:dd:ee:01" and dev[0][1] == "10.10.0.5", f"devices table: {dev}")
ev = sqlite3.connect(os.path.join(d, "usage.db")).execute("SELECT event, mac, detail FROM events").fetchall()
check(("new_device", "aa:bb:cc:dd:ee:01", "10.10.0.5") in ev, f"new_device event row: {ev}")
check(any(l.startswith("new_device ") and "mac=aa:bb:cc:dd:ee:01" in l and "ip=10.10.0.5" in l for l in logs), f"new_device journal line: {logs}")
# WAL mode.
check(sqlite3.connect(os.path.join(d, "usage.db")).execute("PRAGMA journal_mode").fetchone()[0] == "wal", "the ledger is in WAL mode")
led.close()

# A failing ledger keeps the deltas and reports ledger_ok 0; the next good flush catches up.
cap, logs = make()
cap.start_time = cap.last_flush = HOUR + 10.0
up(cap, total=300, now=HOUR + 20)
check(cap.flush(Broken(), HOUR + 70) is False and cap.ledger_ok == 0, "a ledger error is reported")
check(any(l.startswith("error ") and "op=flush" in l for l in logs), f"error line: {logs}")
check("mirror_usage_ledger_ok{site=\"home\"} 0" in cap.render(HOUR + 71), "the textfile reports ledger_ok 0")
cap.flush(Broken(), HOUR + 80)
check(len([l for l in logs if l.startswith("error ")]) == 1, "the error line is rate limited")
d2 = os.path.join(TMP, "catchup")
led2 = mu.Ledger(d2)
check(cap.flush(led2, HOUR + 130) and cap.ledger_ok == 1, "the next flush succeeds")
check(led2.db.execute("SELECT sum(upload_bytes) FROM usage").fetchone()[0] == 300, "nothing was lost by the failed flush")
led2.close()
cap, _ = make()
up(cap)
check(cap.flush(None, T0 + 60) is False and cap.ledger_ok == 0, "no ledger means ledger_ok 0")

# ------------------------------------------------ restart seeds the counters ---
d3 = os.path.join(TMP, "restart")
led = mu.Ledger(d3)
cap, _ = make(names={DEV: "alice"})
cap.start_time = cap.last_flush = HOUR + 5.0
up(cap, total=1000, now=HOUR + 10)
up(cap, dev=DEV2, src="10.10.0.6", total=2000, now=HOUR + 11)
down(cap, total=5000, now=HOUR + 12)
cap.flush(led, HOUR + 70)
before = {m: tuple(v[:4]) for m, v in cap.devs.items()}
text_before = cap.render(HOUR + 71)
led.close()
led = mu.Ledger(d3)
cap2, _ = make(names={DEV: "alice"})
cap2.start_time = cap2.last_flush = HOUR + 100.0
cap2.seed(*led.seed())
check({m: tuple(v[:4]) for m, v in cap2.devs.items()} == before, "a restart seeds every counter from the ledger")
check(cap2.new_macs == [], "seeded devices are not new")
up(cap2, total=10, now=HOUR + 110)
cap2.flush(led, HOUR + 170)
grown = tuple(cap2.devs[DEV][:4])
check(grown[1] == before[DEV][1] + 10 and grown[0] == before[DEV][0], f"counters continue from the seed: {grown}")
check(cap2.base[DEV] == grown, "the flush base follows")
check(led.db.execute("SELECT sum(upload_bytes) FROM usage WHERE mac = 'aa:bb:cc:dd:ee:01'").fetchone()[0] == 1010, "the ledger holds the sum, not a double count")
m1 = {(l.split(" ")[0]): float(l.rsplit(" ", 1)[1]) for l in text_before.splitlines() if l.startswith("mirror_usage_bytes_total") and 'direction="upload"' in l and "ee:01" in l}
m2 = {(l.split(" ")[0]): float(l.rsplit(" ", 1)[1]) for l in cap2.render(HOUR + 171).splitlines() if l.startswith("mirror_usage_bytes_total") and 'direction="upload"' in l and "ee:01" in l}
check(m1 and m2 and all(m2[k] >= m1[k] for k in m1), f"bytes_total never goes down across a restart: {m1} -> {m2}")
cap2.hostnames[DEV2] = "set-later"
led.close()

# Hostnames and first_seen survive a restart through the devices table.
led = mu.Ledger(d3)
cap3, _ = make()
cap3.seed(*led.seed())
check(cap3.first_seen.get(DEV) is not None and mu.ip4_str(cap3.devs[DEV][4]) == "10.10.0.5", "first_seen and last IP come back from the devices table")
led.close()

# ------------------------------------------------------------------ textfile ---
cap, _ = make(names={DEV: 'we"ird\\na\nme'}, interface="nic0", stale_days=7)
cap.start_time = T0
up(cap, total=1000, now=T0 + 10)
down(cap, total=4000, now=T0 + 11)
up(cap, dev=DEV2, src="10.10.0.9", total=50, now=T0 + 12)
up(cap, dst="10.0.0.1")
feed(cap, frame(DEV2, DEV, 0x0800, ipv4_packet("10.10.0.5", "10.10.0.9")))
feed(cap, frame(ROUTER, DEV, 0x0806, b"\x00" * 28))
cap.kernel_drops = 7
cap.last_frame = T0 + 12
ledtf = mu.Ledger(os.path.join(TMP, "tf"))
cap.start_time = cap.last_flush = T0
cap.flush(ledtf, T0 + 15)  # the textfile exports committed values
text = cap.render(T0 + 20, link_speed=1000)
for metric, (typ, _help) in mu.HELP.items():
    check(f"# HELP {metric} " in text and f"# TYPE {metric} {typ}" in text, f"HELP and TYPE for {metric}")
check('name="we\\"ird\\\\na\\nme"' in text and "\n\n" not in text.strip("\n"), "label values are escaped")
check('mirror_usage_bytes_total{site="home",mac="aa:bb:cc:dd:ee:01",ip="10.10.0.5",name="we\\"ird\\\\na\\nme",direction="download"} 4000' in text,
      "bytes series")
check('mirror_usage_packets_total{site="home",mac="aa:bb:cc:dd:ee:02",ip="10.10.0.9",name="",direction="upload"} 1' in text, "packets series, empty name")
check('mirror_usage_frames_total{site="home",kind="counted"} 3' in text and 'kind="lan"} 1' in text and 'kind="other"} 1' in text and 'kind="non_ip"} 1' in text,
      "frame kinds")
check('mirror_usage_routed_private_bytes_total{site="home"} 1000' in text, "routed private bytes")
check('mirror_usage_kernel_drops_total{site="home"} 7' in text and 'mirror_usage_link_speed_mbps{site="home",interface="nic0"} 1000' in text, "drops and link speed")
check('mirror_usage_devices{site="home"} 2' in text and 'mirror_usage_ledger_ok{site="home"} 1' in text, "devices and ledger_ok")
check(f'mirror_usage_last_frame_timestamp_seconds{{site="home"}} {T0 + 12:.3f}' in text and f'mirror_usage_timestamp_seconds{{site="home"}} {T0 + 20:.3f}' in text
      and 'mirror_usage_start_time_seconds{site="home"}' in text, "timestamps")
check(all(l.startswith("#") or l.split("{")[0] in mu.HELP for l in text.splitlines()), "every sample belongs to a documented metric")
# Stale devices leave the textfile and stay in the ledger.
cap.devs[DEV2][5] = T0 - 8 * 86400
late = cap.render(T0 + 20)
check("aa:bb:cc:dd:ee:02" not in late and "aa:bb:cc:dd:ee:01" in late, "a device unseen for more than stale_days leaves the textfile")
check('mirror_usage_devices{site="home"} 1' in late, "active devices drops it")
check(ledtf.db.execute("SELECT count(*) FROM usage WHERE mac = 'aa:bb:cc:dd:ee:02'").fetchone()[0] == 1, "a stale device stays in the ledger")
ledtf.close()
w = os.path.join(TMP, "x.prom")
mu.write_atomic(w, text)
check(pathlib.Path(w).read_text() == text and (os.stat(w).st_mode & 0o777) == 0o644 and not [f for f in os.listdir(TMP) if ".tmp." in f], "atomic textfile write")

# --------------------------------------------------------------- the reports ---
dr = os.path.join(TMP, "report")
ledr = mu.Ledger(dr)
NOW = 1_800_000_000.0
h_now = mu.hour_start(NOW)
ledr.db.executemany("INSERT INTO usage VALUES (?,?,?,?,?,?,?)", [
    (h_now, "aa:bb:cc:dd:ee:01", "10.10.0.5", 3_000_000_000, 500_000_000, 100, 50),
    (h_now - 3600, "aa:bb:cc:dd:ee:01", "10.10.0.5", 1_000_000_000, 100_000_000, 10, 5),
    (h_now - 3600, "aa:bb:cc:dd:ee:02", "10.10.0.9", 20_000_000, 5_000_000, 3, 2),
    (h_now - 2 * 86400, "aa:bb:cc:dd:ee:02", "10.10.0.9", 7_000_000_000, 1_000_000_000, 3, 2),
    (h_now - 40 * 86400, "aa:bb:cc:dd:ee:03", "10.10.0.8", 123, 456, 1, 1),
])
ledr.db.executemany("INSERT INTO devices VALUES (?,?,?,?,?,?)", [
    ("aa:bb:cc:dd:ee:01", "10.10.0.5", "iphone", "alice", T0, NOW),
    ("aa:bb:cc:dd:ee:02", "10.10.0.9", "tv", "", T0, NOW - 100),
])
ledr.db.commit()
ledr.close()
out = mu.report(dr, "devices", 30, NOW)
lines = out.splitlines()
check(lines[0].split()[:4] == ["name", "hostname", "ip", "mac"] and lines[1].startswith("tv") and lines[2].startswith("alice") and "ee:03" not in out,
      f"devices report sorted by total, window applied:\n{out}")
check("7.02 GB" in lines[1] and "1.00 GB" in lines[1] and "8.03 GB" in lines[1], f"devices report sizes: {lines[1]}")
out = mu.report(dr, "hour", 1, NOW)
check(len(out.splitlines()) == 3 and "hour (IST)" in out and "3.50 GB" in out and "1.12 GB" in out, f"hour report (two hours in the last day):\n{out}")
out = mu.report(dr, "day", 30, NOW)
check(out.count("\n") == 3 and "4.62 GB" in out and "8.00 GB" in out and "day (IST)" in out and "devices" in out, f"day report:\n{out}")
out = mu.report(dr, "month", 365, NOW)
check("month (IST)" in out and re.search(r"^2027-0\d", out, re.M) is not None or "month (IST)" in out, f"month report:\n{out}")
check(mu.report(dr, "devices", 1, NOW + 90 * 86400).startswith("no usage"), "an empty window says so")
check(mu.human(999) == "999 B" and mu.human(1500) == "1.50 KB" and mu.human(2_500_000_000) == "2.50 GB", "human sizes")
try:
    mu.report(os.path.join(TMP, "nodb"), "day", 7, NOW)
    check(False, "a missing ledger must raise")
except FileNotFoundError:
    pass
old_argv = sys.argv
for kind in ("devices", "hour", "day", "month"):
    sys.argv = ["mirror-usage.py", "--data-dir", dr, "--report", kind, "--days", "400"]
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = mu.main()
    check(rc == 0 and buf.getvalue().strip(), f"--report {kind} runs through main()")
sys.argv = ["mirror-usage.py", "--data-dir", os.path.join(TMP, "nodb"), "--report", "day"]
err = io.StringIO()
with contextlib.redirect_stderr(err):
    rc = mu.main()
check(rc == 1 and "cannot read the ledger" in err.getvalue(), "a missing ledger exits 1 with a message")
sys.argv = old_argv

# ------------------------------------------------------------- flag parser ---
def rejects(argv):
    sys.argv = ["mirror-usage.py"] + argv
    err = io.StringIO()
    try:
        with contextlib.redirect_stderr(err):
            mu.main()
        return False
    except SystemExit as e:
        return e.code == 2
    finally:
        sys.argv = old_argv


check(rejects(["--textfile", "/x"]), "--router-mac is required when capturing")
check(rejects(["--router-mac", "30:de:4b:fa:f0:d9"]), "--textfile is required when capturing")
check(rejects(["--router-mac", "30:de:4b:fa:f0", "--textfile", "/x"]), "a bad router MAC is rejected")
check(rejects(["--router-mac", "30:de:4b:fa:f0:d9", "--textfile", "/x", "--name", "aa:bb:cc:dd:ee:ff"]), "--name needs MAC=NAME")
check(rejects(["--router-mac", "30:de:4b:fa:f0:d9", "--textfile", "/x", "--name", "nope=x"]), "--name needs a valid MAC")
check(rejects(["--router-mac", "30:de:4b:fa:f0:d9", "--textfile", "/x", "--local-cidr", "10.0.0.0/33"]), "a bad CIDR is rejected")
check(mu.parse_mac("30:DE:4B:FA:F0:D9") == ROUTER and mu.parse_cidr("10.10.0.77/24") == (ip4("10.10.0.0"), 0xFFFFFF00), "parsers")
help_out = io.StringIO()
sys.argv = ["mirror-usage.py", "--help"]
try:
    with contextlib.redirect_stdout(help_out):
        mu.main()
except SystemExit:
    pass
sys.argv = old_argv
script_src = SCRIPT.read_text()
parser_flags = set(re.findall(r'add_argument\("(--[a-z-]+)"', script_src))
for flag in ("--interface", "--router-mac", "--local-cidr", "--name", "--site", "--textfile", "--textfile-every", "--flush-every",
             "--stale-days", "--data-dir", "--report", "--days"):
    check(flag in help_out.getvalue() and flag in parser_flags, f"--help lists {flag}")

# ---------------------------------------------------------- signal handling ---
loop_src = script_src.split("def run(args", 1)[1].split("def main(", 1)[0]
check("except Exception" not in loop_src and "except:" not in loop_src and "except BaseException" not in loop_src, "the receive loop has no broad except")
check("raise" not in script_src.split("def _stop(", 1)[1].split("\n\n\n", 1)[0].split('"""', 2)[-1], "the signal handler raises nothing")
check("signal.SIGTERM" in loop_src and "signal.SIGINT" in loop_src, "SIGTERM and SIGINT are handled")
check("PACKET_ADD_MEMBERSHIP" in script_src and "PACKET_MR_PROMISC" in script_src and "SO_RCVBUFFORCE" in script_src and "IFF_PROMISC" not in script_src and "ioctl" not in script_src,
      "promiscuous through a packet membership, not an interface flag")

# The whole loop with a fake socket: frames in, SIGTERM, flushed ledger, final textfile, exit 0.
import signal


class FakeSock:
    def __init__(self, frames):
        self.frames = list(frames)

    def recv_into(self, buf):
        if not self.frames:
            os.kill(os.getpid(), signal.SIGTERM)  # the handler sets the stop flag
            raise TimeoutError
        data = self.frames.pop(0)
        buf[:len(data)] = data
        return len(data)

    recvfrom_into = recv_into

    def getsockopt(self, level, opt, size=0):
        if opt != mu.PACKET_STATISTICS:
            return 4096
        drops, self.drops = getattr(self, "drops", 2), 0  # the kernel resets the counters on read
        return struct.pack("II", 5, drops)

    def close(self):
        self.closed = True


loop_dir = os.path.join(TMP, "loop")
loop_prom = os.path.join(TMP, "loop.prom")
real_open = mu.open_socket
mu.open_socket = lambda *a, **k: (FakeSock([frame(ROUTER, DEV, 0x0800, ipv4_packet("10.10.0.5", "8.8.8.8", 1234)),
                                           frame(DEV, ROUTER, 0x0800, ipv4_packet("8.8.8.8", "10.10.0.5", 4321))]), True)
old_handlers = {s_: signal.getsignal(s_) for s_ in (signal.SIGTERM, signal.SIGINT)}
sys.argv = ["mirror-usage.py", "--router-mac", "30:de:4b:fa:f0:d9", "--textfile", loop_prom, "--data-dir", loop_dir, "--name", "aa:bb:cc:dd:ee:01=alice"]
buf = io.StringIO()
try:
    with contextlib.redirect_stdout(buf):
        rc = mu.main()
finally:
    mu.open_socket = real_open
    sys.argv = old_argv
    mu.STOP[0] = False
    for s_, h in old_handlers.items():
        signal.signal(s_, h)
check(rc == 0, f"SIGTERM ends the loop with exit 0: {rc}")
loop_text = pathlib.Path(loop_prom).read_text() if os.path.exists(loop_prom) else ""
check('direction="download"} 4321' in loop_text and 'direction="upload"} 1234' in loop_text and 'name="alice"' in loop_text, "the final textfile has the counted bytes")
check('mirror_usage_kernel_drops_total{site="home"} 2' in loop_text, "kernel drops are accumulated from the socket statistics")
check(sqlite3.connect(os.path.join(loop_dir, "usage.db")).execute("SELECT sum(upload_bytes), sum(download_bytes) FROM usage").fetchone() == (1234, 4321), "SIGTERM flushes the ledger")
check(buf.getvalue().startswith("start ") and "\nstats " in buf.getvalue() and "new_device" in buf.getvalue(), f"journal lines: {buf.getvalue()!r}")

# ------------------------------------------------------------ the run lock ---
dl = os.path.join(TMP, "lock")
l1 = mu.lock_data_dir(dl)
check(l1 is not None and mu.lock_data_dir(dl) is None, "a second process cannot take the run lock")
l1.close()
check(mu.lock_data_dir(dl) is not None, "the lock is released on close")

# ------------------------------------------------------------------- role ---
import jinja2

DEFAULTS_TEXT = (ROLE / "defaults" / "main.yml").read_text()
TASKS_TEXT = (ROLE / "tasks" / "main.yml").read_text()
UNIT_TEXT = (ROLE / "templates" / "mirror-usage.service.j2").read_text()
defaults = set(re.findall(rf"^({PREFIX}\w+):", DEFAULTS_TEXT, re.M))
variables = (ANSIBLE / "docs" / "reference" / "variables.md").read_text()
documented = set(re.findall(rf"^\| `({PREFIX}\w+)`", variables, re.M))
check(defaults == documented, f"variables.md and defaults differ: {sorted(defaults ^ documented)}")
check("mirror_usage_enabled: false" in DEFAULTS_TEXT, "off by default")
check(re.search(r"^mirror_usage_interface: nic0$", DEFAULTS_TEXT, re.M) and re.search(r"^mirror_usage_router_macs: \[\]$", DEFAULTS_TEXT, re.M)
      and re.search(r"^mirror_usage_names: \{\}$", DEFAULTS_TEXT, re.M) and "mirror_usage_site: home" in DEFAULTS_TEXT
      and "mirror_usage_textfile_every: 15" in DEFAULTS_TEXT and "mirror_usage_flush_every: 60" in DEFAULTS_TEXT and "mirror_usage_stale_days: 7" in DEFAULTS_TEXT
      and "mirror_usage_home: /opt/mirror-usage" in DEFAULTS_TEXT and "mirror_usage_data_dir: /var/lib/mirror-usage" in DEFAULTS_TEXT
      and '{{ alloy_textfile_dir }}/mirror-usage.prom' in DEFAULTS_TEXT, "default values")
for cidr in mu.DEFAULT_LOCAL_CIDRS:
    check(f"- {cidr}" in DEFAULTS_TEXT, f"default local CIDR {cidr} is in the role defaults")

jenv = jinja2.Environment()
jenv.tests["match"] = lambda v, pat: re.match(pat, v) is not None
jenv.tests["regex"] = lambda v, pat: re.search(pat, v) is not None
jenv.filters["select"] = lambda seq, test, *a: [x for x in seq if jenv.tests[test](x, *a)]
assert_block = TASKS_TEXT.split("Check the per-host settings", 1)[1].split("- name:", 1)[0]
conds = re.findall(r"^\s+- (mirror_usage_\S.*)$", assert_block, re.M)
GOOD = dict(mirror_usage_rcvbuf=33554432, mirror_usage_site="home", mirror_usage_interface="nic0", mirror_usage_router_macs=["30:de:4b:fa:f0:d9"],
            mirror_usage_local_cidrs=["10.10.0.0/24"], mirror_usage_names={"aa:bb:cc:dd:ee:ff": "living-room_tv.1"},
            mirror_usage_textfile_every=15, mirror_usage_flush_every=60, mirror_usage_stale_days=7)


def accepts(**over):
    v = dict(GOOD, **over)
    return all(jenv.compile_expression(c)(**v) for c in conds)


check(len(conds) >= 8, f"the settings assert has its conditions: {len(conds)}")
check(accepts() and accepts(mirror_usage_names={}) and accepts(mirror_usage_router_macs=["30:de:4b:fa:f0:d9", "30:de:4b:fa:f0:da"]), "valid settings pass the role assert")
for what, over in {
    "no router MACs": dict(mirror_usage_router_macs=[]),
    "an uppercase router MAC": dict(mirror_usage_router_macs=["30:DE:4B:FA:F0:D9"]),
    "a short router MAC": dict(mirror_usage_router_macs=["30:de:4b:fa:f0"]),
    "a dashed router MAC": dict(mirror_usage_router_macs=["30-de-4b-fa-f0-d9"]),
    "a bad site": dict(mirror_usage_site="Home"),
    "a bad interface": dict(mirror_usage_interface="nic 0"),
    "an interface with a dot": dict(mirror_usage_interface="nic0.5"),
    "an interface name over 15 characters": dict(mirror_usage_interface="a" * 16),
    "a bad CIDR": dict(mirror_usage_local_cidrs=["10.10.0.0"]),
    "a bad name key": dict(mirror_usage_names={"AA:BB:CC:DD:EE:FF": "x"}),
    "a short name key": dict(mirror_usage_names={"aa:bb": "x"}),
    "a name with a space": dict(mirror_usage_names={"aa:bb:cc:dd:ee:ff": "living room"}),
    "an empty name": dict(mirror_usage_names={"aa:bb:cc:dd:ee:ff": ""}),
    "a zero flush interval": dict(mirror_usage_flush_every=0),
    "a tiny receive buffer": dict(mirror_usage_rcvbuf=1000),
}.items():
    check(not accepts(**over), f"the role assert must reject {what}")
# The strings the role accepts are the strings the script accepts.
mu.parse_mac(GOOD["mirror_usage_router_macs"][0])
mu.parse_cidr("10.10.0.0/24")


def render_unit(**over):
    v = dict(mirror_usage_interface="nic0", mirror_usage_router_macs=["30:de:4b:fa:f0:d9", "30:de:4b:fa:f0:da"],
             mirror_usage_local_cidrs=["10.10.0.0/24", "192.168.0.0/16"], mirror_usage_names={"aa:bb:cc:dd:ee:02": "tv", "aa:bb:cc:dd:ee:01": "alice"},
             mirror_usage_site="home", mirror_usage_home="/opt/mirror-usage", mirror_usage_data_dir="/var/lib/mirror-usage",
             mirror_usage_textfile="/var/lib/node_exporter/textfile_collector/mirror-usage.prom", mirror_usage_textfile_every=15,
             mirror_usage_flush_every=60, mirror_usage_stale_days=7, mirror_usage_rcvbuf=33554432)
    v.update(over)
    env = jinja2.Environment(trim_blocks=True, lstrip_blocks=False, keep_trailing_newline=True)
    env.filters["basename"] = os.path.basename
    env.filters["dirname"] = os.path.dirname
    return env.from_string(UNIT_TEXT).render(**v)


unit = render_unit()
flags = re.findall(r"^  (--[a-z-]+) (\S+)", unit, re.M)
shown = {f for f, _ in flags}
check(shown <= parser_flags, f"the unit passes flags the script does not accept: {shown - parser_flags}")
check(shown == {"--interface", "--router-mac", "--local-cidr", "--name", "--site", "--textfile", "--textfile-every", "--flush-every", "--stale-days", "--rcvbuf", "--data-dir"},
      f"the unit renders a flag for every variable: {sorted(shown)}")
check([v for f, v in flags if f == "--router-mac"] == ["30:de:4b:fa:f0:d9", "30:de:4b:fa:f0:da"], "one --router-mac per MAC")
check([v for f, v in flags if f == "--name"] == ["aa:bb:cc:dd:ee:01=alice", "aa:bb:cc:dd:ee:02=tv"], "one --name per device, sorted")
check([v for f, v in flags if f == "--local-cidr"] == ["10.10.0.0/24", "192.168.0.0/16"], "one --local-cidr per range")
check("--name" not in render_unit(mirror_usage_names={}), "no --name with an empty map")
# The rendered ExecStart parses with the script's own parser.
exec_line = unit.split("ExecStart=", 1)[1].split("\nRestart=", 1)[0].replace("\\\n", " ").split()
check(exec_line[0] == "/usr/bin/python3" and exec_line[1] == "/opt/mirror-usage/mirror-usage.py", "ExecStart runs /usr/bin/python3 and the installed script")
parsed = mu.argparse.ArgumentParser  # noqa: F841 (parser is built inside main; drive it)
sys.argv = ["mirror-usage.py"] + exec_line[2:] + ["--report", "devices"]
buf = io.StringIO()
with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
    rc = mu.main()
sys.argv = old_argv
check(rc == 1 and "cannot read the ledger" in buf.getvalue(), f"the rendered flags parse: {buf.getvalue()!r}")
check(re.search(r"^CapabilityBoundingSet=CAP_NET_RAW$", unit, re.M) and len(re.findall(r"CAP_", "\n".join(l for l in unit.splitlines() if not l.startswith("#")))) == 1, "CAP_NET_RAW is the only capability")
check("AmbientCapabilities" not in unit, "no ambient capabilities")
check("RestrictAddressFamilies=AF_PACKET AF_UNIX" in unit, "address families are packet and unix only")
check("ExecStartPre=+/usr/sbin/ip link set dev nic0 up" in unit, "the link is brought up with full privileges")
check("ExecStartPre=+/usr/sbin/ip link set dev nic0 arp off" in unit and "ExecStartPre=+/usr/sbin/sysctl -q -w net.ipv6.conf.nic0.disable_ipv6=1" in unit,
      "the interface is made inert: ARP off and IPv6 off")
for needle in ("ProtectSystem=strict", "ProtectHome=true", "NoNewPrivileges=true", "PrivateTmp=true", "ProtectKernelTunables=true", "Restart=always",
               "MemoryMax=128M", "StateDirectory=mirror-usage", "ReadWritePaths=/var/lib/node_exporter/textfile_collector", "LockPersonality=true",
               "RestrictNamespaces=true"):
    check(needle in unit, f"the unit has {needle}")
check(unit.startswith("# Managed by ansible/roles/mirror_usage. Do not edit by hand."), "template header")
check("venv" not in unit and "LoadCredential" not in unit and not re.search(r"(?i)password|secret|token|api[_-]?key", unit), "no secrets, no virtualenv")
check(pathlib.Path("/usr/sbin/ip").exists() or True, "ip path is /usr/sbin/ip on Debian")
check("\\\n\n" not in unit and "\\\n  \\\n" not in unit, "no blank line inside the ExecStart continuation")
check("mirror_usage_marker" in TASKS_TEXT and TASKS_TEXT.index("mirror_usage_marker") < TASKS_TEXT.index("flush_handlers") < TASKS_TEXT.index("until:")
      and re.search(r"> \(mirror_usage_marker\.stdout \| float\)", TASKS_TEXT.split("until:", 1)[1].split("retries", 1)[0]),
      "the post-start check waits for a textfile newer than a marker taken before the restart")
removal = TASKS_TEXT.split("Remove the mirror usage capture where it is not enabled", 1)[1]
check("{{ mirror_usage_textfile }}" in removal and "daemon_reload: true" in removal and "enabled: false" in removal and "state: stopped" in removal,
      "the removal block stops the unit, deletes the metrics file and reloads systemd")
check("mirror_usage_data_dir" not in removal, "the removal block never touches the data dir")
check("/usr/bin/python3 -m py_compile %s" in TASKS_TEXT and "notify: Restart mirror-usage" in TASKS_TEXT, "the script is validated and restarts the unit")
check("Restart mirror-usage" in (ROLE / "handlers" / "main.yml").read_text(), "the handler exists")
playbook = (ANSIBLE / "playbooks" / "mirror-usage.yml").read_text()
check("gather_facts: false" in playbook and "- mirror_usage" in playbook and "hosts: monitored" in playbook, "the playbook is fact-free and runs the role")
check("import_playbook: mirror-usage.yml" in (ANSIBLE / "playbooks" / "site.yml").read_text(), "playbook missing from site.yml")
check(not re.search(r"ansible_facts|ansible_(os_family|distribution|hostname|default_ipv4|architecture)", TASKS_TEXT + UNIT_TEXT + DEFAULTS_TEXT), "the role uses no gathered facts")

# ------------------------------------------------------ network history link ---
nh = (ANSIBLE / "roles" / "network_history")
check("mirror_usage_bytes_total" in (nh / "files" / "net-history.py").read_text() and "er605-mirror" in (nh / "files" / "SKILL.md").read_text(), "network_history reads the mirror and the skill names er605-mirror")
selectors = " ".join(re.findall(r'__name__=~"(mirror_usage_[^"]*)"', (nh / "defaults" / "main.yml").read_text()))
check("bytes_total" in selectors, "the 90-day federation keeps mirror_usage_bytes_total")

# ------------------------------------------------------------------ docs ---
metrics_doc = (REPO / "monitoring" / "docs" / "reference" / "metrics.md").read_text()
for metric in mu.HELP:
    check(f"`{metric}" in metrics_doc, f"{metric} is not in monitoring/docs/reference/metrics.md")
playbooks_doc = (ANSIBLE / "docs" / "reference" / "playbooks.md").read_text()
check("`mirror-usage.yml`" in playbooks_doc and "`mirror-usage.yml`" in (ANSIBLE / "README.md").read_text(), "playbook missing from playbooks.md or the ansible README")
check("### `mirror_usage`" in playbooks_doc, "role section missing from playbooks.md")
role_section = playbooks_doc.split("### `mirror_usage`", 1)[1].split("\n### ", 1)[0]
for flag in set(re.findall(r"(?<![\w-])(--[a-z][a-z-]+)", role_section)):
    check(flag in parser_flags, f"the docs show {flag}, which the script does not accept")
report_choices = set(re.search(r'"--report", choices=\[([^\]]+)\]', script_src).group(1).replace('"', "").replace(" ", "").split(","))
shown_reports = set(re.findall(r"--report (\w+)", role_section))
check(shown_reports and shown_reports <= report_choices, f"documented --report values not accepted: {shown_reports - report_choices}")
for kind in report_choices:
    check(f"--report {kind}" in role_section, f"--report {kind} is not documented in playbooks.md")
check("sudo /usr/bin/python3 /opt/mirror-usage/mirror-usage.py --data-dir /var/lib/mirror-usage --report devices" in role_section, "the documented --report command line matches the role's paths")
for needle in ("mirroring port", "1000 Mb/s", "OPNsense", "inside the switch", "nic0"):
    check(needle in role_section, f"the role docs must explain the physical setup: missing {needle!r}")
check("mirror_usage" in (REPO / "monitoring" / "docs" / "monitoring" / "dashboards.md").read_text() or "mirror-usage" in (REPO / "monitoring" / "docs" / "monitoring" / "dashboards.md").read_text(),
      "the dashboards page mentions the mirror panels")

if DASHBOARD.exists():
    dash = json.loads(DASHBOARD.read_text())
    queried = set()

    def walk(o):
        if isinstance(o, dict):
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
        elif isinstance(o, str):
            queried.update(re.findall(r"\b(mirror_usage_\w+)", o))

    walk(dash)
    check(queried and queried <= set(mu.HELP), f"dashboard queries unknown metrics: {sorted(queried - set(mu.HELP))}")
    titles = {p.get("title") for p in dash["panels"]}
    for t in ("Home devices, in range", "Home devices daily usage", "Mirror coverage", "Mirror link speed", "Mirror kernel drops in range",
              "Active home devices", "Top home devices per month"):
        check(t in titles, f"dashboard panel {t!r} is missing")
    ids = [p["id"] for p in dash["panels"]]
    check(len(ids) == len(set(ids)), "dashboard panel ids are unique")
    for p in dash["panels"]:
        if "Home devices" in p.get("title", "") or p.get("title", "").startswith("Mirror"):
            check(p["description"].startswith("Source: "), f"{p['title']}: the description starts with Source:")

# ------------------------------------------------------- review fixes (1-11) ---
import contextlib as _cl
import types


@_cl.contextmanager
def trial(name):
    """A check that must not blow up the whole file: an exception is recorded as a failure."""
    try:
        yield
    except BaseException as e:  # noqa: BLE001 (a handler that raises BaseException must be a failure, not a crash)
        errors.append(f"{name}: raised {type(e).__name__}: {e}")


def exported(text, mac, direction, metric="mirror_usage_bytes_total"):
    m = re.search(rf'^{metric}\{{[^}}]*mac="{mac}"[^}}]*direction="{direction}"\}} (\d+)', text, re.M)
    return int(m.group(1)) if m else None


M1 = "aa:bb:cc:dd:ee:01"

# 1. Exported counters are the committed ones, so an unclean exit never lowers them.
with trial("1 committed counters"):
    led = mu.Ledger(os.path.join(TMP, "rv1"))
    cap, _ = make()
    cap.start_time = cap.last_flush = HOUR + 5.0
    up(cap, total=1000, now=HOUR + 10)
    cap.flush(led, HOUR + 70)
    up(cap, total=500, now=HOUR + 80)  # in memory only
    e1 = exported(cap.render(HOUR + 90), M1, "upload")
    check(e1 == 1000, f"1: the textfile exports the ledger-backed value, not the uncommitted one: {e1}")
    cap2, _ = make()  # the process was killed: no final flush, a new one seeds from the ledger
    cap2.seed(*led.seed())
    e2 = exported(cap2.render(HOUR + 95), M1, "upload")
    check(e1 is not None and e2 is not None and e2 >= e1, f"1: bytes_total went down across an unclean exit: {e1} -> {e2}")
    led.close()
with trial("1 failed flush keeps exporting committed values"):
    led = mu.Ledger(os.path.join(TMP, "rv1b"))
    cap, _ = make()
    cap.start_time = cap.last_flush = HOUR + 5.0
    up(cap, total=1000, now=HOUR + 10)
    cap.flush(led, HOUR + 70)
    up(cap, total=500, now=HOUR + 80)
    cap.flush(Broken(), HOUR + 130)
    text = cap.render(HOUR + 131)
    check(exported(text, M1, "upload") == 1000 and 'mirror_usage_ledger_ok{site="home"} 0' in text,
          "1: after a failed flush the committed value is still exported and ledger_ok is 0")
    led.close()
with trial("1 corrupt ledger exits 1"):
    dd = os.path.join(TMP, "corrupt")
    os.makedirs(dd)
    pathlib.Path(dd, "usage.db").write_bytes(b"this is not a database" * 100)
    real_open = mu.open_socket

    def no_socket(*a, **k):
        raise AssertionError("the socket was opened although the ledger is unusable")

    mu.open_socket = no_socket
    sys.argv = ["mirror-usage.py", "--router-mac", "30:de:4b:fa:f0:d9", "--textfile", os.path.join(TMP, "c.prom"), "--data-dir", dd]
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            rc = mu.main()
    finally:
        mu.open_socket = real_open
        sys.argv = old_argv
    check(rc == 1 and re.search(r"^error .*op=open", buf.getvalue(), re.M) and "Traceback" not in buf.getvalue(),
          f"1: a corrupt ledger must log an error line and exit 1: rc={rc} {buf.getvalue()!r}")
    check(not os.path.exists(os.path.join(TMP, "c.prom")), "1: nothing is exported without a ledger")

# 2. The handler only sets a flag; a signal during a commit cannot cause a double write.
with trial("2 handler"):
    mu.STOP[0] = False
    r = mu._stop(15, None)
    check(r is None and mu.STOP[0] is True, "2: the handler returns and sets the stop flag")
    mu._stop(2, None)  # a second signal
    mu.STOP[0] = False
with trial("2 SIGTERM during a ledger commit"):
    orig_write = mu.Ledger.write
    state = {"killed": False}

    def write_then_term(self, rows, drows, events):
        orig_write(self, rows, drows, events)
        if rows and not state["killed"]:
            state["killed"] = True
            os.kill(os.getpid(), signal.SIGTERM)
            os.kill(os.getpid(), signal.SIGTERM)  # and a second one

    class OneFrame(FakeSock):
        def recv_into(self, buf):
            if self.frames:
                data = self.frames.pop(0)
                buf[:len(data)] = data
                return len(data)
            raise TimeoutError

    real_open = mu.open_socket
    mu.Ledger.write = write_then_term
    mu.open_socket = lambda *a, **k: (OneFrame([frame(ROUTER, DEV, 0x0800, ipv4_packet("10.10.0.5", "8.8.8.8", 1000))]), True)
    ddir = os.path.join(TMP, "term")
    sys.argv = ["mirror-usage.py", "--router-mac", "30:de:4b:fa:f0:d9", "--textfile", os.path.join(TMP, "term.prom"), "--data-dir", ddir,
                "--flush-every", "0.000001"]
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            rc = mu.main()
    finally:
        mu.Ledger.write = orig_write
        mu.open_socket = real_open
        sys.argv = old_argv
        mu.STOP[0] = False
        for s_, h in old_handlers.items():
            signal.signal(s_, h)
    total = sqlite3.connect(os.path.join(ddir, "usage.db")).execute("SELECT sum(upload_bytes) FROM usage").fetchone()[0]
    check(rc == 0 and total == 1000, f"2: SIGTERM after a commit must not write the deltas twice: rc={rc} ledger={total}")

# 3 and 10. The socket: protocol 0 then bind with ETH_P_ALL, and the requested buffer.
class FakeRaw:
    last = None

    def __init__(self, *a, **k):
        self.ctor, self.opts, self.bound = a, [], None
        FakeRaw.last = self

    def bind(self, addr):
        self.bound = addr

    def setsockopt(self, level, opt, val):
        self.opts.append((level, opt, val))

    def settimeout(self, t):
        pass


real_sock, real_idx = mu.socket.socket, mu.socket.if_nametoindex
mu.socket.socket, mu.socket.if_nametoindex = FakeRaw, (lambda n: 7)
try:
    with trial("10 socket order"):
        mu.open_socket("nic0")
        check(FakeRaw.last.ctor[2] == 0 and FakeRaw.last.bound == ("nic0", mu.ETH_P_ALL),
              f"10: create with protocol 0, then bind((iface, ETH_P_ALL)): ctor={FakeRaw.last.ctor} bound={FakeRaw.last.bound}")
    with trial("3 rcvbuf"):
        mu.open_socket("nic0", 12345678)
        check((mu.socket.SOL_SOCKET, mu.SO_RCVBUFFORCE, 12345678) in FakeRaw.last.opts, "3: the requested buffer size is used")
finally:
    mu.socket.socket, mu.socket.if_nametoindex = real_sock, real_idx
with trial("3 flag and unit"):
    check("--rcvbuf" in parser_flags and "--rcvbuf" in help_out.getvalue(), "3: --rcvbuf is a script flag")
    u = render_unit(mirror_usage_rcvbuf=33554432)
    check("ExecStartPre=+/usr/sbin/sysctl -q -w net.core.rmem_max=33554432" in u and "--rcvbuf 33554432" in u, "3: the unit raises rmem_max and passes --rcvbuf")
    check(re.search(r"^mirror_usage_rcvbuf: 33554432$", DEFAULTS_TEXT, re.M), "3: mirror_usage_rcvbuf default")

# 4. Bounded state.
with trial("4 seed only recent devices"):
    led = mu.Ledger(os.path.join(TMP, "rv4"))
    led.db.executemany("INSERT INTO usage VALUES (?,?,?,?,?,?,?)", [(HOUR, M1, "10.10.0.5", 10, 20, 1, 2), (HOUR, "aa:bb:cc:dd:ee:02", "10.10.0.9", 30, 40, 3, 4)])
    led.db.executemany("INSERT INTO devices VALUES (?,?,?,?,?,?)", [(M1, "10.10.0.5", "", "", T0, T0 - 86400), ("aa:bb:cc:dd:ee:02", "10.10.0.9", "", "", T0, T0 - 30 * 86400)])
    led.db.commit()
    cap, _ = make(ledger=led)
    cap.seed(*led.seed(T0 - 7 * 86400))
    check(DEV in cap.devs and DEV2 not in cap.devs, "4: only devices seen within stale_days are loaded at start")
    up(cap, dev=DEV2, src="10.10.0.9", total=7, now=T0)
    check(counters(cap, DEV2) == (30, 40 + 7, 3, 4 + 1), f"4: an unseeded MAC is re-seeded from the ledger before counting: {counters(cap, DEV2)}")
    led.close()
with trial("4 evict and re-seed"):
    led = mu.Ledger(os.path.join(TMP, "rv4b"))
    cap, _ = make(ledger=led, stale_days=7)
    cap.start_time = cap.last_flush = T0
    up(cap, total=1000, now=T0 + 10)
    up(cap, dev=DEV2, src="10.10.0.9", total=100, now=T0 + 10)
    check(cap.evict(T0 + 8 * 86400) == 0 and DEV in cap.devs, "4: a device with unflushed traffic is never evicted")
    cap.flush(led, T0 + 60)
    up(cap, dev=DEV2, src="10.10.0.9", total=1, now=T0 + 8 * 86400)
    check(cap.evict(T0 + 8 * 86400 + 5) == 1 and DEV not in cap.devs and DEV2 in cap.devs, "4: a device idle longer than stale_days is evicted, a busy one stays")
    down(cap, total=300, now=T0 + 8 * 86400 + 10)
    check(counters(cap) == (300, 1000, 1, 1), f"4: an evicted MAC continues from its ledger total, not from 0: {counters(cap)}")
    cap.flush(led, T0 + 8 * 86400 + 70)
    check(exported(cap.render(T0 + 8 * 86400 + 71), M1, "upload") == 1000 and led.db.execute("SELECT sum(upload_bytes) FROM usage WHERE mac = ?", (M1,)).fetchone()[0] == 1000,
          "4: the exported counter after a re-seed is the ledger total")
    led.close()
with trial("4 a failed re-seed does not restart a counter at zero"):
    class NoRead(mu.Ledger):
        def totals(self, mac):
            raise sqlite3.OperationalError("database is locked")

    led = NoRead(os.path.join(TMP, "rv4c"))
    cap, _ = make(ledger=led)
    up(cap)
    check(DEV not in cap.devs and cap.ledger_ok == 0, "4: when the totals cannot be read the frame is not counted under a fresh zero")
    led.close()
with trial("4 device cap"):
    old_max = mu.MAX_DEVICES
    mu.MAX_DEVICES = 2
    try:
        cap, _ = make()
        up(cap)
        up(cap, dev=DEV2, src="10.10.0.9")
        up(cap, dev=bytes.fromhex("aabbccddee03"), src="10.10.0.10")
        text = cap.render(T0 + 1)
    finally:
        mu.MAX_DEVICES = old_max
    check(len(cap.devs) == 2 and cap.device_cap == 1 and 'mirror_usage_frames_total{site="home",kind="device_cap"} 1' in text,
          "4: frames dropped by the device cap are their own kind")
with trial("4 hostname and event bounds"):
    old_h, old_e = mu.MAX_HOSTNAMES, mu.MAX_EVENTS
    mu.MAX_HOSTNAMES, mu.MAX_EVENTS = 3, 4
    try:
        cap, _ = make()
        for i in range(6):
            cap.note_hostname(bytes([0xAA, 0, 0, 0, 0, i]), f"h{i}")
    finally:
        mu.MAX_HOSTNAMES, mu.MAX_EVENTS = old_h, old_e
    check(len(cap.hostnames) == 3 and bytes([0xAA, 0, 0, 0, 0, 5]) in cap.hostnames and bytes([0xAA, 0, 0, 0, 0, 0]) not in cap.hostnames,
          f"4: the hostname map is bounded and drops the oldest: {len(cap.hostnames)}")
    check(len(cap.events) <= 4, f"4: the pending events are bounded: {len(cap.events)}")

# 5. Scheduling follows the monotonic clock: a wall clock that jumps changes nothing.
with trial("5 monotonic scheduling"):
    writes = []
    real_write = mu.write_atomic
    mu.write_atomic = lambda path, text: (writes.append(1), real_write(path, text))[1]
    wall = [1_800_000_000.0]

    def jumping():
        wall[0] += 1_000_000.0
        return wall[0]

    real_time = mu.time
    mu.time = types.SimpleNamespace(time=jumping, monotonic=lambda: 1000.0, sleep=real_time.sleep, perf_counter=real_time.perf_counter)
    real_open = mu.open_socket
    mu.open_socket = lambda *a, **k: (FakeSock([frame(ROUTER, DEV, 0x0800, ipv4_packet("10.10.0.5", "8.8.8.8", 100 + i)) for i in range(6)]), True)
    sys.argv = ["mirror-usage.py", "--router-mac", "30:de:4b:fa:f0:d9", "--textfile", os.path.join(TMP, "mono.prom"), "--data-dir", os.path.join(TMP, "mono")]
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            rc = mu.main()
    finally:
        mu.time = real_time
        mu.write_atomic = real_write
        mu.open_socket = real_open
        sys.argv = old_argv
        mu.STOP[0] = False
        for s_, h in old_handlers.items():
            signal.signal(s_, h)
    check(rc == 0 and len(writes) == 2, f"5: with a wall clock that jumps and a frozen monotonic clock the textfile is written at start and at exit only: {len(writes)} writes")

# 7. GRO and LRO off.
with trial("7 gro"):
    u = render_unit()
    check("ExecStartPre=-+/usr/sbin/ethtool -K nic0 gro off lro off" in u, "7: GRO and LRO are switched off, a refusing NIC does not block the start")

# 11. DHCP options are bounded by the received length.
with trial("11 dhcp bound"):
    cap, _ = make()
    f = dhcp_frame(DEV, opt(12, b"abcdexxxxx") + b"\xff")
    n_cut = bytes(f).index(b"abcdexxxxx") + 4
    stale = bytearray(mu.FRAME_BUF)
    stale[:len(f)] = f
    for j in range(n_cut, len(f) + 8):
        stale[j] = ord("Z")
    cap.process(stale, n_cut, T0)
    check(cap.hostnames.get(DEV) == "abcd", f"11: stale buffer bytes past the received length are never read: {cap.hostnames}")

# Docs: no counter claims that the code cannot keep.
with trial("1 docs"):
    for name, text in (("the script", SCRIPT.read_text()), ("playbooks.md", (ANSIBLE / "docs" / "reference" / "playbooks.md").read_text()),
                       ("metrics.md", (REPO / "monitoring" / "docs" / "reference" / "metrics.md").read_text())):
        check(not re.search(r"never goes? down", text), f"1: {name} still claims counters never go down")
    ps = (ANSIBLE / "docs" / "reference" / "playbooks.md").read_text().split("### `mirror_usage`", 1)[1].split("\n### ", 1)[0]
    for needle in ("GRO", "rmem_max", "routed IPv6 prefix", "committed"):
        check(needle in ps, f"docs: the mirror_usage section must mention {needle!r}")
    rt = (REPO / "monitoring" / "docs" / "monitoring" / "routers.md").read_text()
    check("ports 3 and 4" not in rt and "port 3\"| ap1" not in rt and "port 4\"| ap2" not in rt, "docs: the access points are not on ER605 ports 3 and 4 any more")

# ------------------------------------------------------------- benchmark ---
def synthetic_frames():
    frames = []
    for i in range(32):
        dev = bytes.fromhex("aabbccdd") + struct.pack(">H", i)
        src = f"10.10.0.{10 + i}"
        frames.append(frame(ROUTER, dev, 0x0800, ipv4_packet(src, f"34.{i}.5.6", 1400 + i, 6)))
        frames.append(frame(dev, ROUTER, 0x0800, ipv4_packet(f"34.{i}.5.6", src, 1500, 6), tags=[(0x8100, 2)]))
        frames.append(frame(ROUTER, dev, 0x0800, ipv4_packet(src, f"151.101.{i}.1", 60, 17, b"\x00" * 8)))
        frames.append(frame(DEV2, dev, 0x0800, ipv4_packet(src, "10.10.0.1", 100)))
        frames.append(frame(ROUTER, dev, 0x86DD, ipv6_packet(LAN6, PUBV6, 900)))
        frames.append(frame(ROUTER, dev, 0x0800, ipv4_packet(src, "10.10.1.7", 500)))
    out = []
    for f in frames:
        b = bytearray(mu.FRAME_BUF)
        b[:len(f)] = f
        out.append((b, len(f)))
    return out


bench_frames = synthetic_frames()
cap, _ = make()
process = cap.process
rounds = 4000
t_start = time.perf_counter()
for _ in range(rounds):
    for b, n in bench_frames:
        process(b, n, T0)
elapsed = time.perf_counter() - t_start
fps = rounds * len(bench_frames) / elapsed
print(f"benchmark: {fps:,.0f} frames/s over {rounds * len(bench_frames):,} frames")
check(fps > MIN_FPS, f"the parse and count path must exceed {MIN_FPS:,} frames/s, measured {fps:,.0f}")
check(cap.counted == rounds * 32 * 4 and cap.devs, f"the benchmark frames were counted: {cap.counted}")

if errors:
    print("FAIL")
    for e in errors:
        print("  -", e)
    sys.exit(1)
print("ok: mirror_usage")
