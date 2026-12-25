#!/usr/bin/env python3
"""Test the router syslog listener of roles/alloy_collector (TP-Link ER605).

Run from anywhere (needs jinja2 and pyyaml, both ship with ansible-core):

    python3 -I ansible/tests/alloy-router-syslog-test.py

Layer one renders config.alloy.j2 with jinja2 the way Ansible does and checks:
  * no router listener unless alloy_router_syslog_port is set (the default
    config and an empty port render none)
  * the listener binds alloy_router_syslog_address:port, uses udp and the
    chosen syslog_format, and the config never contains 0.0.0.0 for it
  * the only labels are the static set (job, source, host, role) plus `level`
    from __syslog_message_severity, allowed only for the eight RFC names
  * raw keeps the same pipeline (the listener still reads the PRI header)
  * the tasks assert refuses an empty or wildcard address, and group_vars/central
    sets 514 on 10.10.0.129, and a port below 1024 (only) gets the
    CAP_NET_BIND_SERVICE drop-in
  * alloy.env.j2 enables the experimental stability level only for raw

Layer two (needs the `alloy` binary; skipped, loudly, without it) runs
`alloy validate` and `alloy fmt` on every variant, starts Alloy, sends UDP
datagrams to it and reads what it pushes to a fake Loki:
  * RFC 3164 lines are stored with the static labels and `level`
  * all eight PRI severities map to the eight names, in rfc3164 and raw, and
    a hostile hostname or app name never becomes a label
  * a header-less "<PRI> text" line (what the older TP-Link router sent) is
    dropped under rfc3164 and kept, with level, under raw
"""
import importlib.util
import pathlib
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

import jinja2
import yaml

HERE = pathlib.Path(__file__).resolve().parent
ANSIBLE = HERE.parent
ROLE = ANSIBLE / "roles" / "alloy_collector"
# The eight RFC 5424 severities as Alloy 1.22 spells them in __syslog_message_severity
# (measured: the short names emerg, crit, err and info never occur).
SEVERITIES = ["emergency", "alert", "critical", "error", "warning", "notice", "informational", "debug"]
errors = []


def check(cond, msg):
    if not cond:
        errors.append(msg)


def load_helpers():
    """FakeLoki, free_port and the Loki push decoder from the firewall test."""
    spec = importlib.util.spec_from_file_location("fwtest", HERE / "alloy-firewall-syslog-test.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def env():
    e = jinja2.Environment(undefined=jinja2.StrictUndefined, trim_blocks=True, keep_trailing_newline=True)
    e.filters["bool"] = lambda v: v if isinstance(v, bool) else str(v).lower() in ("1", "true", "yes")
    e.filters["to_json"] = lambda v: str(v)
    e.filters["regex_replace"] = lambda v, p, r="": re.sub(p, r, str(v))
    return e


def render_router(**over):
    """Only the router block: from its marker to the extra-scrape-target loop."""
    text = (ROLE / "templates" / "config.alloy.j2").read_text()
    start = text.index("{% if alloy_router_syslog_port")
    end = text.index("{% for t in alloy_extra_scrape_targets")
    variables = {"alloy_router_syslog_port": "", "alloy_router_syslog_address": "",
                 "alloy_router_syslog_format": "rfc3164"}
    variables.update(over)
    return env().from_string(text[start:end]).render(**variables)


def defaults():
    return yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())


def test_text():
    d = defaults()
    check(d["alloy_router_syslog_port"] == "", "alloy_router_syslog_port must default to empty (off)")
    check(d["alloy_router_syslog_address"] == "", "alloy_router_syslog_address must default to empty")
    check(d["alloy_router_syslog_format"] == "rfc3164", "alloy_router_syslog_format must default to rfc3164")

    full = (ROLE / "templates" / "config.alloy.j2").read_text()
    check("0.0.0.0:{{ alloy_router" not in full and "0.0.0.0" not in render_router(
        alloy_router_syslog_port=514, alloy_router_syslog_address="10.10.0.129"),
          "the router listener must not contain 0.0.0.0")

    off = render_router()
    check("loki.source.syslog" not in off and "er605" not in off, "an empty port still renders a router listener")
    check("loki.source.syslog" not in render_router(alloy_router_syslog_port=""), "empty port renders a listener")

    on = render_router(alloy_router_syslog_port=514, alloy_router_syslog_address="10.10.0.129")
    check('address       = "10.10.0.129:514"' in on, "the listener does not bind the configured address and port")
    check('protocol      = "udp"' in on, "the listener is not udp")
    check('syslog_format = "rfc3164"' in on, "the listener does not use the chosen syslog_format")
    check('labels        = {job = "er605-syslog", source = "er605", host = "er605", role = "router"}' in on,
          "the listener labels are not exactly the static set")
    check("loki.process" not in on and "forward_to    = [loki.write.central.receiver]" in on,
          "rfc3164 should forward straight to loki.write.central")
    check("{{" not in on and "{%" not in on, "the router block left template syntax in the output")

    # The relabel: level only, only from the severity, only the eight names.
    relabel = re.search(r'loki\.relabel "router_syslog" \{(.*?)\n\}\n', on, re.S)
    check(relabel is not None, "no loki.relabel router_syslog")
    if relabel:
        body = relabel.group(1)
        check(body.count("rule {") == 1, "the router relabel has more than one rule")
        check('source_labels = ["__syslog_message_severity"]' in body, "level is not read from the severity")
        check('target_label  = "level"' in body, "the rule does not write level")
        m = re.search(r'regex\s*=\s*"\^\(([^)]*)\)\$"', body)
        check(m is not None and m.group(1).split("|") == SEVERITIES,
              "level is not anchored to the eight RFC severity names")
        check("action" not in body.replace("source_labels", ""), "the relabel uses an action (labelmap would copy everything)")
    check("__syslog_message_app_name" not in on and "__syslog_message_hostname" not in on and
          "__syslog_message_msg" not in on, "a router label is built from free text")

    # The other formats.
    r5424 = render_router(alloy_router_syslog_port=514, alloy_router_syslog_address="10.10.0.129",
                          alloy_router_syslog_format="rfc5424")
    check('syslog_format = "rfc5424"' in r5424, "rfc5424 is not rendered")
    raw = render_router(alloy_router_syslog_port=514, alloy_router_syslog_address="10.10.0.129",
                        alloy_router_syslog_format="raw")
    check('syslog_format = "raw"' in raw and "loki.process" not in raw and "forward_to    = [loki.write.central.receiver]" in raw,
          "raw is not wired straight to loki.write.central")
    for text, name in ((on, "rfc3164"), (r5424, "rfc5424"), (raw, "raw")):
        check("0.0.0.0" not in text and "[::]" not in text, name + ": wildcard bind rendered")

    # Role guards.
    tasks = (ROLE / "tasks" / "main.yml").read_text()
    check("alloy_router_syslog_address" in tasks and "!= '0.0.0.0'" in tasks and "ansible.builtin.assert" in tasks,
          "tasks/main.yml does not assert on the router listener address")
    check("is match('^([0-9]{1,3}" in tasks, "tasks/main.yml does not require an IPv4 address (empty and :: fail)")
    envfile = (ROLE / "templates" / "alloy.env.j2").read_text()
    e = env()
    for fmt, flag in (("rfc3164", False), ("raw", True)):
        out = e.from_string(envfile).render(alloy_listen_addr="127.0.0.1:12345", alloy_gomemlimit_effective_mib=96,
                                            alloy_config_path="/c", monitor_hostname="h", monitor_role="r",
                                            prometheus_remote_write_url="u", loki_write_url="l",
                                            collector_basic_auth_required=False, alloy_router_syslog_port=514,
                                            alloy_router_syslog_format=fmt)
        check(("--stability.level=experimental" in out) == flag,
              fmt + ": experimental stability flag " + ("missing" if flag else "present"))
    out = e.from_string(envfile).render(alloy_listen_addr="x", alloy_gomemlimit_effective_mib=0, alloy_config_path="/c",
                                        monitor_hostname="h", monitor_role="r", prometheus_remote_write_url="u",
                                        loki_write_url="l", collector_basic_auth_required=False,
                                        alloy_router_syslog_port="", alloy_router_syslog_format="raw")
    check("--stability" not in out, "the experimental flag is set although the router listener is off")

    central = (ANSIBLE / "inventory" / "group_vars" / "central" / "main.yml").read_text()
    gv = yaml.safe_load(central)
    check(gv.get("alloy_router_syslog_port") == 514, "group_vars/central does not set alloy_router_syslog_port: 514")

    # The low-port drop-in: the derived flag is true only for a set port below
    # 1024, and the tasks write the drop-in on it and remove it otherwise.
    role_defaults = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
    flag = role_defaults.get("alloy_router_syslog_low_port", "")
    for port, want in ((514, "True"), ("514", "True"), (1023, "True"), (1024, "False"), (5515, "False"), ("", "False")):
        got = env().from_string(flag).render(alloy_router_syslog_port=port).strip()
        check(got == want, f"alloy_router_syslog_low_port for port {port!r} is {got!r}, want {want}")
    check("AmbientCapabilities=CAP_NET_BIND_SERVICE\n" in tasks and "30-bind-low-port.conf" in tasks,
          "tasks/main.yml does not write the CAP_NET_BIND_SERVICE drop-in")
    block = tasks.split("- name: Let Alloy bind the router syslog port below 1024")[-1].split("- name: Remove the low-port drop-in")[0]
    caps = [l.strip() for l in block.splitlines() if "Capabilit" in l or "User=" in l]
    check(caps == ["AmbientCapabilities=CAP_NET_BIND_SERVICE"],
          f"the low-port drop-in must grant CAP_NET_BIND_SERVICE and nothing else, has {caps}")
    check("when: alloy_router_syslog_low_port | bool" in tasks and "when: not (alloy_router_syslog_low_port | bool)" in tasks,
          "the low-port drop-in is not tied to alloy_router_syslog_low_port both ways")
    check(gv.get("alloy_router_syslog_address") == "10.10.0.129", "group_vars/central does not bind 10.10.0.129")
    check(gv.get("alloy_router_syslog_format") == "raw",
          "group_vars/central must set alloy_router_syslog_format: raw (the ER605's lines are not RFC 3164 to Alloy)")
    check(gv.get("alloy_syslog_listener_port") == 5514, "the firewall listener port changed")


def alloy_binary():
    for c in ("/usr/bin/alloy", "/usr/local/bin/alloy"):
        if pathlib.Path(c).exists():
            return c
    return None


def test_alloy():
    binary = alloy_binary()
    if binary is None:
        print("SKIPPED the Alloy run: needs the alloy binary")
        return
    fw = load_helpers()
    loki = fw.FakeLoki()
    port = fw.free_port()
    http_port = fw.free_port()
    procs = []
    with tempfile.TemporaryDirectory() as tmp:
        tmp = pathlib.Path(tmp)
        try:
            for fmt in ("rfc3164", "rfc5424", "raw"):
                cfg = render_router(alloy_router_syslog_port=port, alloy_router_syslog_address="127.0.0.1",
                                    alloy_router_syslog_format=fmt)
                cfg += ('\nloki.write "central" {\n  endpoint {\n    url = "http://127.0.0.1:' + str(loki.port)
                        + '/loki/api/v1/push"\n  }\n}\n')
                f = tmp / (fmt + ".alloy")
                f.write_text(cfg)
                flags = ["--stability.level=experimental"] if fmt == "raw" else []
                v = subprocess.run([binary, "validate"] + flags + [str(f)], capture_output=True, text=True)
                check(v.returncode == 0, fmt + ": alloy validate failed: " + (v.stdout + v.stderr).strip()[-500:])
                ft = subprocess.run([binary, "fmt", str(f)], capture_output=True, text=True)
                check(ft.returncode == 0, fmt + ": alloy fmt failed: " + (ft.stdout + ft.stderr).strip()[-500:])

            for fmt in ("rfc3164", "raw"):
                loki.entries.clear()
                flags = ["--stability.level=experimental"] if fmt == "raw" else []
                log = open(tmp / (fmt + ".log"), "w")
                proc = subprocess.Popen(
                    [binary, "run", "--server.http.listen-addr=127.0.0.1:" + str(http_port),
                     "--storage.path=" + str(tmp / ("data-" + fmt)), "--disable-reporting"] + flags
                    + [str(tmp / (fmt + ".alloy"))],
                    stdout=log, stderr=subprocess.STDOUT, env={"PATH": "/usr/bin:/bin", "HOME": str(tmp)})
                procs.append(proc)
                if not ready(http_port, proc):
                    check(False, fmt + ": alloy did not get ready: " + (tmp / (fmt + ".log")).read_text()[-500:])
                    continue
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                # The header-less line goes first: Alloy reads one socket in order, so once
                # a later line is stored, a missing D was dropped, not late.
                msgs = [b"<134>D-headerless-info"] + [  # no timestamp or host
                    ("<%d>Nov 29 12:00:00 h a: S%d-sev" % (128 + i, i)).encode() for i in range(8)] + [
                    b"<134>Nov 29 12:00:00 ER605 pppd[1]: A-3164-info",          # facility 16 severity 6
                    b"<131>Nov 29 12:00:00 ER605 kernel: B-3164-err",            # severity 3
                    b"<191>Nov 29 12:00:00 evil-host evil-app[9]: C-3164-debug",  # hostile host and app name
                ]
                for m in msgs:
                    s.sendto(m, ("127.0.0.1", port))
                    time.sleep(0.2)
                wanted = {"A", "B", "C"} | {"S%d" % i for i in range(8)} | ({"D"} if fmt == "raw" else set())
                deadline = time.time() + 30
                while time.time() < deadline and not wanted <= set(tags(loki.snapshot())):
                    time.sleep(0.2)
                check_entries(fmt, loki.snapshot())
                proc.kill()
                proc.wait()
        finally:
            for p in procs:
                if p.poll() is None:
                    p.kill()
                    p.wait()
            loki.close()


def ready(http_port, proc, seconds=60):
    """Whether Alloy reports ready, which it does once its components run."""
    deadline = time.time() + seconds
    while time.time() < deadline and proc.poll() is None:
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/-/ready" % http_port, timeout=2):
                return True
        except OSError:
            time.sleep(0.2)
    return False


def tags(entries):
    """Labels of each stored test line, by the tag the line starts with."""
    by = {}
    for labels, line in entries:
        m = re.search(r"([A-DS][0-9]?)-[\w-]+", line)
        if m:
            by[m.group(1)] = labels
    return by


def check_entries(fmt, entries):
    by = tags(entries)
    static = {"job": "er605-syslog", "source": "er605", "host": "er605", "role": "router"}
    for tag, level in (("A", "informational"), ("B", "error"), ("C", "debug")):
        lbl = by.get(tag)
        check(lbl is not None, fmt + ": line " + tag + " was not stored")
        if lbl is None:
            continue
        check(lbl.get("level") == level, fmt + ": line " + tag + " has level=" + str(lbl.get("level")) + ", expected " + level)
        got = {k: v for k, v in lbl.items() if k not in ("level",)}
        check(got == static, fmt + ": line " + tag + " labels are not exactly the static set plus level: " + str(lbl))
    for i, name in enumerate(SEVERITIES):
        lbl = by.get("S" + str(i))
        check(lbl is not None and lbl.get("level") == name,
              fmt + ": PRI severity " + str(i) + " gave " + str(lbl and lbl.get("level")) + ", expected " + name)
    d = by.get("D")
    if fmt == "raw":
        check(d is not None and d.get("level") == "informational", fmt + ": the header-less line was not kept with level=informational: " + str(d))
    else:
        check(d is None, fmt + ": expected the header-less line to be dropped by the rfc3164 parser (documented behaviour)")
    for tag, lbl in by.items():
        check(set(lbl) <= set(static) | {"level"}, fmt + ": unexpected label keys on " + tag + ": " + str(sorted(lbl)))
        check(lbl.get("level", "debug") in SEVERITIES, fmt + ": level outside the eight names on " + tag)


def main():
    test_text()
    test_alloy()
    if errors:
        for e in errors:
            print("FAIL: " + e)
        return 1
    print("ok: the router syslog listener is off by default, UDP, bound to one address, static labels plus level only")
    return 0


if __name__ == "__main__":
    sys.exit(main())
