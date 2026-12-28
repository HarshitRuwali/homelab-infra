#!/usr/bin/env python3
"""Property tests (Hypothesis) for the security module's Python and shell logic.

Needs `hypothesis` and `pyyaml`. Run it through ./properties-test.sh, which uses the host's
hypothesis when there is one and otherwise runs this file in a python:3.12-slim
container (nothing is installed on the host and nothing is written into the
checkout).

    ./tests/properties-test.sh        # PROP_EXAMPLES=N changes the example count
    PROP_SEED=7 ./tests/properties-test.sh   # another set of draws; the default draws are fixed (derandomized)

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
        never loses or doubles a second of records (the runs are the shipped
        _run_locked, with its between-run pruning, over a fake flowd log);
      - a flow exported by two capture nodes counts once, at the larger of the
        two records (inclusive at TWIN_WINDOW and TWIN_TOLERANCE); a repeat of
        the same 5-tuple later than the window, or with a flow end further away
        than the tolerance, is another flow and counts too;
      - records at or before the last position and after the cutoff are never counted;
      - hour and day buckets are the IST ones and contain the instant;
      - address classification: no subnet rule is shadowed by an earlier one,
        the firewall's own addresses win, garbage never raises;
      - the per-pair host ledger is trimmed to exactly the largest rows;
      - the textfile output stays valid exposition text for any label value;
      - rotated logs are read oldest first; a damaged state file never raises
        and is set aside.
"""
import atexit
import collections
import functools
import importlib.util
import ipaddress
import json
import os
import pathlib
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from hypothesis import HealthCheck, Phase, assume, event, example, given, seed, settings, strategies as st

HERE = pathlib.Path(__file__).resolve().parent
SEC = pathlib.Path(os.environ.get("SECURITY_DIR_UNDER_TEST", HERE.parent)).resolve()

# Reproducible: derandomize=True draws the same inputs on every run, so a result does not depend on the run, and a
# failure prints its falsifying example (print_blob adds the line that replays it). The weak spots a fixed draw
# might miss are pinned with @example. PROP_SEED=N draws another set (for hunting, not for CI).
SEED = int(os.environ["PROP_SEED"]) if os.environ.get("PROP_SEED") else None
PROFILE = settings(max_examples=int(os.environ.get("PROP_EXAMPLES", "100")), deadline=None, database=None, derandomize=SEED is None,
                   print_blob=True, suppress_health_check=list(HealthCheck))


def prop(*args, shrink=True, **kwargs):
    """@given with the shared settings, and the seed when PROP_SEED is set. shrink=False reports the first failing draw as
    it is: for a strategy of long lists, whose shrinking takes minutes and gigabytes while the assertion already says what broke."""
    profile = PROFILE if shrink else settings(PROFILE, phases=[Phase.explicit, Phase.reuse, Phase.generate])

    def deco(fn):
        fn = profile(given(*args, **kwargs)(fn))
        return seed(SEED)(fn) if SEED is not None else fn
    return deco


# What each generator produced, counted from inside the test body (so an @example is counted too). A property whose
# generator never reaches a branch passes for the wrong reason: covers() fails the test when a class was never seen.
SEEN = collections.defaultdict(collections.Counter)


def seen(name, cls):
    SEEN[name][cls] += 1
    event(cls)


def covers(name, *classes):
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(self, *a, **k):
            SEEN[name].clear()
            fn(self, *a, **k)
            missing = [c for c in classes if not SEEN[name][c]]
            self.assertEqual(missing, [], f"the generator of {name} never produced {missing} in "
                             f"{sum(SEEN[name].values())} draws: {dict(SEEN[name])}; raise PROP_EXAMPLES or fix the strategy")
        return wrapper
    return deco


# Real defects in the shipped code that these checks expose and that are not fixed in the change that adds the
# checks. Each is reported on every run; the check fails with "no longer a violation: remove it" once the code is fixed.
KNOWN_VIOLATIONS = {
    "crowdsec/api-null": (
        "install/_configure.py:69",
        "configure_crowdsec raises AttributeError for a config.yaml with `api:` and nothing under it",
        "`config.setdefault(\"api\", {})` returns None for a key that is present with a null value"),
    "crowdsec/client-null": (
        "install/_configure.py:75",
        "configure_crowdsec raises AttributeError for `api: {client: null}`",
        "`config[\"api\"].setdefault(\"client\", {})` returns None, then .pop fails"),
    "crowdsec/tls-null": (
        "install/_configure.py:71",
        "configure_crowdsec raises AttributeError for `api: {server: {tls: null}}`",
        "`server.setdefault(\"tls\", {})` returns None, then .update fails"),
}


def check_known(test, scope, found):
    """Fail on a violation that is not in KNOWN_VIOLATIONS and on a known one that is gone; print the known ones."""
    owned = {k for k in KNOWN_VIOLATIONS if k.startswith(scope)}
    for key in sorted(found):
        if key in owned:
            where, what, why = KNOWN_VIOLATIONS[key]
            print(f"\nKNOWN VIOLATION {key} ({where}): {what}. {why}. Found: {found[key]}", file=sys.stderr)
    new = {k: v for k, v in found.items() if k not in owned}
    test.assertEqual(new, {}, "violations that are not in KNOWN_VIOLATIONS: " + "; ".join(f"{k}: {v}" for k, v in new.items()))
    gone = sorted(owned - set(found))
    test.assertEqual(gone, [], "".join(f"{k} is no longer a violation: remove it from KNOWN_VIOLATIONS. " for k in gone))


# ------------------------------------------------------------------ segflows

# in /dev/shm when there is one (the ledger commits are fsyncs), and removed on exit with everything made under it
_scratch = tempfile.mkdtemp(prefix="segflows-prop-", dir="/dev/shm" if os.access("/dev/shm", os.W_OK) else None)
atexit.register(shutil.rmtree, _scratch, True)
tempfile.tempdir = _scratch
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


TRAFFIC_KINDS = ["single", "uncaptured", "twin", "same_if_twice", "repeat_late", "repeat_end", "twin_window_edge", "twin_tol_edge"]
ROUTED = [(1, 2), (2, 1), (3, 1), (2, 3)]  # in and out interface both captured and different: a routed flow, exported twice


@st.composite
def traffic(draw):
    """(records sorted by time, expected counters per segment pair, number of valid records, kinds drawn).

    Every flow has its own source port, except that a "repeat" reuses its first record's 5-tuple. What the matching
    of twins must do with the second record of a tuple:
      twin, twin_window_edge (exactly TWIN_WINDOW later), twin_tol_edge (flow end TWIN_TOLERANCE away): one flow, the larger record;
      repeat_late (later than TWIN_WINDOW, same flow end), repeat_end (flow end beyond TWIN_TOLERANCE, in time): two flows."""
    records, want, kinds = [], {}, []
    sec = 1000
    n = draw(st.integers(1, 8))
    for i in range(n):
        kind = draw(st.sampled_from(TRAFFIC_KINDS + ["twin"]))
        kinds.append(kind)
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
        elif kind == "same_if_twice":  # same in and out interface: not a routed flow between two nodes, so no twin
            records.append(rec(sec, src, dst, 1, 1, b1, p1, sport))
            records.append(rec(sec + 1, src, dst, 1, 1, b2, p2, sport))
            c[0] += b1 + b2; c[1] += p1 + p2; c[2] += 2
        else:
            i_in, i_out = draw(st.sampled_from(ROUTED))
            fend = sec + draw(st.integers(0, 3))
            sec2, fend2, twin = sec + draw(st.integers(0, 6)), fend, True
            if kind == "twin":
                fend2 = fend + draw(st.sampled_from([0, 1, 2]))  # within TWIN_TOLERANCE
            elif kind == "twin_window_edge":
                sec2 = sec + sf.TWIN_WINDOW
            elif kind == "twin_tol_edge":
                fend2 = fend + draw(st.sampled_from([-2.5, 2.5]))
            elif kind == "repeat_late":
                sec2, twin = sec + sf.TWIN_WINDOW + draw(st.integers(1, 30)), False
            elif kind == "repeat_end":
                fend2, twin = fend + draw(st.sampled_from([3, 10, -3])), False
            records.append(rec(sec, src, dst, i_in, i_out, b1, p1, sport, fend))
            records.append(rec(sec2, src, dst, i_in, i_out, b2, p2, sport, fend2))
            if twin:
                c[0] += max(b1, b2); c[1] += max(p1, p2); c[2] += 1
            else:
                c[0] += b1 + b2; c[1] += p1 + p2; c[2] += 2
    records.sort(key=lambda r: r["recv_sec"])  # stable: a twin keeps its order
    stale = [rec(draw(st.integers(1, LAST_RECV)), POOL["LAN"], POOL["DMZ"], 1, 3, 999, 9, 1) for _ in range(draw(st.integers(0, 2)))]
    future = [rec(CUTOFF + draw(st.integers(1, 50)), POOL["LAN"], POOL["DMZ"], 1, 3, 999, 9, 2) for _ in range(draw(st.integers(0, 2)))]
    future.sort(key=lambda r: r["recv_sec"])
    return sorted(stale, key=lambda r: r["recv_sec"]) + records + future, want, len(records), kinds


def by_hand(*flows):
    """A traffic() value written out: flows are (kind, first record, second record or None); the first is LAN to DMZ."""
    records, want = [], {"LAN|DMZ": [0, 0, 0]}
    for kind, a, b in flows:
        records += [r for r in (a, b) if r]
        c = want["LAN|DMZ"]
        if b is None or kind.startswith("repeat"):
            both = [r for r in (a, b) if r]
            c[0] += sum(r["octets"] for r in both); c[1] += sum(r["packets"] for r in both); c[2] += len(both)
        else:
            c[0] += max(a["octets"], b["octets"]); c[1] += max(a["packets"], b["packets"]); c[2] += 1
    records.sort(key=lambda r: r["recv_sec"])
    return records, want, len(records), [k for k, _, _ in flows]


def lan_dmz(sec, b, p, sport, fend):
    return rec(sec, POOL["LAN"], POOL["DMZ"], 1, 2, b, p, sport, fend)


# A twin whose second record lands in the next run when the cap is one record: the pending record must survive the boundary.
SPLIT_TWIN = by_hand(("twin", lan_dmz(1000, 700, 7, 30000, 1000), lan_dmz(1003, 700, 7, 30000, 1000)))
# The two edges of the matching rule, on either side: TWIN_WINDOW and TWIN_TOLERANCE are inclusive, a step further is a new flow.
WINDOW_IN = by_hand(("twin_window_edge", lan_dmz(1000, 100, 1, 30001, 1000), lan_dmz(1000 + sf.TWIN_WINDOW, 100, 1, 30001, 1000)))
WINDOW_OUT = by_hand(("repeat_late", lan_dmz(1000, 100, 1, 30002, 1000), lan_dmz(1001 + sf.TWIN_WINDOW, 100, 1, 30002, 1000)))
TOL_IN = by_hand(("twin_tol_edge", lan_dmz(1000, 100, 1, 30003, 1000), lan_dmz(1001, 100, 1, 30003, 1002.5)))
TOL_OUT = by_hand(("repeat_end", lan_dmz(1000, 100, 1, 30004, 1000), lan_dmz(1001, 100, 1, 30004, 1003)))
# a flow end is a float: just past the tolerance is a new flow, on either side
TOL_OUT_FRAC = by_hand(("repeat_end", lan_dmz(1000, 100, 1, 30005, 1000), lan_dmz(1001, 100, 1, 30005, 1002.51)))
TOL_OUT_FRAC_NEG = by_hand(("repeat_end", lan_dmz(1000, 100, 1, 30006, 1000), lan_dmz(1001, 100, 1, 30006, 997.49)))
# The first record of a twin is 59 s before the position where a capped run stops, so it must still be kept for the
# second one, exactly TWIN_WINDOW after it, in the next run. Run 1 reads the first two records (cap 2).
WINDOW_SPLIT = by_hand(("twin_window_edge", lan_dmz(1000, 100, 1, 30007, 1000), lan_dmz(1000 + sf.TWIN_WINDOW, 100, 1, 30007, 1000)),
                       ("single", rec(1000 + sf.TWIN_WINDOW - 1, POOL["LAN"], POOL["DMZ"], 0, 0, 7, 1, 30008), None))


def scan(records, cap, last_recv=LAST_RECV, state=None):
    sf.MAX_RECORDS = cap
    state = state or {"counters": {}, "pending": {}, "newest_recv": 0}
    files = [("flowd.log", 1, 10 ** 9)]
    return sf._scan_once(files, last_recv, CUTOFF, parser_for(records), FakeInterfaces(), sf.Classifier(set()), CAPTURED, state)


def drive(records, cap):
    """Run segflows._run_locked itself, the code that runs on the firewall, until the position reaches the cutoff.

    Only what touches the machine is replaced: the flowd parser and interface names, ngctl and the firewall's addresses.
    State, ledger, pruning of pending twins between runs and the textfile are the shipped code.
    Returns (runs, counters, hourly rows, host rows)."""
    d = tempfile.mkdtemp(prefix="seg-drive-")
    try:
        log = os.path.join(d, "flowd.log")
        open(log, "w").close()
        now = CUTOFF + sf.GUARD_SECONDS
        with mock.patch.multiple(sf, STATE_DIR=d, PROM_DIR=d, FLOWD_LOG=log, MAX_RECORDS=cap, BACKFILL=now - LAST_RECV,
                                 capture_interfaces=lambda: sorted(CAPTURED), firewall_addresses=lambda: set(),
                                 import_netflow=lambda: (parser_for(records), FakeInterfaces)), \
                mock.patch.dict(os.environ, {"SEGFLOWS_NOW": str(now)}), mock.patch("os.fsync"):
            runs = 0
            while True:
                runs += 1
                assert runs < 500, "capped runs do not converge"
                assert sf._run_locked() == 0
                with open(os.path.join(d, sf.STATE_FILE)) as fh:
                    state = json.load(fh)
                if state["last_recv"] >= CUTOFF:
                    break
        db = sqlite3.connect(os.path.join(d, sf.LEDGER_FILE))
        hourly = db.execute("SELECT hour, src_segment, dst_segment, bytes, packets, flows FROM hourly ORDER BY 1, 2, 3").fetchall()
        hosts = db.execute("SELECT day, src_segment, dst_segment, src_ip, dst_ip, port, proto, bytes, packets, flows FROM hosts "
                           "ORDER BY 1, 2, 3, 4, 5, 6, 7").fetchall()
        db.close()
        return runs, state["counters"], hourly, hosts
    finally:
        shutil.rmtree(d, ignore_errors=True)


def per_pair(rows, first_key_cols, counters_at):
    out = {}
    for r in rows:
        a = out.setdefault(f"{r[first_key_cols[0]]}|{r[first_key_cols[1]]}", [0, 0, 0])
        a[:] = [a[i] + r[counters_at + i] for i in range(3)]
    return out


def classify_traffic(name, kinds):
    for k in kinds:
        seen(name, k)


class Accounting(unittest.TestCase):
    @covers("one_run", *TRAFFIC_KINDS)
    @example(WINDOW_IN)
    @example(WINDOW_OUT)
    @example(TOL_IN)
    @example(TOL_OUT)
    @example(TOL_OUT_FRAC)
    @example(TOL_OUT_FRAC_NEG)
    @example(WINDOW_SPLIT)
    @example(SPLIT_TWIN)
    @prop(traffic())
    def test_one_run_counts_each_flow_once_at_the_larger_twin(self, t):
        records, want, n_valid, kinds = t
        classify_traffic("one_run", kinds)
        counters, pending, hourly, hosts, host_inet, host_hourly, n, newest, done_to, stop = scan(records, 10 ** 9)
        self.assertEqual(counters, want)
        self.assertEqual((n, stop, done_to), (n_valid, False, CUTOFF), "stale and future records must be ignored")
        by_pair = {}
        for (hour, s, d), v in hourly.items():
            a = by_pair.setdefault(f"{s}|{d}", [0, 0, 0])
            a[:] = [a[i] + v[i] for i in range(3)]
        self.assertEqual(by_pair, want, "the hourly ledger must equal the counters")
        internet, per_host, per_host_hourly = {}, {}, {}
        for key, (b, p, _) in want.items():
            s, d = key.split("|")
            for seg, other, direction in ((s, d, "upload"), (d, s, "download")):
                if other == "INTERNET" and seg in sf.INTERNAL_SEGMENTS:
                    a = internet.setdefault(f"{seg}|{direction}", [0, 0])
                    a[:] = [a[0] + b, a[1] + p]
        for rows, out in (([(k.split("|"), v) for k, v in host_inet.items()], per_host),
                          ([(k[1:], v) for k, v in host_hourly.items()], per_host_hourly)):
            for (seg, _host, direction), v in rows:
                a = out.setdefault(f"{seg}|{direction}", [0, 0])
                a[:] = [a[0] + v[0], a[1] + v[1]]
        self.assertEqual(per_host, internet, "the hosts of a segment must add up to its internet traffic")
        self.assertEqual(per_host_hourly, internet, "the hourly host ledger must equal the host counters")

    @covers("capped", *TRAFFIC_KINDS, "split twin")
    @example(SPLIT_TWIN, 1)
    @example(WINDOW_IN, 1)
    @example(WINDOW_OUT, 1)
    @example(TOL_IN, 1)
    @example(TOL_OUT, 1)
    @example(TOL_OUT_FRAC, 1)
    @example(TOL_OUT_FRAC_NEG, 1)
    @example(WINDOW_SPLIT, 2)
    @prop(traffic(), st.integers(1, 6))
    def test_capped_runs_neither_lose_nor_double_a_second(self, t, cap):
        """Run cap, through the shipped _run_locked: any cap gives the same counters and ledger as one run and as the
        expected flows, including a twin split across two runs (its pending record is pruned between runs by the shipped code)."""
        records, want, _, kinds = t
        classify_traffic("capped", kinds)
        runs, counters, hourly, hosts = drive(records, cap)
        one = drive(records, 10 ** 9)
        self.assertEqual(one[0], 1, "the uncapped run must be a single run")
        if runs > 1 and any(k in kinds for k in ("twin", "twin_window_edge", "twin_tol_edge")):
            seen("capped", "split twin")
        self.assertEqual(counters, want)
        self.assertEqual(counters, one[1])
        self.assertEqual(hourly, one[2])
        self.assertEqual(hosts, one[3])
        self.assertEqual(per_pair(hourly, (1, 2), 3), want, "the hourly ledger must equal the expected flows")
        self.assertEqual(per_pair(hosts, (1, 2), 7), want, "the host ledger must equal the expected flows")

    @prop(traffic())
    def test_a_second_is_never_split_between_two_runs(self, t):
        records, _, _, _ = t
        for cap in range(1, 5):
            _, _, _, _, _, _, n, _, done_to, stop = scan(records, cap)
            if stop:
                counted = {r["recv_sec"] for r in records if LAST_RECV < r["recv_sec"] <= done_to}
                self.assertTrue(counted)
                # every record up to the stop position was read, none after it
                self.assertEqual(n, len([r for r in records if LAST_RECV < r["recv_sec"] <= done_to]))


class Buckets(unittest.TestCase):
    @prop(st.integers(0, 4_000_000_000))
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


OWN_POOL = ["10.10.50.1", "10.10.60.1", "10.10.70.1", "192.168.1.1", "8.8.8.8", "100.64.0.1", "fd00::1", "2001:db8::1"]


@st.composite
def own_and_ip(draw):
    """The firewall's own addresses, and an address that is one of them about half the time, so the rule is reached."""
    own = draw(st.sets(st.sampled_from(OWN_POOL) | st.ip_addresses(v=4).map(str) | st.ip_addresses(v=6).map(lambda a: a.compressed),
                       max_size=3))
    choices = [st.ip_addresses(v=4), st.ip_addresses(v=6), st.sampled_from(OWN_POOL + sorted(POOL.values())).map(ipaddress.ip_address)]
    if own:
        choices += [st.sampled_from(sorted(own)).map(ipaddress.ip_address)] * 3
    return own, draw(st.one_of(choices))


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

    def test_the_homelab_segments_are_not_swallowed_by_broader_ones(self):
        c = sf.Classifier(set())
        for seg, cidr in [("LAN", "10.10.50.9"), ("TENANT", "10.10.60.9"), ("DMZ", "10.10.70.9"), ("LAB", "10.10.80.9"),
                          ("LEASE", "10.10.90.9"), ("SHARE", "10.10.100.9"), ("HOME", "10.10.1.9"), ("HOME", "192.168.5.5"), ("TAILNET", "100.100.100.100")]:
            self.assertEqual(c.segment(cidr), seg)
        self.assertEqual(c.segment("10.10.51.1"), "PRIVATE")

    def test_every_interface_label_names_a_segment_the_classifier_knows(self):
        known = {n for n, _ in sf.NETS} | {"WAN"}
        self.assertLessEqual(set(sf.INTERFACE_SEGMENT.values()), known)

    @covers("firewall", "own hit", "own hit in a segment", "own hit v6 exploded", "own miss", "own miss in a segment")
    @example(pair=({"10.10.50.1"}, ipaddress.ip_address("10.10.50.1")))
    @example(pair=({"fd00::1", "10.10.60.1"}, ipaddress.ip_address("fd00::1")))
    @prop(pair=own_and_ip())
    def test_classification_is_total_stable_and_firewall_wins(self, pair):
        own, ip = pair
        c = sf.Classifier(own)
        known = {n for n, _ in sf.NETS} | {"FIREWALL", "INTERNET"}
        got = c.segment(str(ip))
        self.assertIn(got, known)
        self.assertEqual(c.segment(str(ip)), got, "the cache must not change the answer")
        self.assertEqual(sf.Classifier(own).segment(ip.compressed), got)
        first = next((n for n, net in sf.NETS if net.version == ip.version and ip in net), "INTERNET")
        if str(ip) in own:
            seen("firewall", "own hit")
            self.assertEqual(got, "FIREWALL", "the firewall's own address is classified by subnet")
            if first != "INTERNET":
                seen("firewall", "own hit in a segment")  # the subnet rule would have answered otherwise
            if ip.version == 6 and ip.exploded != ip.compressed:
                seen("firewall", "own hit v6 exploded")
                self.assertEqual(sf.Classifier(own).segment(ip.exploded), "FIREWALL", "an own address in another spelling")
        else:
            seen("firewall", "own miss")
            self.assertEqual(got, first)
            if first != "INTERNET":
                seen("firewall", "own miss in a segment")

    def test_the_firewalls_own_address_wins_in_every_spelling(self):
        """Fixed cases, one per way the rule can be reached: the string as given, and the compressed form of the parsed address."""
        for own, addr in [("10.10.50.1", "10.10.50.1"), ("10.10.70.1", "10.10.70.1"), ("fd00::1", "fd00::1"),
                          ("fd00::1", "fd00:0:0:0:0:0:0:1"), ("fd00::1", "FD00::1"), ("fd00::1", "fd00::1%vtnet0"),
                          ("not-an-address", "not-an-address")]:
            with self.subTest(own=own, addr=addr):
                self.assertEqual(sf.Classifier({own}).segment(addr), "FIREWALL")
        self.assertEqual(sf.Classifier(set()).segment("10.10.50.1"), "LAN", "the address is a segment address without the rule")
        self.assertEqual(sf.Classifier({"10.10.50.1"}).segment("10.10.50.2"), "LAN", "only the listed address is the firewall")

    @prop(st.text(max_size=30))
    def test_garbage_is_internet_and_never_raises(self, s):
        got = sf.Classifier(set()).segment(s)
        self.assertIsInstance(got, str)
        if re.fullmatch(r"[^0-9a-fA-F:.%]*", s) and s:
            self.assertEqual(got, "INTERNET")

    @prop(st.ip_addresses(v=6), st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=1, max_size=8))
    def test_a_zone_id_does_not_change_the_segment(self, ip, zone):
        c = sf.Classifier(set())
        self.assertEqual(c.segment(f"{ip}%{zone}"), c.segment(str(ip)))

    @prop(st.sampled_from([6, 17]) | st.sampled_from([1, 47, 50, 58]) | st.integers(0, 255), st.integers(0, 65535), st.integers(0, 65535))
    def test_service_port_is_the_server_side_for_tcp_and_udp_only(self, proto, a, b):
        got = sf.service_port({"protocol": proto, "src_port": a, "dst_port": b})
        self.assertEqual(got, min(a, b) if proto in (6, 17) else 0)
        self.assertEqual(got, sf.service_port({"protocol": proto, "src_port": b, "dst_port": a}))


class Ledger(unittest.TestCase):
    @covers("ledger", "day not asked for", "rows dropped today", "rows dropped on a closed day")
    @prop(st.lists(st.tuples(st.sampled_from(["2026-01-01", "2026-01-02", "2026-01-03"]), st.sampled_from(["LAN", "DMZ"]),
                              st.sampled_from(["DMZ", "TENANT"]), st.integers(0, 9), st.integers(0, 10 ** 6)),
                   min_size=60, max_size=100, unique_by=lambda r: r[:4]),
           st.sets(st.sampled_from(["2026-01-01", "2026-01-02", "2026-01-03"]), min_size=1), st.sampled_from(["2026-01-02", "2026-01-03"]),
           shrink=False)
    def test_trim_keeps_exactly_the_largest_rows_of_the_days_it_is_given(self, rows, days, today):
        keep, work = sf.TOP_KEEP, sf.TOP_WORK
        sf.TOP_KEEP, sf.TOP_WORK = 3, 5
        try:
            db = sf.open_ledger(":memory:")
            for day, seg, dst, host, b in rows:
                db.execute("INSERT INTO hosts VALUES (?,?,?,?,?,?,?,?,?,?)", (day, seg, dst, f"10.0.0.{host}", "8.8.8.8", 443, 6, b, 1, 1))
            before = db.execute("SELECT day, src_segment, dst_segment, src_ip, bytes FROM hosts").fetchall()
            if days:
                sf.trim_hosts(db, today, days)
            after = set(db.execute("SELECT day, src_segment, dst_segment, src_ip, bytes FROM hosts").fetchall())
            groups = {}
            for r in before:
                groups.setdefault((r[0], r[1], r[2]), []).append(r)  # a segment pair is (src, dst): both must partition
            for (day, seg, dst), members in groups.items():
                kept = [m for m in members if m in after]
                if day not in days:
                    seen("ledger", "day not asked for")
                    self.assertEqual(len(kept), len(members), "a day that was not asked for must not be touched")
                    continue
                limit = 5 if day == today else 3
                self.assertEqual(len(kept), min(limit, len(members)))
                if len(members) > limit:
                    seen("ledger", "rows dropped today" if day == today else "rows dropped on a closed day")
                dropped = [m for m in members if m not in after]
                if kept and dropped:
                    self.assertGreaterEqual(min(k[4] for k in kept), max(d[4] for d in dropped), "kept rows must be the largest")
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


SAMPLE_RE = re.compile(r"^([a-z_]+)(?:\{(.*)\})? (\S+)$")
LABEL_RE = re.compile(r'([a-z_]+)="((?:[^"\\\n]|\\.)*)"')


def parse_prom(text):
    """{(metric, sorted labels with their values unescaped): value text} of the sample lines; a line that does not parse fails."""
    out = {}
    for line in text.splitlines():
        if line.startswith("#"):
            continue
        m = SAMPLE_RE.match(line)
        assert m, f"not a sample line: {line!r}"
        labels, body, pos = [], m.group(2) or "", 0
        while pos < len(body):
            lm = LABEL_RE.match(body, pos)
            assert lm, f"bad label at {pos} in {line!r}"
            labels.append((lm.group(1), unescape(lm.group(2))))
            pos = lm.end()
            if pos < len(body):
                assert body[pos] == ",", f"bad label separator in {line!r}"
                pos += 1
        key = (m.group(1), tuple(sorted(labels)))
        assert key not in out, f"sample listed twice: {line!r}"
        out[key] = m.group(3)
    return out


class Output(unittest.TestCase):
    @prop(st.text(max_size=20))
    def test_label_values_round_trip_and_stay_on_one_line(self, v):
        e = sf.esc(v)
        self.assertNotIn("\n", e)
        self.assertEqual(re.sub(r'\\.', "", e).count('"'), 0, "an unescaped quote would end the label early")
        self.assertEqual(unescape(e), v)

    @covers("textfile", "counters", "no counters", "interface with a quote or backslash", "no interface")
    @example(counters={}, hosts={}, now=0, duration=0.0, lag=0, captured=['a"b', "c\\d"])
    @example(counters={"LAN|DMZ": [1, 2, 3]}, hosts={"LAN|10.0.0.1|upload": [5, 6], "LAN|10.0.0.1|download": [7, 8],
                                                     f"LAN|{sf.HOST_OTHER}|upload": [9, 1]},
             now=1, duration=0.5, lag=7, captured=["vtnet1", 'x\\"y'])
    @prop(counters=st.dictionaries(st.sampled_from(["LAN|DMZ", "TENANT|INTERNET", "HOME|LAN"]),
                                   st.tuples(st.integers(0, 10 ** 12), st.integers(0, 10 ** 9), st.integers(0, 10 ** 6)).map(list)),
          hosts=st.dictionaries(st.builds("{}|{}|{}".format, st.sampled_from(["LAN", "DMZ"]),
                                          st.sampled_from(["10.0.0.1", "10.0.0.2", "fd00::1", sf.HOST_OTHER]),
                                          st.sampled_from(["upload", "download"])),
                                st.tuples(st.integers(0, 10 ** 12), st.integers(0, 10 ** 9)).map(list)),
          now=st.integers(0, 10 ** 10), duration=st.floats(0, 600, allow_nan=False), lag=st.integers(0, 10 ** 6),
          captured=st.lists(st.text(st.characters(blacklist_categories=("Z", "C")), min_size=1, max_size=8), max_size=3,
                            unique=True))  # ngctl names are \S+
    def test_textfile_is_valid_exposition_text_with_every_counter(self, counters, hosts, now, duration, lag, captured):
        seen("textfile", "counters" if counters else "no counters")
        seen("textfile", "interface with a quote or backslash" if any(c in n for n in captured for c in '"\\') else "no interface")
        names = {"10.0.0.1": 'a"b\\c'}
        text = sf.render_prom({"counters": counters, "host_internet": hosts}, now, duration, lag, captured, names)
        self.assertTrue(text.endswith("\n"))
        line_re = re.compile(r'^(# (HELP|TYPE) [a-z_]+ .+|[a-z_]+(\{([a-z_]+="([^"\\\n]|\\.)*"(,|(?=\})))*\})? -?[0-9]+(\.[0-9]+)?)$')
        for line in text.splitlines():
            self.assertRegex(line, line_re)
        want = {}
        for key, (b, p, f) in counters.items():
            s, d = key.split("|")
            labels = (("dst_segment", d), ("src_segment", s))
            want[("opnsense_segflow_bytes_total", labels)] = str(b)
            want[("opnsense_segflow_packets_total", labels)] = str(p)
            want[("opnsense_segflow_flows_total", labels)] = str(f)
        for key, (b, p) in hosts.items():
            seg, host, direction = key.split("|")
            labels = (("direction", direction), ("host", host), ("name", names.get(host, "")), ("segment", seg))
            want[("opnsense_segflow_host_internet_bytes_total", labels)] = str(b)
            want[("opnsense_segflow_host_internet_packets_total", labels)] = str(p)
        real = {tuple(k.split("|")[:2]) for k in hosts if k.split("|")[1] != sf.HOST_OTHER}
        want[("opnsense_segflow_host_internet_hosts", ())] = str(len(real))
        want[("opnsense_segflow_host_internet_capped", ())] = "1" if any(k.split("|")[1] == sf.HOST_OTHER for k in hosts) else "0"
        want[("opnsense_segflow_last_run_timestamp_seconds", ())] = str(now)
        want[("opnsense_segflow_run_duration_seconds", ())] = f"{duration:.3f}"
        want[("opnsense_segflow_lag_seconds", ())] = str(lag)
        for name in captured:
            want[("opnsense_segflow_capture_interfaces", (("interface", name), ("segment", sf.INTERFACE_SEGMENT.get(name, "UNKNOWN"))))] = "1"
        self.assertEqual(parse_prom(text), want, "every sample, with exactly its value and its unescaped labels")
        for name in ("bytes", "packets", "flows"):
            self.assertEqual(text.count(f"# TYPE opnsense_segflow_{name}_total counter"), 1)


class Logs(unittest.TestCase):
    @prop(st.sets(st.integers(1, 999999), max_size=8),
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
    GOOD_STATE = st.fixed_dictionaries(
        {"version": st.just(1)},
        optional={"last_recv": st.integers(0, 10 ** 10), "newest_recv": st.integers(0, 10 ** 10),
                  "counters": st.dictionaries(st.text(max_size=4), st.lists(st.integers(0, 100), max_size=3), max_size=2),
                  "pending": st.just({}), "extra": st.text(max_size=4)}).map(json.dumps).map(str.encode)

    @covers("state", "usable", "unusable")
    @example(content=b'{"version": 1, "last_recv": 42, "counters": {"LAN|DMZ": [1, 2, 3]}}')
    @example(content=b'{"version": 2}')
    @prop(content=st.one_of(st.binary(max_size=60), st.text(max_size=60).map(str.encode), GOOD_STATE,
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
        usable = isinstance(parsed, dict) and parsed.get("version") == 1
        if usable:
            seen("state", "usable")
            self.assertTrue(p.exists(), "a usable state file must be kept")
            self.assertFalse((d / "state.json.bad").exists())
            empty = {"version": 1, "last_recv": 0, "newest_recv": 0, "counters": {}, "pending": {}, "host_internet": {}}
            self.assertEqual(state, {**empty, **parsed}, "a usable state file is loaded as it is, with defaults for what it lacks")
        else:
            seen("state", "unusable")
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

    @prop(st.lists(st.tuples(st.sampled_from(DEPTHS), st.sampled_from(ARCHIVE_NAMES), st.integers(0, 12)), min_size=1, max_size=14,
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

    @prop(st.lists(st.tuples(st.sampled_from([1, 2, 3]), st.integers(0, 9)), min_size=1, max_size=10, unique=True),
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


EMPTY_FORMS = ["", "# nothing here yet\n", "---\n", "{}\n"]
FILE_FORMS = st.sampled_from(EMPTY_FORMS + ["dump"] * 4)


def yaml_text(form, mapping):
    """The file forms a mapping has on disk ("dump"), plus the forms an empty file takes: nothing, comment only, bare document marker."""
    return yaml.safe_dump(mapping, sort_keys=False) if form == "dump" else form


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

    @covers("crowdsec", "empty config file", "empty credentials file", "tls with other settings", "insecure in credentials",
            "insecure in client")
    @example(config={"api": {"server": {"tls": {"x": 1}}}}, creds={}, insecure=None, host="h", mode=0o600, cform="dump", kform="dump")
    @example(config={"api": {"client": {"insecure_skip_verify": True}}}, creds={"k": 1}, insecure=True, host="h", mode=0o640,
             cform="dump", kform="dump")
    @example(config={}, creds={}, insecure=None, host="h", mode=0o600, cform="---\n", kform="# nothing here yet\n")
    @prop(config=crowdsec_config(), creds=crowdsec_config(), insecure=st.sampled_from([None, True, False]), host=HOSTS, mode=MODES,
          cform=FILE_FORMS, kform=FILE_FORMS)
    def test_any_config_and_credentials_file_ends_up_with_verified_tls(self, config, creds, insecure, host, mode, cform, kform):
        """Including an empty or comment-only file, which yaml loads as None (45188d3)."""
        creds = {**creds, "insecure_skip_verify": insecure} if insecure is not None else creds
        ctext, ktext = yaml_text(cform, config), yaml_text(kform, creds)
        url = f"https://{host}"
        d, c, k = self.files(ctext, ktext, mode)
        loaded = lambda s: yaml.safe_load(s) or {}  # noqa: E731
        want_c, want_k = expected_crowdsec(loaded(ctext), loaded(ktext), url)
        if cform in EMPTY_FORMS:
            seen("crowdsec", "empty config file")
        if kform in EMPTY_FORMS:
            seen("crowdsec", "empty credentials file")
        if set(((loaded(ctext).get("api") or {}).get("server") or {}).get("tls") or {}) - {"cert_file", "key_file"}:
            seen("crowdsec", "tls with other settings")
        if "insecure_skip_verify" in loaded(ktext):
            seen("crowdsec", "insecure in credentials")
        if "insecure_skip_verify" in ((loaded(ctext).get("api") or {}).get("client") or {}):
            seen("crowdsec", "insecure in client")
        cfg.configure_crowdsec(str(c), str(k), url)
        self.assertEqual(yaml.safe_load(c.read_text()), want_c)
        self.assertEqual(yaml.safe_load(k.read_text()), want_k)
        self.assertEqual(sorted(os.listdir(d)), ["config.yaml", "local_api_credentials.yaml"], "a temporary file was left behind")
        self.assertEqual((c.stat().st_mode & 0o777, k.stat().st_mode & 0o777), (mode, mode), "the file mode changed")
        first = (c.read_bytes(), k.read_bytes())
        cfg.configure_crowdsec(str(c), str(k), url)
        self.assertEqual((c.read_bytes(), k.read_bytes()), first, "a second run must change nothing")

    def test_known_violations_a_present_but_empty_section_crashes(self):
        """api, api.client and api.server.tls present with a null value: yaml loads None, and setdefault returns it."""
        found = {}
        for key, text in (("crowdsec/api-null", "api:\n"), ("crowdsec/client-null", "api:\n  client:\n"),
                          ("crowdsec/tls-null", "api:\n  server:\n    tls:\n")):
            d, c, k = self.files(text, "url: x\n")
            try:
                cfg.configure_crowdsec(str(c), str(k), "https://h")
            except AttributeError as e:
                found[key] = f"AttributeError: {e}"
        check_known(self, "crowdsec/", found)

    @prop(st.sampled_from(["http", "ftp", "HTTP", "", "file", "wss", "https+x"]), HOSTS, st.sampled_from(["u@", "u:p@", ":p@"]))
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

    TWO_BLOCKS_NO_AUTH = ("<ossec_config><global><opt>a</opt></global></ossec_config>\n"
                          "<ossec_config><syscheck><opt>b</opt></syscheck></ossec_config>\n")

    @covers("ossec", "several blocks and no auth", "auth present", "repeated enrollment key", "wrong enrollment value")
    @example(text=TWO_BLOCKS_NO_AUTH, mode=0o640)
    @example(text="<ossec_config><auth><use_password>no</use_password><use_password>yes</use_password></auth></ossec_config>\n", mode=0o600)
    @prop(text=ossec_conf(), mode=MODES)
    def test_enrollment_is_configured_everywhere_and_nothing_else_changes(self, text, mode):
        try:
            before = self.parse(text)
        except ET.ParseError:
            assume(False)
        blocks = before.findall("ossec_config")
        if len(blocks) > 1 and not before.findall("ossec_config/auth"):
            seen("ossec", "several blocks and no auth")
        for auth in before.findall("ossec_config/auth"):
            seen("ossec", "auth present")
            tags = [g.tag for g in auth if g.tag in ENROLL]
            if len(tags) != len(set(tags)):
                seen("ossec", "repeated enrollment key")
            if any(g.text != dict(zip(ENROLL, ["no", "yes", "yes", "etc/sslmanager.cert", "etc/sslmanager.key"]))[g.tag] for g in auth if g.tag in ENROLL):
                seen("ossec", "wrong enrollment value")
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

    @prop(st.text(st.characters(blacklist_categories=("Cs",), blacklist_characters="\r"), max_size=40))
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
