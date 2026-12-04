#!/usr/bin/env python3
"""Property tests (Hypothesis) for the security module's Python and shell logic.

Needs `hypothesis` and `pyyaml`. Run it through ./properties-test.sh, which uses the host's
hypothesis when there is one and otherwise runs this file in a python:3.12-slim
container (nothing is installed on the host and nothing is written into the
checkout).

    ./tests/properties-test.sh        # PROP_EXAMPLES=N changes the example count

SECURITY_DIR_UNDER_TEST points the test at another copy of the module (used to
run it against the code before a fix).

What is checked, and the bug or gap each one guards:

  * wazuh-vd-tmp-cleanup (the script embedded in configure-sec-wazuh-cleanup.sh):
    for any tree of files, ages and retention, exactly the rotated alert archives
    older than the retention at depth 3 or more are deleted, live alerts and every
    other file are never touched, a dry run deletes nothing, 0 keeps everything,
    and no empty directory is left behind. (PR #46: "retention did not delete":
    the nightly cleanup never removed rotated archives.)  The feed scratch
    half has the same property with the age floor in minutes.
  * install/_configure.py, which the Wazuh and CrowdSec installers call:
      - for any CrowdSec config and credentials file, including an empty or comment-only one, the
        result listens with TLS, trusts the CA, carries the URL, never skips verification, keeps every
        other setting, keeps the file mode, leaves no temporary file and is idempotent (45188d3: an
        empty file loaded as None and the installer crashed); a URL that is not plain https, or has
        credentials in it, changes nothing;
      - for any ossec.conf with several blocks, comments, unrelated settings and repeated or wrong
        enrollment keys, every <auth> block gets the five enrollment settings, nothing else changes,
        and a second run changes nothing; no <ossec_config> at all is refused and the file untouched;
      - the enrollment password is accepted only at 20 characters or more with no whitespace.
  * segflows.py (inter-segment accounting on the firewall, PR #55):
      - one accounting run and any series of work-capped runs book the same
        bytes, packets and flows per segment pair and per host pair, so the cap
        never loses or doubles a second of records;
      - a flow exported by two capture nodes counts once, at the larger of the
        two records; records that are not twins both count;
      - records at or before the last position and after the cutoff are never counted;
      - hour and day buckets are the IST ones and contain the instant;
      - address classification: no subnet rule is shadowed by an earlier one,
        the firewall's own addresses win, garbage never raises;
      - the per-pair host ledger is trimmed to exactly the largest rows;
      - the textfile output stays valid exposition text for any label value;
      - rotated logs are read oldest first; a damaged state file never raises
        and is set aside.
"""
import importlib.util
import json
import os
import pathlib
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from hypothesis import HealthCheck, assume, given, settings, strategies as st

HERE = pathlib.Path(__file__).resolve().parent
SEC = pathlib.Path(os.environ.get("SECURITY_DIR_UNDER_TEST", HERE.parent)).resolve()
PROFILE = settings(max_examples=int(os.environ.get("PROP_EXAMPLES", "100")), deadline=None, database=None,
                   suppress_health_check=list(HealthCheck))

# ------------------------------------------------------------------ segflows

_scratch = tempfile.mkdtemp(prefix="segflows-prop-")
os.environ.update(SEGFLOWS_DIR=_scratch, SEGFLOWS_PROM_DIR=_scratch, SEGFLOWS_FLOWD_LOG=os.path.join(_scratch, "flowd.log"))
_spec = importlib.util.spec_from_file_location("segflows", SEC / "opnsense" / "segflows" / "segflows.py")
sf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sf)

CAPTURED = {"vtnet1", "vtnet2", "vtnet3"}
IF_NAMES = {0: "vtnet0", 1: "vtnet1", 2: "vtnet2", 3: "vtnet3"}
POOL = {"LAN": "10.10.50.5", "TENANT": "10.10.60.5", "DMZ": "10.10.70.5", "INTERNET": "8.8.8.8", "TAILNET": "100.64.0.5",
        "HOME": "192.168.1.5", "LAB": "10.10.80.5"}
LAST_RECV, CUTOFF = 500, 3000


class FakeInterfaces:
    def if_device(self, idx):
        return IF_NAMES[idx]


def parser_for(records):
    class FakeFlowParser:
        def __init__(self, filename, last_recv):
            pass

        def __iter__(self):
            return iter(records)
    return FakeFlowParser


def rec(sec, src, dst, i_in, i_out, b, p, sport, fend=None, proto=6):
    return {"recv_sec": sec, "if_ndx_in": i_in, "if_ndx_out": i_out, "src_addr": src, "dst_addr": dst, "src_port": sport,
            "dst_port": 443, "protocol": proto, "octets": b, "packets": p, "flow_end": sec if fend is None else fend}


@st.composite
def traffic(draw):
    """(records sorted by time, expected counters per segment pair) for flows with unique 5-tuples."""
    records, want = [], {}
    sec = 1000
    n = draw(st.integers(1, 8))
    for i in range(n):
        kind = draw(st.sampled_from(["single", "uncaptured", "twin", "twin", "same_if_twice"]))
        s_seg, d_seg = draw(st.sampled_from(sorted(POOL))), draw(st.sampled_from(sorted(POOL)))
        src, dst = POOL[s_seg], POOL[d_seg]
        sec += draw(st.integers(0, 4))
        b1, b2 = draw(st.integers(0, 5000)), draw(st.integers(0, 5000))
        p1, p2 = draw(st.integers(0, 50)), draw(st.integers(0, 50))
        sport = 20000 + i
        key = f"{s_seg}|{d_seg}"
        c = want.setdefault(key, [0, 0, 0])
        if kind == "single":
            i_in, i_out = draw(st.sampled_from([(1, 2), (2, 1), (3, 1), (1, 0), (0, 2)]))
            records.append(rec(sec, src, dst, i_in, i_out, b1, p1, sport))
            c[0] += b1; c[1] += p1; c[2] += 1
        elif kind == "uncaptured":
            records.append(rec(sec, src, dst, 0, 0, b1, p1, sport))
            c[0] += b1; c[1] += p1; c[2] += 1
        elif kind == "twin":
            i_in, i_out = draw(st.sampled_from([(1, 2), (2, 1), (3, 1), (2, 3)]))
            sec2 = sec + draw(st.integers(0, 6))
            fend = sec + draw(st.integers(0, 3))
            fend2 = fend + draw(st.sampled_from([0, 1, 2]))  # within TWIN_TOLERANCE
            records.append(rec(sec, src, dst, i_in, i_out, b1, p1, sport, fend))
            records.append(rec(sec2, src, dst, i_in, i_out, b2, p2, sport, fend2))
            c[0] += max(b1, b2); c[1] += max(p1, p2); c[2] += 1
        else:  # same in and out interface: not a routed flow between two nodes, so no twin
            records.append(rec(sec, src, dst, 1, 1, b1, p1, sport))
            records.append(rec(sec + 1, src, dst, 1, 1, b2, p2, sport))
            c[0] += b1 + b2; c[1] += p1 + p2; c[2] += 2
    records.sort(key=lambda r: r["recv_sec"])  # stable: a twin keeps its order
    stale = [rec(draw(st.integers(1, LAST_RECV)), POOL["LAN"], POOL["DMZ"], 1, 3, 999, 9, 1) for _ in range(draw(st.integers(0, 2)))]
    future = [rec(CUTOFF + draw(st.integers(1, 50)), POOL["LAN"], POOL["DMZ"], 1, 3, 999, 9, 2) for _ in range(draw(st.integers(0, 2)))]
    future.sort(key=lambda r: r["recv_sec"])
    return sorted(stale, key=lambda r: r["recv_sec"]) + records + future, want, len(records)


def scan(records, cap, last_recv=LAST_RECV, state=None):
    sf.MAX_RECORDS = cap
    state = state or {"counters": {}, "pending": {}, "newest_recv": 0}
    files = [("flowd.log", 1, 10 ** 9)]
    return sf._scan_once(files, last_recv, CUTOFF, parser_for(records), FakeInterfaces(), sf.Classifier(set()), CAPTURED, state)


def drive(records, cap):
    """Repeat capped runs the way run_once does, until one finishes without being capped."""
    state = {"counters": {}, "pending": {}, "newest_recv": 0}
    last, hourly, hosts, runs = LAST_RECV, {}, {}, 0
    while True:
        runs += 1
        assert runs < 500, "capped runs do not converge"
        counters, pending, h, x, n, newest, done_to, stop = scan(records, cap, last, state)
        for k, v in h.items():
            a = hourly.setdefault(k, [0, 0, 0])
            a[:] = [a[i] + v[i] for i in range(3)]
        for k, v in x.items():
            a = hosts.setdefault(k, [0, 0, 0])
            a[:] = [a[i] + v[i] for i in range(3)]
        if done_to is None:
            done_to = last
        # the pruning _run_locked applies between runs
        pending = {k: [e for e in v if e[0] > done_to - sf.TWIN_WINDOW] for k, v in pending.items()}
        state.update(counters=counters, pending={k: v for k, v in pending.items() if v}, newest_recv=newest)
        last = done_to
        if not stop:
            return state["counters"], hourly, hosts, runs


class Accounting(unittest.TestCase):
    @PROFILE
    @given(traffic())
    def test_one_run_counts_each_flow_once_at_the_larger_twin(self, t):
        records, want, n_valid = t
        counters, pending, hourly, hosts, n, newest, done_to, stop = scan(records, 10 ** 9)
        self.assertEqual(counters, want)
        self.assertEqual((n, stop, done_to), (n_valid, False, CUTOFF), "stale and future records must be ignored")
        by_pair = {}
        for (hour, s, d), v in hourly.items():
            a = by_pair.setdefault(f"{s}|{d}", [0, 0, 0])
            a[:] = [a[i] + v[i] for i in range(3)]
        self.assertEqual(by_pair, want, "the hourly ledger must equal the counters")

    @PROFILE
    @given(traffic(), st.integers(1, 6))
    def test_capped_runs_neither_lose_nor_double_a_second(self, t, cap):
        """Run cap: any cap gives the same totals as one run, including a twin split across two runs."""
        records, want, _ = t
        counters, hourly, hosts, runs = drive(records, cap)
        one = scan(records, 10 ** 9)
        self.assertEqual(counters, one[0])
        self.assertEqual(hourly, one[2])
        self.assertEqual(hosts, one[3])

    @PROFILE
    @given(traffic())
    def test_a_second_is_never_split_between_two_runs(self, t):
        records, _, _ = t
        for cap in range(1, 5):
            _, _, _, _, n, _, done_to, stop = scan(records, cap)
            if stop:
                counted = {r["recv_sec"] for r in records if LAST_RECV < r["recv_sec"] <= done_to}
                self.assertTrue(counted)
                # every record up to the stop position was read, none after it
                self.assertEqual(n, len([r for r in records if LAST_RECV < r["recv_sec"] <= done_to]))


class Buckets(unittest.TestCase):
    @PROFILE
    @given(st.integers(0, 4_000_000_000))
    def test_hour_and_day_buckets_contain_the_instant_and_are_ist(self, e):
        h = sf.hour_start(e)
        self.assertLessEqual(h, e)
        self.assertLess(e, h + 3600)
        self.assertEqual((h + sf.IST_OFFSET) % 3600, 0)
        self.assertEqual(sf.hour_start(h), h)
        self.assertEqual(sf.ist_day(h), sf.ist_day(e), "an hour never straddles an IST day")
        self.assertEqual(sf.hour_start(e + 3600), h + 3600)
        import datetime
        want = datetime.datetime.fromtimestamp(e + 19800, datetime.timezone.utc).strftime("%Y-%m-%d")
        self.assertEqual(sf.ist_day(e), want)


class Classification(unittest.TestCase):
    def test_no_subnet_rule_is_shadowed_by_an_earlier_one(self):
        """Exhaustive over SEGMENT_NETS: a rule inside an earlier network can never match."""
        nets = sf.NETS
        for i, (name, net) in enumerate(nets):
            for jname, jnet in nets[:i]:
                if jnet.version == net.version:
                    self.assertFalse(net.subnet_of(jnet), f"{name} {net} is unreachable behind {jname} {jnet}")

    def test_every_rule_classifies_its_own_first_and_last_address_to_itself(self):
        """Exhaustive: the first and last address of each rule map to that rule's segment, unless a more specific earlier rule claims it."""
        c = sf.Classifier(set())
        for name, net in sf.NETS:
            for addr in (net[0], net[-1]):
                got = c.segment(str(addr))
                earlier = [n for n, other in sf.NETS[: sf.NETS.index((name, net))] if other.version == net.version and addr in other]
                self.assertEqual(got, earlier[0] if earlier else name, f"{addr}")

    def test_the_six_homelab_segments_are_not_swallowed_by_broader_ones(self):
        c = sf.Classifier(set())
        for seg, cidr in [("LAN", "10.10.50.9"), ("TENANT", "10.10.60.9"), ("DMZ", "10.10.70.9"), ("LAB", "10.10.80.9"),
                          ("LEASE", "10.10.90.9"), ("HOME", "10.10.1.9"), ("HOME", "192.168.5.5"), ("TAILNET", "100.100.100.100")]:
            self.assertEqual(c.segment(cidr), seg)
        self.assertEqual(c.segment("10.10.51.1"), "PRIVATE")

    def test_every_interface_label_names_a_segment_the_classifier_knows(self):
        known = {n for n, _ in sf.NETS} | {"WAN"}
        self.assertLessEqual(set(sf.INTERFACE_SEGMENT.values()), known)

    @PROFILE
    @given(st.one_of(st.ip_addresses(v=4), st.ip_addresses(v=6)), st.sets(st.ip_addresses(v=4).map(str), max_size=3))
    def test_classification_is_total_stable_and_firewall_wins(self, ip, own):
        c = sf.Classifier(own)
        known = {n for n, _ in sf.NETS} | {"FIREWALL", "INTERNET"}
        got = c.segment(str(ip))
        self.assertIn(got, known)
        self.assertEqual(c.segment(str(ip)), got, "the cache must not change the answer")
        self.assertEqual(sf.Classifier(own).segment(ip.compressed), got)
        if str(ip) in own:
            self.assertEqual(got, "FIREWALL")
        first = next((n for n, net in sf.NETS if net.version == ip.version and ip in net), "INTERNET")
        if str(ip) not in own:
            self.assertEqual(got, first)

    @PROFILE
    @given(st.text(max_size=30))
    def test_garbage_is_internet_and_never_raises(self, s):
        got = sf.Classifier(set()).segment(s)
        self.assertIsInstance(got, str)
        if re.fullmatch(r"[^0-9a-fA-F:.%]*", s) and s:
            self.assertEqual(got, "INTERNET")

    @PROFILE
    @given(st.ip_addresses(v=6), st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=1, max_size=8))
    def test_a_zone_id_does_not_change_the_segment(self, ip, zone):
        c = sf.Classifier(set())
        self.assertEqual(c.segment(f"{ip}%{zone}"), c.segment(str(ip)))

    @PROFILE
    @given(st.sampled_from([6, 17]) | st.sampled_from([1, 47, 50, 58]) | st.integers(0, 255), st.integers(0, 65535), st.integers(0, 65535))
    def test_service_port_is_the_server_side_for_tcp_and_udp_only(self, proto, a, b):
        got = sf.service_port({"protocol": proto, "src_port": a, "dst_port": b})
        self.assertEqual(got, min(a, b) if proto in (6, 17) else 0)
        self.assertEqual(got, sf.service_port({"protocol": proto, "src_port": b, "dst_port": a}))


class Ledger(unittest.TestCase):
    @PROFILE
    @given(st.lists(st.tuples(st.sampled_from(["2026-01-01", "2026-01-02", "2026-01-03"]), st.sampled_from(["LAN", "DMZ"]),
                              st.integers(0, 40), st.integers(0, 10 ** 6)), max_size=60, unique_by=lambda r: r[:3]),
           st.sets(st.sampled_from(["2026-01-01", "2026-01-02", "2026-01-03"])), st.sampled_from(["2026-01-02", "2026-01-03"]))
    def test_trim_keeps_exactly_the_largest_rows_of_the_days_it_is_given(self, rows, days, today):
        keep, work = sf.TOP_KEEP, sf.TOP_WORK
        sf.TOP_KEEP, sf.TOP_WORK = 3, 5
        try:
            tmp = tempfile.mkdtemp(prefix="seg-ledger-")
            db = sf.open_ledger(os.path.join(tmp, "l.sqlite"))
            for day, seg, host, b in rows:
                db.execute("INSERT INTO hosts VALUES (?,?,?,?,?,?,?,?,?,?)", (day, seg, "DMZ", f"10.0.0.{host}", "8.8.8.8", 443, 6, b, 1, 1))
            before = db.execute("SELECT day, src_segment, src_ip, bytes FROM hosts").fetchall()
            if days:
                sf.trim_hosts(db, today, days)
            after = set(db.execute("SELECT day, src_segment, src_ip, bytes FROM hosts").fetchall())
            groups = {}
            for r in before:
                groups.setdefault((r[0], r[1]), []).append(r)
            for (day, seg), members in groups.items():
                kept = [m for m in members if m in after]
                if day not in days:
                    self.assertEqual(len(kept), len(members), "a day that was not asked for must not be touched")
                    continue
                limit = 5 if day == today else 3
                self.assertEqual(len(kept), min(limit, len(members)))
                dropped = [m for m in members if m not in after]
                if kept and dropped:
                    self.assertGreaterEqual(min(k[3] for k in kept), max(d[3] for d in dropped), "kept rows must be the largest")
            db.close()
        finally:
            sf.TOP_KEEP, sf.TOP_WORK = keep, work


def unescape(v):
    out, i = [], 0
    while i < len(v):
        if v[i] == "\\":
            out.append({"\\": "\\", '"': '"', "n": "\n"}[v[i + 1]])
            i += 2
        else:
            out.append(v[i])
            i += 1
    return "".join(out)


class Output(unittest.TestCase):
    @PROFILE
    @given(st.text(max_size=20))
    def test_label_values_round_trip_and_stay_on_one_line(self, v):
        e = sf.esc(v)
        self.assertNotIn("\n", e)
        self.assertEqual(re.sub(r'\\.', "", e).count('"'), 0, "an unescaped quote would end the label early")
        self.assertEqual(unescape(e), v)

    @PROFILE
    @given(st.dictionaries(st.sampled_from(["LAN|DMZ", "TENANT|INTERNET", "HOME|LAN"]),
                           st.tuples(st.integers(0, 10 ** 12), st.integers(0, 10 ** 9), st.integers(0, 10 ** 6)).map(list)),
           st.integers(0, 10 ** 10), st.floats(0, 600, allow_nan=False), st.integers(0, 10 ** 6),
           st.lists(st.text(st.characters(blacklist_categories=("Z", "C")), min_size=1, max_size=8), max_size=3))  # ngctl names are \S+
    def test_textfile_is_valid_exposition_text_with_every_counter(self, counters, now, duration, lag, captured):
        text = sf.render_prom({"counters": counters}, now, duration, lag, captured)
        self.assertTrue(text.endswith("\n"))
        line_re = re.compile(r'^(# (HELP|TYPE) [a-z_]+ .+|[a-z_]+(\{([a-z_]+="([^"\\\n]|\\.)*"(,|(?=\})))*\})? -?[0-9]+(\.[0-9]+)?)$')
        for line in text.splitlines():
            self.assertRegex(line, line_re)
        for key, (b, p, f) in counters.items():
            s, d = key.split("|")
            self.assertIn(f'opnsense_segflow_bytes_total{{src_segment="{s}",dst_segment="{d}"}} {b}', text)
            self.assertIn(f'opnsense_segflow_flows_total{{src_segment="{s}",dst_segment="{d}"}} {f}', text)
        self.assertEqual(text.count("# TYPE opnsense_segflow_bytes_total counter"), 1)


class Logs(unittest.TestCase):
    @PROFILE
    @given(st.sets(st.integers(1, 999999), max_size=8),
           st.sets(st.sampled_from([".bz2", ".000001.gz", ".tmp", "x", ".old", ".000001.bak", "~"]), max_size=4),
           st.booleans())
    def test_rotations_are_read_oldest_first_and_only_flowd_logs_are_read(self, numbers, noise, with_base):
        d = tempfile.mkdtemp(prefix="seg-logs-")
        base = os.path.join(d, "flowd.log")
        names = [f"{base}.{n:06d}" for n in numbers] + ([base] if with_base else [])
        for f in [*names, *(base + s for s in noise)]:
            open(f, "w").close()
        got = sf.log_files(base)
        want = [f"{base}.{n:06d}" for n in sorted(numbers, reverse=True)] + ([base] if with_base else [])
        self.assertEqual(got, want)


class State(unittest.TestCase):
    @PROFILE
    @given(st.one_of(st.binary(max_size=60), st.text(max_size=60).map(str.encode),
                     st.recursive(st.none() | st.booleans() | st.integers() | st.text(max_size=4),
                                  lambda c: st.lists(c, max_size=3) | st.dictionaries(st.text(max_size=4), c, max_size=3),
                                  max_leaves=6).map(lambda v: json.dumps(v).encode())))
    def test_a_damaged_state_file_never_raises_and_is_set_aside(self, content):
        d = pathlib.Path(tempfile.mkdtemp(prefix="seg-state-"))
        p = d / "state.json"
        p.write_bytes(content)
        state = sf.load_state(str(p))
        self.assertEqual({"version", "last_recv", "newest_recv", "counters", "pending"} - set(state), set())
        try:
            parsed = json.loads(content.decode())
        except ValueError:
            parsed = None
            invalid = True
        else:
            invalid = False
        usable = isinstance(parsed, dict) and parsed.get("version") == 1
        if usable:
            self.assertTrue(p.exists())
        else:
            self.assertFalse(p.exists(), "an unusable state file must be moved to state.json.bad")
            self.assertTrue((d / "state.json.bad").exists())
            self.assertEqual(state["last_recv"], 0)


# ---------------------------------------------------------- cleanup script

INSTALLER = (SEC / "install" / "configure-sec-wazuh-cleanup.sh").read_text()
_m = re.search(r"write_file /usr/local/sbin/wazuh-vd-tmp-cleanup <<'EOF'\n(.*?)\nEOF\n", INSTALLER, re.S)
CLEANUP = _m.group(1) + "\n" if _m else None
NOW = None

ARCHIVE_NAMES = ["ossec-alerts-01.json.gz", "ossec-alerts-02.log.gz", "ossec-alerts-03.json", "ossec-archives-01.json.gz",
                 "alerts.json", "alerts.log", "notes.txt"]
DEPTHS = [1, 2, 3, 4]


def touch(path, age_seconds):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x")
    t = __import__("time").time() - age_seconds
    os.utime(path, (t, t))


def run_cleanup(script, env, *args):
    return subprocess.run(["bash", str(script), *args], capture_output=True, text=True, env={"PATH": "/usr/bin:/bin", **env}, timeout=60)


class CleanupScript(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        assert CLEANUP, "could not extract the embedded cleanup script"

    def build(self, files, root_key):
        d = pathlib.Path(tempfile.mkdtemp(prefix="seg-clean-"))
        script = d / "cleanup.sh"
        script.write_text(CLEANUP)
        alerts, tmp = d / "alerts", d / "tmp"
        alerts.mkdir()
        tmp.mkdir()
        return d, script, alerts, tmp

    @PROFILE
    @given(st.lists(st.tuples(st.sampled_from(DEPTHS), st.sampled_from(ARCHIVE_NAMES), st.integers(0, 12)), min_size=1, max_size=14,
                    unique_by=lambda t: t[:2] + (t[2] % 1000,)),
           st.integers(0, 8), st.booleans())
    def test_only_old_rotated_archives_deep_enough_are_deleted(self, files, retention, dry):
        d, script, alerts, tmp = self.build(files, "alerts")
        created, seen_paths = [], set()
        (alerts / "2020" / "01").mkdir(parents=True)  # an empty year/month directory, which a real run removes
        for depth, name, age_units in files:
            rel = pathlib.Path(*[f"d{depth}x{i}" for i in range(depth - 1)]) / name
            path = alerts / rel
            if path in seen_paths:
                continue
            seen_paths.add(path)
            touch(path, age_units * 86400 + 12 * 3600)  # whole days plus 12 h, away from any boundary
            created.append((path, depth, name, age_units))

        def doomed(depth, name, age):
            return retention > 0 and depth >= 3 and re.fullmatch(r"ossec-alerts-.*\.gz", name) and age > retention

        tree_before = sorted(str(q) for q in alerts.rglob("*"))
        p = run_cleanup(script, {"TMP": str(tmp), "ALERTS": str(alerts), "ALERT_RETENTION_DAYS": str(retention)}, *(["--dry-run"] if dry else []))
        self.assertEqual(p.returncode, 0, p.stderr)
        for path, depth, name, age in created:
            should_go = bool(doomed(depth, name, age)) and not dry
            self.assertEqual(path.exists(), not should_go,
                             f"{path.relative_to(alerts)} (age {age} d, retention {retention}, dry={dry}) "
                             f"{'should have been deleted' if should_go else 'must not be deleted'}\n{p.stdout}")
        self.assertEqual((alerts / "2020" / "01").exists(), dry or retention == 0, "empty directories are removed by a real run only")
        if not dry and retention:  # retention 0 skips the whole archive step, directories included
            for dirpath, dirs, fl in os.walk(alerts):
                if pathlib.Path(dirpath) != alerts:
                    self.assertTrue(dirs or fl, f"empty directory left behind: {dirpath}")
        if dry:
            self.assertEqual(sorted(str(q) for q in alerts.rglob("*")), tree_before, "a dry run changed the alerts tree, directories included")
        n_doomed = len([1 for _, depth, name, age in created if doomed(depth, name, age)])
        if retention:
            self.assertIn(f"alert archives: {'would remove' if dry else 'removed'} {n_doomed} file(s) older than {retention} days", p.stdout)
        else:
            self.assertIn("retention disabled", p.stdout)
        if not dry:  # a second run finds nothing more to do and changes nothing
            tree = sorted(str(q) for q in alerts.rglob("*"))
            p2 = run_cleanup(script, {"TMP": str(tmp), "ALERTS": str(alerts), "ALERT_RETENTION_DAYS": str(retention)})
            self.assertEqual(p2.returncode, 0, p2.stderr)
            self.assertEqual(sorted(str(q) for q in alerts.rglob("*")), tree)
            if retention:
                self.assertIn("removed 0 file(s)", p2.stdout)

    @PROFILE
    @given(st.lists(st.tuples(st.sampled_from([1, 2, 3]), st.integers(0, 9)), min_size=1, max_size=10, unique=True),
           st.integers(0, 6), st.booleans())
    def test_feed_scratch_older_than_the_floor_is_deleted_and_fresh_files_stay(self, files, floor_units, dry):
        d, script, alerts, tmp = self.build(files, "tmp")
        created = []
        for i, (depth, age_units) in enumerate(files):
            path = tmp / pathlib.Path(*[f"u{depth}x{k}" for k in range(depth - 1)]) / f"f{i}.sst"
            touch(path, age_units * 600 + 300)  # units of ten minutes plus five, away from the minute rounding
            created.append((path, depth, age_units))
        p = run_cleanup(script, {"TMP": str(tmp), "ALERTS": str(alerts), "MIN_AGE_MIN": str(floor_units * 10)}, *(["--dry-run"] if dry else []))
        self.assertEqual(p.returncode, 0, p.stderr)
        for path, depth, age in created:
            should_go = depth >= 2 and age >= floor_units and not dry  # mindepth 2: top-level files are never touched
            self.assertEqual(path.exists(), not should_go, f"{path.relative_to(tmp)} age {age * 10 + 5} min, floor {floor_units * 10}\n{p.stdout}")

# --------------------------------------------------- _configure.py (installers)

import copy
import string
import xml.etree.ElementTree as ET

import yaml

_cspec = importlib.util.spec_from_file_location("sec_configure", SEC / "install" / "_configure.py")
cfg = importlib.util.module_from_spec(_cspec)
_cspec.loader.exec_module(cfg)

KEY = st.text(string.ascii_lowercase + "_", min_size=1, max_size=6)
SCALAR = st.none() | st.booleans() | st.integers(-10 ** 6, 10 ** 6) | st.text(string.ascii_letters + string.digits + " _-./:", max_size=10)
TREE = st.recursive(SCALAR, lambda c: st.lists(c, max_size=3) | st.dictionaries(KEY, c, max_size=3), max_leaves=6)
MODES = st.sampled_from([0o600, 0o640, 0o644, 0o400])


@st.composite
def crowdsec_config(draw):
    """What /etc/crowdsec/config.yaml can look like: anything, as long as api and its parts are mappings when present."""
    base = draw(st.dictionaries(KEY.filter(lambda k: k != "api"), TREE, max_size=3))
    if draw(st.booleans()):
        api = draw(st.dictionaries(KEY.filter(lambda k: k not in ("server", "client")), TREE, max_size=2))
        if draw(st.booleans()):
            server = draw(st.dictionaries(KEY.filter(lambda k: k not in ("tls", "listen_uri")), TREE, max_size=2))
            if draw(st.booleans()):
                server["listen_uri"] = draw(st.sampled_from(["127.0.0.1:8080", "0.0.0.0:8080", "  weird"]))
            if draw(st.booleans()):
                server["tls"] = draw(st.dictionaries(KEY.filter(lambda k: k not in ("cert_file", "key_file")), TREE, max_size=2))
                if draw(st.booleans()):
                    server["tls"]["cert_file"] = "/old.crt"
            api["server"] = server
        if draw(st.booleans()):
            client = draw(st.dictionaries(KEY.filter(lambda k: k != "insecure_skip_verify"), TREE, max_size=2))
            if draw(st.booleans()):
                client["insecure_skip_verify"] = draw(st.booleans())
            api["client"] = client
        base["api"] = api
    return base


def yaml_text(draw_mapping):
    """The file forms a mapping has on disk, plus the forms an empty file takes: nothing, comment only, bare document marker."""
    return st.sampled_from(["", "# nothing here yet\n", "---\n", "{}\n"]) | st.just(draw_mapping).map(lambda m: yaml.safe_dump(m, sort_keys=False))


def expected_crowdsec(config, creds, url):
    """The specification, written from the documentation: listen on all addresses with TLS, trust the CA, never skip verification."""
    config, creds = copy.deepcopy(config or {}), copy.deepcopy(creds or {})
    server = config.setdefault("api", {}).setdefault("server", {})
    server["listen_uri"] = "0.0.0.0:8080"
    server.setdefault("tls", {}).update(cert_file="/etc/crowdsec/tls/server.crt", key_file="/etc/crowdsec/tls/server.key")
    config["api"].setdefault("client", {}).pop("insecure_skip_verify", None)
    creds.update(url=url, ca_cert_path="/etc/crowdsec/tls/ca.crt")
    creds.pop("insecure_skip_verify", None)
    return config, creds


HOSTS = st.from_regex(r"[a-z][a-z0-9-]{0,8}(\.[a-z]{1,6}){0,2}(:[0-9]{2,5})?", fullmatch=True)


class ConfigureCrowdsec(unittest.TestCase):
    def files(self, config_text, creds_text, mode=0o600):
        d = pathlib.Path(tempfile.mkdtemp(prefix="seg-cs-"))
        c, k = d / "config.yaml", d / "local_api_credentials.yaml"
        c.write_text(config_text)
        k.write_text(creds_text)
        os.chmod(c, mode)
        os.chmod(k, mode)
        return d, c, k

    @PROFILE
    @given(crowdsec_config(), crowdsec_config(), st.booleans(), HOSTS, MODES, st.data())
    def test_any_config_and_credentials_file_ends_up_with_verified_tls(self, config, creds, insecure, host, mode, data):
        """Including an empty or comment-only file, which yaml loads as None (45188d3)."""
        creds = {**creds, "insecure_skip_verify": insecure} if insecure or data.draw(st.booleans()) else creds
        ctext = data.draw(yaml_text(config))
        ktext = data.draw(yaml_text(creds))
        url = f"https://{host}"
        d, c, k = self.files(ctext, ktext, mode)
        loaded = lambda s: yaml.safe_load(s) or {}  # noqa: E731
        want_c, want_k = expected_crowdsec(loaded(ctext), loaded(ktext), url)
        cfg.configure_crowdsec(str(c), str(k), url)
        self.assertEqual(yaml.safe_load(c.read_text()), want_c)
        self.assertEqual(yaml.safe_load(k.read_text()), want_k)
        self.assertEqual(sorted(os.listdir(d)), ["config.yaml", "local_api_credentials.yaml"], "a temporary file was left behind")
        self.assertEqual((c.stat().st_mode & 0o777, k.stat().st_mode & 0o777), (mode, mode), "the file mode changed")
        first = (c.read_bytes(), k.read_bytes())
        cfg.configure_crowdsec(str(c), str(k), url)
        self.assertEqual((c.read_bytes(), k.read_bytes()), first, "a second run must change nothing")

    @PROFILE
    @given(st.sampled_from(["http", "ftp", "HTTP", "", "file", "wss", "https+x"]), HOSTS, st.sampled_from(["u@", "u:p@", ":p@"]))
    def test_a_url_that_is_not_plain_https_changes_nothing(self, scheme, host, userinfo):
        d, c, k = self.files("api: {}\n", "url: x\n")
        for url in (f"{scheme}://{host}", f"https://{userinfo}{host}", "https://", "https:///x", "not a url"):
            with self.assertRaises(ValueError, msg=url):
                cfg.configure_crowdsec(str(c), str(k), url)
        self.assertEqual((c.read_text(), k.read_text()), ("api: {}\n", "url: x\n"))


ENROLL = ["disabled", "remote_enrollment", "use_password", "ssl_manager_cert", "ssl_manager_key"]
OTHER_AUTH = ["port", "ssl_verify_host", "force", "purge", "ciphers"]


@st.composite
def ossec_conf(draw):
    """One to three <ossec_config> blocks with unrelated elements, comments, and zero or more <auth> blocks with some settings,
    some repeated, some with the wrong value."""
    blocks = []
    for _ in range(draw(st.integers(1, 3))):
        kids = []
        for _ in range(draw(st.integers(0, 4))):
            kind = draw(st.sampled_from(["global", "syscheck", "comment", "auth", "auth"]))
            if kind == "comment":
                kids.append(f"<!-- {draw(st.text(string.ascii_letters + ' ', max_size=8)).strip() or 'x'} -->")
            elif kind == "auth":
                inner = []
                for name in draw(st.lists(st.sampled_from(ENROLL), max_size=6)):
                    inner.append(f"<{name}>{draw(st.sampled_from(['yes', 'no', 'etc/other']))}</{name}>")
                for name in draw(st.lists(st.sampled_from(OTHER_AUTH), max_size=3, unique=True)):
                    inner.append(f"<{name}>{draw(st.integers(0, 9999))}</{name}>")
                kids.append("<auth>" + "".join(inner) + "</auth>")
            else:
                kids.append(f"<{kind}><opt>{draw(st.text(string.ascii_letters + string.digits, max_size=6))}</opt></{kind}>")
        blocks.append("<ossec_config>" + "".join(kids) + "</ossec_config>")
    return ("<?xml version='1.0'?>\n" if draw(st.booleans()) else "") + "\n".join(blocks) + "\n"


class ConfigureWazuh(unittest.TestCase):
    def conf(self, text, mode=0o640):
        d = pathlib.Path(tempfile.mkdtemp(prefix="seg-wz-"))
        f = d / "ossec.conf"
        f.write_text(text)
        os.chmod(f, mode)
        return d, f

    @staticmethod
    def parse(text):
        text = re.sub(r"<\?xml[^?]*\?>", "", text)
        return ET.fromstring("<configuration>" + text + "</configuration>", parser=ET.XMLParser(target=ET.TreeBuilder(insert_comments=True)))

    @PROFILE
    @given(ossec_conf(), MODES)
    def test_enrollment_is_configured_everywhere_and_nothing_else_changes(self, text, mode):
        try:
            before = self.parse(text)
        except ET.ParseError:
            assume(False)
        d, f = self.conf(text, mode)
        cfg.configure_wazuh(str(f))
        after = self.parse(f.read_text())
        want = dict(zip(ENROLL, ["no", "yes", "yes", "etc/sslmanager.cert", "etc/sslmanager.key"]))
        auths = after.findall("ossec_config/auth")
        self.assertTrue(auths, "no <auth> block after configuring")
        had_auth = bool(before.findall("ossec_config/auth"))
        self.assertEqual(len(auths), len(before.findall("ossec_config/auth")) if had_auth else 1)
        for auth in auths:
            for name, value in want.items():
                nodes = auth.findall(name)
                self.assertTrue(nodes, f"<{name}> missing")
                self.assertEqual({n.text for n in nodes}, {value}, f"<{name}> has a value other than {value}")
        # unrelated settings: everything outside the five enrollment keys is unchanged, in order
        def rest(root):
            out = []
            for blk in root.findall("ossec_config"):
                for child in blk:
                    if child.tag == "auth":
                        out.append(("auth", [(g.tag, g.text) for g in child if g.tag not in ENROLL]))
                    else:
                        out.append((child.tag, ET.canonicalize(ET.tostring(child, encoding="unicode"), strip_text=True)
                                    if child.tag is not ET.Comment else child.text.strip()))
            return out
        expected = rest(before)
        if not had_auth:
            expected.insert(len(before.findall("ossec_config")[0]), ("auth", []))
        self.assertEqual(rest(after), expected)
        self.assertEqual(f.stat().st_mode & 0o777, mode)
        self.assertEqual(os.listdir(d), ["ossec.conf"])
        first = f.read_bytes()
        cfg.configure_wazuh(str(f))
        self.assertEqual(f.read_bytes(), first, "a second run must change nothing")

    def test_a_file_without_an_ossec_config_block_is_refused_and_left_alone(self):
        for text in ("", "<other/>", "<!-- ossec_config -->", "<?xml version='1.0'?>\n"):
            d, f = self.conf(text)
            with self.assertRaises(ValueError):
                cfg.configure_wazuh(str(f))
            self.assertEqual(f.read_text(), text)


class EnrollmentPassword(unittest.TestCase):
    def accepts(self, text):
        f = pathlib.Path(tempfile.mkdtemp(prefix="seg-pw-")) / "pw"
        f.write_bytes(text.encode())
        try:
            cfg.check_password(str(f))
            return True
        except ValueError:
            return False

    def test_the_length_boundary_exhaustively(self):
        for n in range(0, 45):
            for nl in ("", "\n"):
                with self.subTest(length=n, newline=bool(nl)):
                    self.assertEqual(self.accepts("a" * n + nl), n >= 20)
        for ws in (" ", "\t", "\n", "\r", "\x0b", "\x0c", "\u00a0", "\u2003"):
            for pos in (0, 10, 24):
                if ws in ("\n", "\r") and pos == 24:
                    continue  # one trailing newline (read_text turns a lone CR into one) is the file's line ending, not part of the password
                value = "a" * 24
                self.assertFalse(self.accepts(value[:pos] + ws + value[pos:]), repr(ws))

    @PROFILE
    @given(st.text(st.characters(blacklist_categories=("Cs",), blacklist_characters="\r"), max_size=40))
    def test_accepted_only_at_20_characters_or_more_with_no_whitespace(self, text):
        d = pathlib.Path(tempfile.mkdtemp(prefix="seg-pw-"))
        f = d / "pw"
        f.write_bytes(text.encode())
        value = text[:-1] if text.endswith("\n") else text
        ok = len(value) >= 20 and not any(ch.isspace() for ch in value)
        try:
            cfg.check_password(str(f))
            accepted = True
        except ValueError:
            accepted = False
        self.assertEqual(accepted, ok, repr(text))


if __name__ == "__main__":
    unittest.main(verbosity=2)
