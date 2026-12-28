#!/usr/bin/env python3
"""Test security/opnsense/leaseflows on fixture files. No firewall, no network.

    python3 -I ansible/tests/leaseflows-test.py

Covers: only new records are read, on a record boundary, across a rotation and a
truncation; nothing is replayed on the first run; direction, service port and site name
of a flow; other segments are ignored; names cannot carry anything but host name
characters; the line cap keeps the total; the run line is last and is missing when a run
fails; the installer's dry run changes nothing, --apply and --uninstall do what they say;
the names of the program agree in the script, the plugin file, the settings script, the
Alloy template and the docs.
"""
import json
import os
import pathlib
import re
import struct
import subprocess
import sys
import tempfile
import textwrap

ROOT = pathlib.Path(__file__).resolve().parents[2]
SRC = ROOT / "security" / "opnsense" / "leaseflows"
errors = []


def check(cond, msg):
    if not cond:
        errors.append(msg)


# A stand-in for OPNsense's parser with the same record framing (8 byte header, length in words).
PARSER = textwrap.dedent('''
    import json, struct
    class FlowParser:
        def __init__(self, filename, recv_stamp=None):
            self.filename = filename
        def __iter__(self):
            with open(self.filename, "rb") as fh:
                while True:
                    head = fh.read(8)
                    if head == b"":
                        return
                    words = struct.unpack("!BBHI", head)[1]
                    yield json.loads(fh.read(words * 4))
''')


def flow(src, sport, dst, dport, octets, proto=6, packets=1):
    body = json.dumps({"src_addr": src, "dst_addr": dst, "src_port": sport, "dst_port": dport,
                       "protocol": proto, "octets": octets, "packets": packets}).encode()
    body += b" " * (-len(body) % 4)
    return struct.pack("!BBHI", 2, len(body) // 4, 0, 0) + body


def event(kind, src, sport, dst, dport, iface="vtnet5", **fields):
    return (json.dumps({"event_type": kind, "in_iface": iface, "src_ip": src, "src_port": sport,
                        "dest_ip": dst, "dest_port": dport, kind: fields}) + "\n").encode()


VM, WEB = "10.10.90.10", "192.0.2.10"
SHARED = "10.10.100.10"  # on the second lease interface, vtnet6

with tempfile.TemporaryDirectory() as tmp:
    tmp = pathlib.Path(tmp)
    (tmp / "netflow" / "lib").mkdir(parents=True)
    (tmp / "netflow" / "lib" / "__init__.py").write_text("")
    (tmp / "netflow" / "lib" / "flowparser.py").write_text(PARSER)
    (tmp / "logs").mkdir()
    flowd, eve = tmp / "logs" / "flowd.log", tmp / "logs" / "eve.json"
    # The script logs through syslog; this stand-in writes to a file instead.
    (tmp / "py").mkdir()
    # syslog can be built into the interpreter, so it is replaced at startup, not on the path.
    (tmp / "py" / "sitecustomize.py").write_text(textwrap.dedent('''
        import os, sys, types
        fake = types.ModuleType("syslog")
        fake.LOG_NOTICE = 5
        name = []
        fake.openlog = name.append
        def log(level, text):
            with open(os.environ["FAKE_SYSLOG"], "a") as fh:
                fh.write(name[-1] + " " + text + "\\n")
        fake.syslog = log
        sys.modules["syslog"] = fake
    '''))
    env = {**os.environ, "LEASEFLOWS_DIR": str(tmp / "state"), "LEASEFLOWS_NETFLOW_DIR": str(tmp / "netflow"),
           "LEASEFLOWS_FLOWD_LOG": str(flowd), "LEASEFLOWS_EVE_LOG": str(eve), "PYTHONPATH": str(tmp / "py"),
           "FAKE_SYSLOG": str(tmp / "syslog.txt")}

    def run(expect=0, **extra):
        out = tmp / "syslog.txt"
        out.write_text("")
        proc = subprocess.run([sys.executable, str(SRC / "leaseflows.py")], env={**env, **extra},
                              capture_output=True, text=True, timeout=60)
        check((proc.returncode == 0) == (expect == 0), f"exit {proc.returncode}: {proc.stderr[-400:]}")
        lines = []
        for line in out.read_text().splitlines():
            check(line.startswith("leaseflow "), "a line was not logged as leaseflow: " + line[:80])
            lines.append(json.loads(line[len("leaseflow "):]))
        return lines, proc

    def add(path, data):
        with open(path, "ab") as fh:
            fh.write(data)

    flowd.write_bytes(flow(VM, 1, WEB, 443, 999))
    eve.write_bytes(event("tls", VM, 1, WEB, 443, sni="old.example"))
    lines, _ = run()
    check([x["t"] for x in lines] == ["run"], f"the first run replayed history: {lines}")

    # Both directions of one named connection, a flow of another segment, an inbound one, a torn tail.
    torn = flow(VM, 5555, "192.0.2.77", 80, 50)
    add(eve, event("tls", VM, 40000, WEB, 443, sni="Example.ORG.") + event("tls", "10.10.60.2", 1, WEB, 443, "vtnet2", sni="work.example")
        + event("quic", WEB, 443, VM, 40001, sni="quic.example") + event("tls", VM, 40002, WEB, 443)
        + event("tls", SHARED, 40009, WEB, 443, "vtnet6", sni="shared.example")
        + event("http", VM, 40003, WEB, 80, hostname='evil"},{"t":"run\n<b>') + b'{"in_iface":"vtnet5","event_ty')
    add(flowd, flow(VM, 40000, WEB, 443, 1000, packets=3) + flow(WEB, 443, VM, 40000, 9000, packets=8)
        + flow("10.10.60.2", 1, WEB, 443, 7) + flow("100.64.0.9", 50000, VM, 41641, 60, proto=17)
        + flow(VM, 0, WEB, 0, 84, proto=1) + torn[:20])
    lines, _ = run()
    flows = {(x["peer"], x["proto"], x["port"]): x for x in lines if x["t"] == "flow"}
    check(len(flows) == 3, f"expected 3 flow lines: {list(flows)}")
    web = flows.get((WEB, "tcp", 443), {})
    check((web.get("up"), web.get("down"), web.get("up_pkts"), web.get("down_pkts"), web.get("name"), web.get("side"),
           web.get("records")) == (1000, 9000, 3, 8, "example.org", "peer", 2), f"the web flow is wrong: {web}")
    inbound = flows.get(("100.64.0.9", "udp", 41641), {})
    check((inbound.get("up"), inbound.get("down"), inbound.get("side")) == (0, 60, "vm"), f"the inbound flow is wrong: {inbound}")
    check(flows.get((WEB, "icmp", 0), {}).get("up") == 84, "icmp is missing")
    names = {(x["name"], x["via"]) for x in lines if x["t"] == "site"}
    check(("example.org", "tls") in names and ("quic.example", "quic") in names and ("shared.example", "tls") in names, f"site names: {names}")
    check(not any("work" in n for n, _ in names), "a name of another segment was logged")
    check(all(re.fullmatch(r"[a-z0-9._:-]+", n) for n, _ in names), f"a hostile name got through: {names}")
    check(len(names) == 4, f"an event with no name was logged: {names}")
    check(lines[-1]["t"] == "run" and lines[-1]["records"] == 5, f"the last line is not the run line: {lines[-1]}")

    # The firewall's own addresses are in the lease subnets: its DNS replies belong to the VM that asked.
    add(flowd, torn[20:] + flow(VM, 3333, "10.10.90.1", 53, 60, proto=17) + flow("10.10.90.1", 53, VM, 3333, 200, proto=17)
        + flow(SHARED, 3333, "10.10.100.1", 53, 70, proto=17) + flow("10.10.100.1", 53, SHARED, 3333, 300, proto=17))
    lines, _ = run()
    dns = [(x["vm"], x["peer"], x["port"], x["up"], x["down"]) for x in lines if x["t"] == "flow" and x["proto"] == "udp"]
    check(sorted(dns) == [(SHARED, "10.10.100.1", 53, 70, 300), (VM, "10.10.90.1", 53, 60, 200)], f"the firewall counts as a leased VM: {dns}")

    # The torn records are completed, then both logs rotate and go on in new files.
    add(flowd, torn + flow(VM, 40009, WEB, 443, 11))
    flowd.rename(tmp / "logs" / "flowd.log.000001")
    flowd.write_bytes(flow(WEB, 443, VM, 40001, 500))
    eve.rename(tmp / "logs" / "eve.json.0")
    eve.write_bytes(event("tls", VM, 40009, WEB, 443, sni="late.example"))
    lines, _ = run()
    got = {(x["name"], x["up"], x["down"]) for x in lines if x["t"] == "flow"}
    check(got == {("", 50, 0), ("late.example", 11, 0), ("quic.example", 0, 500)},
          f"across a rotation: {got}")
    lines, _ = run()
    check(len(lines) == 1, f"the same records were read twice: {lines}")

    flowd.write_bytes(flow(VM, 3, WEB, 22, 5))  # truncated in place, shorter than before
    os.truncate(flowd, len(flow(VM, 3, WEB, 22, 5)))
    state = json.loads((tmp / "state" / "state.json").read_text())
    check(state["flowd"][1] > 0, "no position was kept")
    state["flowd"][1] = 10 ** 6
    (tmp / "state" / "state.json").write_text(json.dumps(state))
    lines, _ = run()
    check([x["up"] for x in lines if x["t"] == "flow"] == [5], f"after a truncation: {lines}")

    add(flowd, b"".join(flow(VM, 50000, f"198.51.{i // 250}.{i % 250 + 1}", 443, i + 1) for i in range(1000)))
    lines, _ = run()
    many = [x for x in lines if x["t"] == "flow"]
    check(len(many) == 401 and sum(x["up"] for x in many) == 500500 and many[-1]["peer"] == "other",
          f"the cap lost traffic: {len(many)} lines, {sum(x['up'] for x in many)} bytes")
    check(lines[-1]["flows_cut"] == 600, f"flows_cut is {lines[-1].get('flows_cut')}")
    check(max(len(json.dumps(x)) for x in lines) < 900, "a line is too long for syslog")

    lines, proc = run(expect=1, LEASEFLOWS_FLOWD_LOG=str(tmp / "missing"))
    check(not lines, "a failed run wrote the run line, so the dead-man rule would stay quiet")

    for path in (flowd, eve):
        os.utime(path, (1, 1))
        lines, _ = run()
        check([x["t"] for x in lines] == ["stale"], f"{path.name} lost its writer and the heartbeat went on: {lines}")
        os.utime(path)
    before = (tmp / "state" / "state.json").read_text()
    _, proc = run(LEASEFLOWS_STDOUT="1")
    check(proc.stdout.strip().splitlines()[-1].startswith('{"t":"run",'), "the preview does not end with the run line")
    check((tmp / "state" / "state.json").read_text() == before, "the preview moved the position")

    # --- installer, in a scratch tree with stand-ins for the firewall's commands ---
    fw = tmp / "fw"
    for d in ("usr/local/sbin", "usr/local/opnsense/service/conf/actions.d", "usr/local/etc/inc/plugins.inc.d",
              "usr/local/opnsense/mvc", "var/db/leaseflows"):
        (fw / d).mkdir(parents=True)
    bin_ = tmp / "bin"
    bin_.mkdir()
    for name in ("service", "configctl", "php"):
        (bin_ / name).write_text(f'#!/bin/sh\necho "{name} $*" >> "{tmp}/calls"\n')
        (bin_ / name).chmod(0o755)
    # leaseflows.py runs with the firewall's interpreter path: use this one
    ship = tmp / "ship"
    ship.mkdir()
    for f in SRC.iterdir():
        if f.is_file():
            (ship / f.name).write_text(f.read_text().replace("#!/usr/local/bin/python3", "#!" + sys.executable))

    def install(*args):
        (tmp / "calls").write_text("")
        p = subprocess.run(["sh", str(ship / "install.sh"), *args], capture_output=True, text=True, timeout=60,
                           env={**env, "LEASEFLOWS_ROOT": str(fw), "PATH": f"{bin_}:{os.environ['PATH']}"})
        return p, (tmp / "calls").read_text(), sorted(str(f.relative_to(fw)) for f in fw.rglob("*") if f.is_file())

    p, calls, files = install()
    check(p.returncode == 0 and not calls and not files, f"the dry run did something: {p.stderr} {calls} {files}")
    p, calls, files = install("--apply")
    check(p.returncode == 0, "install --apply failed: " + p.stdout[-300:] + p.stderr[-300:])
    check(files == ["usr/local/etc/inc/plugins.inc.d/leaseflows.inc",
                    "usr/local/opnsense/service/conf/actions.d/actions_leaseflows.conf",
                    "usr/local/sbin/leaseflows.py"], f"installed files: {files}")
    order = [calls.find(x) for x in ("service configd restart", "log-settings.php --apply", "add-leaseflows-cron.php apply",
                                     "configctl cron restart")]
    check(-1 not in order and order == sorted(order), f"install order: {calls}")
    p, calls, files = install("--uninstall")
    check(p.returncode == 0 and not calls and len(files) == 3, "the uninstall dry run did something")
    p, calls, files = install("--uninstall", "--apply")
    check(p.returncode == 0 and not files and "log-settings.php --revert --apply" in calls
          and "add-leaseflows-cron.php remove" in calls, f"uninstall: {p.stderr} {files} {calls}")

# --- names that must agree --------------------------------------------------------------------
script = (SRC / "leaseflows.py").read_text()
inc = (SRC / "leaseflows.inc").read_text()
settings = (SRC / "log-settings.php").read_text()
alloy = (ROOT / "ansible/roles/alloy_collector/templates/config.alloy.j2").read_text()
wiring = (ROOT / "security/docs/wiring/index.md").read_text()
check('syslog.openlog("leaseflow")' in script, "the script does not log as leaseflow")
check("function leaseflows_syslog()" in inc and "['leaseflow'] = ['facility' => ['leaseflow']]" in inc,
      "leaseflows.inc does not register leaseflow (the function name must be the file name plus _syslog)")
check("const PROGRAM = 'leaseflow';" in settings, "log-settings.php forwards another program")
check("|leaseflow)$" in alloy, "Alloy does not give leaseflow its own job")
check("command:/usr/local/sbin/leaseflows.py" in (SRC / "actions_leaseflows.conf").read_text(), "the action runs something else")
check("'leaseflows run'" in (SRC / "add-leaseflows-cron.php").read_text(), "the cron job calls another action")
for f in SRC.iterdir():
    if f.is_file():
        check(f"`{f.name}`" in wiring or f.name == "install.sh", f"wiring/index.md does not name {f.name}")
        check(chr(0x2014) not in f.read_text(), f"{f.name} has an em dash")

if errors:
    print("\n".join("FAIL " + e for e in errors))
    sys.exit(1)
print("ok: leaseflows")
