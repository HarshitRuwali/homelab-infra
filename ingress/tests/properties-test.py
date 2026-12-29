#!/usr/bin/env python3
"""Property tests for the ingress module: render.sh and verify-target.sh.

Needs `hypothesis`. Run it through ./properties-test.sh, which uses the host's
hypothesis when there is one and otherwise runs this file in a python:3.12-slim
container (nothing is installed on the host and nothing lands in the checkout).

    ./tests/properties-test.sh

What is checked, and the bug or gap each one guards:

  * render accepts exactly the grammar docs/sites.md documents. A Python model of
    that grammar decides accept or reject for generated sites.tsv and hosts.tsv
    files, and render.sh must agree, and must name the first offending
    file and line. (PR #22: "validates every field and names the offending line".)
  * for every accepted input the Caddyfile site blocks, both hosts files and both
    dnsmasq configs are exactly what the documented tables say, so no input
    field can add a directive of its own, skip upstream verification, or lose
    the tailnet-only rule. (PR #22: tailnet-only matcher, no skipped verification.)
  * the global block uses `cert_issuer internal` with a 72 h lifetime and never
    `local_certs`, which Caddy cannot combine with it. (PR #45, ed057cc.)
  * the container size the docs tell the operator to create is at least 512 MiB,
    and the lifetime in the docs is the one render.sh writes. (PR #45.)
  * verify-target.sh picks a site and an address that can actually reach it.

The run is derandomized (the same inputs every time); Hypothesis prints the falsifying example and
the assertion messages carry the files. Each coverage guard counts per test, so the fixed sweep
cannot satisfy the guard for the random draw.

INGRESS_DIR points the test at another copy of the module (used to run it
against the code before a fix).
"""
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest

from hypothesis import HealthCheck, event, example, given, settings, strategies as st

HERE = pathlib.Path(__file__).resolve().parent
MOD = pathlib.Path(os.environ.get("INGRESS_DIR", HERE.parent)).resolve()
RENDER = MOD / "render.sh"
VERIFY = MOD / "verify-target.sh"
LAN, TS = "192.0.2.50", "100.64.0.50"
CA_FILES = ["pve-root-ca.pem", "w.pem", "a_b-1.crt"]
ENV = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LC_ALL": "C"}

# derandomize: the same inputs every run, so a pass or a failure does not depend on the draw. A
# failing example is printed by Hypothesis ("Falsifying example") and by the assertion messages.
EXAMPLES = int(os.environ.get("PROP_EXAMPLES", "120"))
PROFILE = settings(max_examples=EXAMPLES, deadline=None, derandomize=True,
                   database=None, suppress_health_check=list(HealthCheck))
# The generator-reach guards below are tuned for the default 120 examples; fewer skip them
# (the explicit-example guards still run).
FULL_RUN = EXAMPLES >= 120

# ---------------------------------------------------------------- the model

IPV4 = re.compile(r"([0-9]{1,3}\.){3}[0-9]{1,3}")
NAME = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?")
UPSTREAM = re.compile(r"https?://([a-z0-9]([a-z0-9.-]*[a-z0-9])?|\[[0-9a-fA-F:]+\]):[0-9]{1,5}")
TLS = re.compile(r"ca=([A-Za-z0-9._-]+)(,sni=([A-Za-z0-9.-]+))?")


def logical_lines(text):
    """The lines render.sh's read loop sees: split on newline, trailing CR dropped."""
    if text == "":
        return []
    parts = text.split("\n")
    if text.endswith("\n"):
        parts.pop()
    return [p[:-1] if p.endswith("\r") else p for p in parts]


def fields_of(line):
    """None for a line to skip, 'cntrl' for a control character, else the fields."""
    if any((ord(c) < 32 or ord(c) == 127) and c != "\t" for c in line):
        return "cntrl"
    line = line.split("#", 1)[0]
    f = line.split()
    return f or None


def site_ok(f, seen):
    if len(f) > 4:
        return False
    f = f + [""] * (4 - len(f))
    name, access, upstream, tls = f
    if not NAME.fullmatch(name) or name in seen:
        return False
    seen.add(name)
    if access not in ("lan", "tailnet"):
        return False
    if not UPSTREAM.fullmatch(upstream) or int(upstream.rsplit(":", 1)[1]) > 65535:
        return False
    tls = tls or "-"
    if upstream.startswith("https://"):
        m = TLS.fullmatch(tls)
        return bool(m) and m.group(1) in CA_FILES
    return tls == "-"


def host_ok(f, seen):
    if len(f) > 3:
        return False
    f = f + [""] * (3 - len(f))
    name, lan, ts = f
    if not NAME.fullmatch(name) or name in seen:
        return False
    seen.add(name)
    if not IPV4.fullmatch(lan):
        return False
    return (ts or "-") == "-" or bool(IPV4.fullmatch(ts))


def model(sites, hosts):
    """None when render.sh must accept, else (which, line number) of the first failure."""
    seen = {"ingress"}
    for which, text, ok in (("sites", sites, site_ok), ("hosts", hosts, host_ok)):
        for n, line in enumerate(logical_lines(text), 1):
            f = fields_of(line)
            if f is None:
                continue
            if f == "cntrl" or not ok(f, seen):
                return which, n
    return None


# ------------------------------------------------------------------ harness

def render(sites, hosts, lan=LAN, ts=TS):
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="ingress-prop-"))
    cas = tmp / "cas"
    cas.mkdir()
    for c in CA_FILES:
        (cas / c).write_text("pem\n")
    # files that exist but are not a plain name directly in the CA directory
    (cas / "sub").mkdir()
    (cas / "sub" / "x.pem").write_text("pem\n")
    (tmp / "sites.tsv").write_bytes(sites.encode())
    (tmp / "hosts.tsv").write_bytes(hosts.encode())
    out = tmp / "out"
    p = subprocess.run(
        [str(RENDER), "--sites", str(tmp / "sites.tsv"), "--hosts", str(tmp / "hosts.tsv"),
         "--lan-ip", lan, "--tailnet-ip", ts, "--cas", str(cas), "--out", str(out)],
        capture_output=True, text=True, env=ENV, timeout=30)
    files = {f.name: f.read_text() for f in out.iterdir()} if out.is_dir() else {}
    return p, files, tmp


def cleanup(tmp):
    import shutil
    shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------- strategies

ALPHA = "abz019-_.:/@{}[]\"'$\\A"
junk = st.text(alphabet=ALPHA, max_size=14)
names_good = st.from_regex(r"[a-z0-9]([a-z0-9-]{0,8}[a-z0-9])?", fullmatch=True)
name_f = st.one_of(names_good, st.sampled_from(["ingress", "-a", "a-", "A", "a_b", "a.b"]), junk)
access_f = st.one_of(st.sampled_from(["lan", "tailnet"]), st.sampled_from(["LAN", "wan", "-", ""]), junk)
host_part = st.one_of(st.sampled_from(["192.0.2.9", "svc", "a.b-c", "[::1]", "[fd7a:115c:a1e0::1]", "A", "-a", "a-", "[]", "[g]"]),
                      junk)
port_part = st.one_of(st.sampled_from(["80", "8006", "65535", "65536", "99999", "0", "007", "123456", ""]),
                      st.integers(0, 70000).map(str))
NEAR_MISS_UPSTREAMS = st.sampled_from([
    "http://a:80/", "http://u@a:80", "http://a", "http://{env.X}:80", "http://a:80?x", "http://a:65536",
    "http://a:65535", "http://a:100000", "http://A:80", "http://a.:80", "http://-a:80", "http://[::g]:80",
    "http://a:80/x", "http://a:80 ", "https://a:80/", "http://a:0", "http://a:00080", "http://a b:80"])
upstream_f = st.one_of(
    st.builds(lambda s, h, p: f"{s}://{h}:{p}", st.sampled_from(["http", "https", "ftp"]), host_part, port_part),
    NEAR_MISS_UPSTREAMS, NEAR_MISS_UPSTREAMS, NEAR_MISS_UPSTREAMS, junk)
tls_f = st.one_of(
    st.sampled_from(["-", "ca=pve-root-ca.pem", "ca=pve-root-ca.pem,sni=pve-host", "ca=w.pem,sni=127.0.0.1",
                     "ca=missing.pem", "ca=../x", "ca=a/b", "ca=pve-root-ca.pem,sni=a b", "ca=,sni=x", "x", "ca=a_b-1.crt,sni="]),
    junk)
sep = st.sampled_from([" ", "\t", "  ", " \t "])


# Names are almost always distinct (the reserved `ingress`, or a repeat of an earlier name in an
# unclean file, is a deliberate, rare draw), so most generated files reach the later checks instead of dying on "duplicate name".
RARE_NAMES = ["ingress"]
@st.composite
def name_pool(draw):
    """A fresh name, or about one time in twenty the reserved one."""
    return RARE_NAMES[0] if draw(st.integers(0, 19)) == 0 else draw(names_good)


name_pool = name_pool()


def unique_name(name, prefix, i):
    """A drawn name made distinct by its position, unless it is one of the deliberate collisions."""
    return name if name in RARE_NAMES else f"{prefix}{i}-{name}"


@st.composite
def good_site(draw):
    name = draw(name_pool)
    access = draw(st.sampled_from(["lan", "tailnet"]))
    host = draw(st.sampled_from(["192.0.2.9", "svc", "[::1]"]))
    # about 1 draw in 8 is out of range; the fixed sweep covers each boundary on every run
    port = draw(st.sampled_from([65535, 65536, 65537, 0])) if draw(st.integers(0, 7)) == 0 else draw(st.integers(1, 65535))
    if draw(st.booleans()):
        return [name, access, f"http://{host}:{port}", draw(st.sampled_from(["-", None]))]
    return [name, access, f"https://{host}:{port}", draw(st.sampled_from(CA_FILES)).join(["ca=", ""]) + draw(st.sampled_from(["", ",sni=h"]))]


# One faulty site line per common rejection reason; each opens a random file of its own below.
FAULTS = {
    "port": lambda name: f"{name} lan http://svc:65536",
    "CA file": lambda name: f"{name} lan https://svc:443 ca=missing.pem",
    "upstream": lambda name: f"{name} lan http://svc",
    "fields": lambda name: f"{name} lan http://svc:80 - extra",
    "control": lambda name: f"{name} lan http://svc:80 -\x01",
    "duplicate": lambda name: "ingress lan http://svc:80",
}


@st.composite
def sites_lines(draw):
    n = draw(st.integers(0, 4))
    # two files in five are clean (only valid lines, comments and blanks), so accepted files with
    # sites in them are common; the rest get the hostile columns and control characters
    clean = draw(st.integers(0, 4)) >= 3
    out = []
    for i in range(n):
        kind = draw(st.integers(0, 9))
        if kind == 0:
            out.append("")
        elif kind == 1:
            out.append("# a comment " + draw(junk))
        else:
            cols = draw(good_site())
            cols[0] = unique_name(cols[0], "s", i)
            if not clean and draw(st.integers(0, 1)) == 0 and cols[2].startswith("https"):  # a CA file that is not there
                cols[3] = "ca=missing.pem"
            if not clean and draw(st.integers(0, 1)) == 0:  # one column replaced by something hostile
                i = draw(st.sampled_from([0, 0, 1, 2, 2, 3]))
                cols[i] = draw([name_f, access_f, upstream_f, tls_f][i])
            cols = [c for c in cols if c is not None]
            if not clean and draw(st.integers(0, 10)) == 0:
                cols = cols[: draw(st.integers(1, 3))]
            if not clean and draw(st.integers(0, 12)) == 0:
                cols.append("extra")
            line = draw(st.sampled_from(["", " ", "\t"])) + draw(sep).join(cols)
            if draw(st.integers(0, 6)) == 0:
                line += " # note " + draw(st.sampled_from(["", "x", "http://a:1"]))
            if not clean and draw(st.integers(0, 14)) == 0:  # a control character, in the data or only in a comment
                line += draw(st.sampled_from(["", " # c"])) + draw(st.sampled_from(["\x01", "\x7f", "\r", "\x1b"]))
            out.append(line)
    return out


ip_f = st.one_of(st.sampled_from(["192.0.2.9", "100.64.0.9", "-", "", "1.2.3", "1.2.3.4.5", "a.b.c.d", "999.1.1.1", "::1"]),
                 st.tuples(*[st.integers(0, 300)] * 4).map(lambda t: ".".join(map(str, t))), junk)


@st.composite
def hosts_lines(draw):
    n = draw(st.integers(0, 4))
    clean = draw(st.integers(0, 4)) >= 3
    out = []
    for i in range(n):
        kind = draw(st.integers(0, 8))
        if kind == 0:
            out.append("")
        elif kind == 1:
            out.append("# " + draw(junk))
        else:
            cols = [unique_name(draw(name_pool), "h", i), draw(st.sampled_from(["192.0.2.9", "10.1.2.3"])),
                    draw(st.sampled_from(["-", "100.64.0.9", None]))]
            if not clean and draw(st.integers(0, 4)) == 0:
                i = draw(st.integers(0, 2))
                cols[i] = draw([name_f, ip_f, ip_f][i])
            cols = [c for c in cols if c is not None]
            if not clean and draw(st.integers(0, 12)) == 0:
                cols.append("extra")
            line = draw(sep).join(cols)
            if not clean and draw(st.integers(0, 14)) == 0:  # a control character, in the data or only in a comment
                line += draw(st.sampled_from(["", " # c"])) + draw(st.sampled_from(["\x01", "\x7f", "\r", "\x1b"]))
            out.append(line)
    return out


def join(lines, draw_nl):
    nl = "\r\n" if draw_nl == 1 else "\n"
    text = nl.join(lines)
    if draw_nl == 2 and text:
        text += "\n"
    return text


valid_quad = st.tuples(*[st.integers(0, 255)] * 4).map(lambda t: ".".join(map(str, t)))
# valid, one component off (out of shape: too few or too many, or a letter), or junk
addr_f = st.one_of(
    valid_quad, valid_quad, valid_quad,
    valid_quad.map(lambda a: a + ".7"),
    valid_quad.map(lambda a: a.rsplit(".", 1)[0]),
    valid_quad.map(lambda a: a.replace(".", "a", 1)),
    st.text(alphabet="0123456789.a:- ", min_size=1, max_size=18))


# ---------------------------------------------------------- reference render

def expected_site_block(name, access, upstream, tls):
    b = f"\n{name}.lan {{\n"
    if access == "tailnet":
        b += "\timport tailnet_only\n"
    b += f"\treverse_proxy {upstream} {{\n"
    if upstream.startswith("https://"):
        m = TLS.fullmatch(tls)
        b += f"\t\ttransport http {{\n\t\t\ttls_trust_pool file {{CAS}}/{m.group(1)}\n"
        if m.group(3):
            b += f"\t\t\ttls_server_name {m.group(3)}\n"
        b += "\t\t}\n"
    else:
        b += '\t\theader_down Location "^http://([a-z0-9-]+\\.lan)([:/]|$)" "https://$1$2"\n'
    b += "\t}\n}\n"
    return b


@st.composite
def valid_config(draw):
    pool = draw(st.lists(names_good.filter(lambda n: n != "ingress"), min_size=0, max_size=8, unique=True))
    k = draw(st.integers(0, len(pool)))
    site_names, host_names = pool[:k], pool[k:]
    sites = []
    for n in site_names:
        access = draw(st.sampled_from(["lan", "tailnet"]))
        host = draw(st.sampled_from(["192.0.2.9", "svc", "a.b-c", "[::1]", "[fd7a:115c:a1e0::1]", "100.64.0.9"]))
        port = draw(st.integers(1, 65535))
        if draw(st.booleans()):
            up, tls = f"http://{host}:{port}", draw(st.sampled_from(["-", ""]))
        else:
            ca = draw(st.sampled_from(CA_FILES))
            sni = draw(st.sampled_from(["", ",sni=pve-host", ",sni=127.0.0.1"]))
            up, tls = f"https://{host}:{port}", f"ca={ca}{sni}"
        sites.append((n, access, up, tls))
    hosts = []
    for n in host_names:
        lan = draw(st.sampled_from(["192.0.2.30", "10.0.0.1"]))
        ts = draw(st.sampled_from(["-", "", "100.64.0.9"]))
        hosts.append((n, lan, ts))
    return sites, hosts


# -------------------------------------------------------------------- tests

REJECT_REASONS = {
    "control character": "control", "too many fields": "fields", "bad name": "name", "duplicate name": "duplicate",
    "access must be": "access", "bad upstream": "upstream", "upstream port above": "port",
    "needs tls": "tls shape", "CA file": "CA file", "tls must be -": "tls on http",
    "lan_ip is not": "host lan_ip", "tailnet_ip must be": "host tailnet_ip"}


def reject_reason(stderr):
    for text, key in REJECT_REASONS.items():
        if text in stderr:
            return key
    return "other"


class RenderGrammar(unittest.TestCase):
    seen_addr = {}
    failed = False
    # Counted per test: the fixed sweep must not be able to satisfy the guard for the random draw.
    seen_random = {}
    seen_example = {}
    seen_sweep = {}

    @classmethod
    def tearDownClass(cls):
        # A grammar test that only ever saw rejects, or only empty files, would prove nothing. The
        # random test must itself reach accepted non-empty files, every kind of site, and each
        # rejection reason that a generator branch exists for.
        s = {k: cls.seen_random.get(k, 0) + cls.seen_example.get(k, 0) for k in {*cls.seen_random, *cls.seen_example}}
        if cls.failed:  # a failing run shrinks and replays inputs; its counts say nothing
            return
        print(f"\ngenerated grammar inputs: {dict(sorted(cls.seen_random.items()))}\nexplicit-example inputs: {dict(sorted(cls.seen_example.items()))}\nsweep grammar inputs: {dict(sorted(cls.seen_sweep.items()))}")
        # the explicit @example cases guarantee every outcome below on any run, however few examples
        need = ["rejected", "accepted_nonempty", "accepted_site", "accepted_https_site", "accepted_sni",
                "accepted_hosts_line"] + [f"reject:{k}" for k in REJECT_REASONS.values()]
        if FULL_RUN:  # the generator itself must reach the common outcomes too, not only the examples
            need += ["accepted"]
            # Only the common outcomes: render.sh stops at the first bad line and Hypothesis draws are
            # correlated, so one rejection reason can be absent from a run by chance. Each reason has
            # its own random files in test_each_fault_is_named_in_a_random_file instead.
            for k in ("accepted_site", "accepted_https_site", "accepted_hosts_line", "rejected"):
                assert cls.seen_random.get(k, 0) > 0, f"the generator itself never drew {k} (explicit examples aside): {cls.seen_random}"
        missing = [k for k in need if not s.get(k)]
        assert not missing, f"the random grammar test never produced {missing}: {s}"
        assert cls.seen_sweep.get("accepted") and cls.seen_sweep.get("rejected"), cls.seen_sweep

    def agree(self, sites, hosts, seen=None):
        seen = cls_seen = self.seen_sweep if seen is None else seen
        want = model(sites, hosts)
        p, files, tmp = render(sites, hosts)

        def bump(k):
            cls_seen[k] = cls_seen.get(k, 0) + 1
            if seen is self.seen_random:  # event() is only legal inside a Hypothesis test
                event(k)
        if want is None:
            bump("accepted")
            lines = [fields_of(l) for l in logical_lines(sites)]
            hl = [fields_of(l) for l in logical_lines(hosts)]
            if any(lines) or any(hl):
                bump("accepted_nonempty")
            if any(lines):
                bump("accepted_site")
            if any(hl):
                bump("accepted_hosts_line")
            if any(f and f[2:3] and f[2].startswith("https") for f in lines):
                bump("accepted_https_site")
            if any(f and len(f) > 3 and "sni=" in f[3] for f in lines):
                bump("accepted_sni")
        else:
            bump("rejected")
            bump("reject:" + reject_reason(p.stderr))
        try:
            if want is None:
                self.assertEqual(p.returncode, 0, f"model accepts, render.sh rejected: {p.stderr!r}\nsites={sites!r}\nhosts={hosts!r}")
            else:
                self.assertEqual(p.returncode, 1, f"model rejects at {want}, render.sh rc={p.returncode} {p.stderr!r}\nsites={sites!r}\nhosts={hosts!r}")
                which, n = want
                path = tmp / f"{which}.tsv"
                self.assertTrue(p.stderr.startswith(f"render.sh: {path}:{n}: "),
                                f"expected the error to name {path}:{n}, got {p.stderr!r}")
        except AssertionError:
            type(self).failed = True
            raise
        finally:
            cleanup(tmp)

    # One explicit example per outcome, so every accept and every rejection reason is produced on
    # every run whatever the generator draws; the counters in tearDownClass assert it.
    @example(["web lan http://192.0.2.9:80 -"], ["h 192.0.2.30 -"], 0, 0, True)  # accepted site, http
    @example(["web tailnet https://svc:8006 ca=w.pem,sni=h"], [], 2, 1, True)  # accepted https + sni
    @example(["web lan http://a:1 -\x01"], [], 0, 0, True)  # control
    @example(["web lan http://a:1 -", "web lan http://a:2 -"], [], 0, 0, True)  # duplicate
    @example(["A lan http://a:1 -"], [], 0, 0, True)  # name
    @example(["web wan http://a:1 -"], [], 0, 0, True)  # access
    @example(["web lan http://a -"], [], 0, 0, True)  # upstream
    @example(["web lan http://a:65536 -"], [], 0, 0, True)  # port
    @example(["web lan https://a:1 -"], [], 0, 0, True)  # tls shape
    @example(["web lan https://a:1 ca=missing.pem"], [], 0, 0, True)  # CA file
    @example(["web lan http://a:1 ca=w.pem"], [], 0, 0, True)  # tls on http
    @example(["web lan http://a:1 - extra"], [], 0, 0, True)  # fields
    @example([], ["h 999 -"], 0, 0, True)  # host lan_ip
    @example([], ["h 1.2.3.4 x"], 0, 0, True)  # host tailnet_ip
    @PROFILE
    @given(sites_lines(), hosts_lines(), st.integers(0, 2), st.integers(0, 2), st.just(False))
    def test_render_accepts_exactly_the_documented_grammar(self, s_lines, h_lines, s_nl, h_nl, explicit):
        # the explicit examples are counted apart, so the generator's own reach is what the guard sees
        self.agree(join(s_lines, s_nl), join(h_lines, h_nl), self.seen_example if explicit else self.seen_random)

    def test_each_fault_is_named_in_a_random_file(self):
        """Every common fault, opening a file whose other lines and hosts are random."""
        for reason, line in FAULTS.items():
            seen = {}

            @settings(PROFILE, max_examples=max(1, EXAMPLES // 10))
            @given(names_good, sites_lines(), hosts_lines())
            def check(name, s_lines, h_lines):
                self.agree(join([line(unique_name(name, "f", 0)), *s_lines], 0), join(h_lines, 0), seen)

            with self.subTest(fault=reason):
                check()
                self.assertEqual(set(seen), {"rejected", f"reject:{reason}"}, seen)

    def test_every_near_miss_value_is_judged_like_the_model(self):
        """Exhaustive over a finite set of boundary values: one good line with one column replaced.

        The random test above finds the unexpected; this sweep makes sure each documented boundary
        (case, length of port, path, userinfo, missing CA, ...) is hit on every run."""
        near = {
            0: ["A", "a_b", "a.b", "-a", "a-", "ingress", "a b", "é", "0", "a", "a-b"],
            1: ["LAN", "wan", "-", "lan,tailnet", "tailnet", "lan"],
            2: ["http://a:80/", "http://u@a:80", "http://a", "http://{env.X}:80", "http://a:80?x", "http://a:65536",
                "http://a:65535", "http://a:100000", "http://A:80", "http://a.:80", "http://-a:80", "http://[::g]:80",
                "http://a:80/x", "https://a:80/", "http://a:0", "http://a:00080", "http://[::1]:80", "ftp://a:80",
                "HTTP://a:80", "http://a:80:80", "http:/a:80", "http://:80", "http://a:8 0"],
            3: ["-", "ca=pve-root-ca.pem", "ca=missing.pem", "ca=../x", "ca=a/b", "ca=sub/x.pem", "ca=../cas/w.pem", "ca=.", "ca=..", "ca=a_b-1.crt,sni=x",
                "ca=w.pem,sni=", "ca=w.pem,sni=a b", "ca=w.pem,sni=a_b", "ca=w.pem,sni=a/b", "ca=w.pem,sni={env.X}", "ca=w.pem,sni=a;b", "ca=w.pem,", "CA=w.pem", "ca=w.pem,sni=127.0.0.1", "x"],
        }
        good = ["web", "lan", "http://192.0.2.9:80", "-"]
        for col, values in near.items():
            for v in values:
                cols = list(good)
                cols[col] = v
                if col == 2 and v.startswith("https"):
                    cols[3] = "ca=w.pem"
                if col == 3:  # a tls value is only meaningful on an https upstream
                    for up in ("https://a:1", "http://a:1"):
                        cols[2] = up
                        self.agree("\t".join(cols) + "\n", "")
                self.agree("\t".join(cols) + "\n", "")
                # the same value on the second line of the file names line 2
                self.agree("ok lan http://a:1 -\n" + "\t".join(cols) + "\n", "")
        for v in ["999.1.1.1", "1.2.3", "1.2.3.4.5", "::1", "-", "a.b.c.d", "1.2.3.4 ", "01.02.03.04"]:
            self.agree("", f"h {v} -\n")
            self.agree("", f"h 192.0.2.1 {v}\n")
        for extra in ("\x01", "\x7f", "\x1b", "\r", " # c\x01"):
            self.agree("web lan http://a:1 -" + extra + "\n", "")
            self.agree("# c" + extra + "\n", "")
            self.agree("", "h 1.2.3.4" + extra + "\n")
        self.agree("web lan http://a:1 - extra\n", "")
        self.agree("web lan http://a:1\n", "")
        self.agree("web lan\n", "")
        self.agree("web\n", "")
        self.agree("web lan http://a:1 -\r\n\r\n", "")
        self.agree("web lan http://a:1 -\nweb lan http://a:1 -\n", "")
        self.agree("web lan http://a:1 -\n", "web 1.2.3.4\n")
        self.agree("", "ingress 1.2.3.4\n")
        self.agree("", "h 1.2.3.4 - x\n")

    @PROFILE
    @given(addr_f, addr_f)
    @example("192.0.2.1", "100.64.0.1")
    @example("192.0.2.1", "x")
    @example("x", "100.64.0.1")
    @example("x", "y")
    @example("1.2.3", "1.2.3.4")
    @example("1.2.3.4", "1.2.3.4.5")
    @example("999.1.1.1", "01.02.03.04")
    def test_bad_addresses_on_the_command_line_exit_2(self, lan, ts):
        want_lan, want_ts = bool(IPV4.fullmatch(lan)), bool(IPV4.fullmatch(ts))
        kind = ("ok" if want_lan else "bad", "ok" if want_ts else "bad")
        self.seen_addr[kind] = self.seen_addr.get(kind, 0) + 1
        event(f"lan {kind[0]}, tailnet {kind[1]}")
        p, files, tmp = render("", "", lan, ts)
        try:
            if want_lan and want_ts:
                self.assertEqual(p.returncode, 0, f"--lan-ip {lan!r} --tailnet-ip {ts!r}: {p.stderr}")
            else:
                # the first bad address named is the one reported: --lan-ip is checked before --tailnet-ip
                self.assertEqual(p.returncode, 2, f"--lan-ip {lan!r} --tailnet-ip {ts!r}")
                self.assertIn("--lan-ip is not" if not want_lan else "--tailnet-ip is not", p.stderr)
        except AssertionError:
            type(self).failed = True
            raise
        finally:
            cleanup(tmp)

    def test_zz_every_address_combination_was_drawn(self):
        """Runs after the addresses test (unittest sorts by name): all four combinations must have been generated."""
        if FULL_RUN and self.seen_addr:
            for kind in (("ok", "ok"), ("ok", "bad"), ("bad", "ok"), ("bad", "bad")):
                self.assertGreater(self.seen_addr.get(kind, 0), 0, f"never drew {kind}: {self.seen_addr}")


class RenderOutput(unittest.TestCase):
    @PROFILE
    @given(valid_config())
    def test_every_output_file_is_exactly_what_the_tables_document(self, cfg):
        sites, hosts = cfg
        s_text = "".join(f"{n}\t{a}\t{u}\t{t}\n" for n, a, u, t in sites)
        h_text = "".join(f"{n}\t{l}\t{t}\n" for n, l, t in hosts)
        p, files, tmp = render(s_text, h_text)
        try:
            self.assertEqual(p.returncode, 0, p.stderr)
            caddy = files["Caddyfile"]
            # 1. site blocks are exactly the reference blocks, in order, after the fixed head
            tail = "".join(expected_site_block(*s).replace("{CAS}", str(tmp / "cas")) for s in sites)
            self.assertTrue(caddy.endswith(tail), "site blocks differ from the reference")
            head = caddy[: len(caddy) - len(tail)]
            # 2. the head has no site data and the documented global block
            self.assertIn("\tcert_issuer internal {\n\t\tlifetime 72h\n\t}\n", head)
            self.assertIn("\tskip_install_trust\n", head)
            code = [l.strip() for l in head.splitlines() if not l.strip().startswith("#")]
            self.assertFalse([l for l in code if "local_certs" in l], "local_certs cannot be combined with cert_issuer")
            self.assertEqual(sum(1 for l in code if l.startswith("cert_issuer")), 1)
            # 3. whole-file bans
            for banned in ("insecure", "client_ip", "X-Forwarded", "trusted_proxies", "{env.", "{$", "import ../"):
                self.assertNotIn(banned, caddy)
            # 4. the tailnet snippet is the only access rule, and it tests the connecting address
            self.assertIn("@outside not remote_ip 100.64.0.0/10 fd7a:115c:a1e0::/48\n\tabort @outside", head)
            self.assertEqual(caddy.count("import tailnet_only"), sum(1 for s in sites if s[1] == "tailnet"))
            # 5. hosts files
            hl = ["# Rendered by ingress/render.sh. Answers for LAN clients.", f"{LAN} ingress.lan"]
            ht = ["# Rendered by ingress/render.sh. Answers for tailnet clients.", f"{TS} ingress.lan"]
            for n, a, _u, _t in sites:
                hl.append(f"{LAN if a == 'lan' else TS} {n}.lan")
                ht.append(f"{TS} {n}.lan")
            for n, lan, ts in hosts:
                ts = ts if ts not in ("", "-") else lan
                hl.append(f"{lan} {n}.lan")
                ht.append(f"{ts} {n}.lan")
            self.assertEqual(files["hosts-lan"], "\n".join(hl) + "\n")
            self.assertEqual(files["hosts-tailnet"], "\n".join(ht) + "\n")
            # 6. dnsmasq: each instance listens on its own address only, is authoritative for .lan,
            #    and forwards only to the public resolvers
            for fname, addr, hf in (("dnsmasq-lan.conf", LAN, "hosts-lan"), ("dnsmasq-tailnet.conf", TS, "hosts-tailnet")):
                lines = [l for l in files[fname].splitlines() if l and not l.startswith("#")]
                self.assertEqual([l for l in lines if l.startswith("listen-address=")], [f"listen-address={addr}"])
                self.assertIn("local=/lan/", lines)
                self.assertIn("no-resolv", lines)
                self.assertIn(f"addn-hosts=/etc/ingress/rendered/{hf}", lines)
                self.assertEqual(sorted(l for l in lines if l.startswith("server=")), ["server=1.0.0.1", "server=1.1.1.1"])
                self.assertFalse([l for l in lines if l.startswith(("interface=", "address="))])
        finally:
            cleanup(tmp)


# ----------------------------------------------------------- verify-target

site_line = st.tuples(names_good, st.sampled_from(["lan", "tailnet"]))


@st.composite
def verify_files(draw):
    lines = []
    for _ in range(draw(st.integers(0, 6))):
        kind = draw(st.integers(0, 4))
        if kind == 0:
            lines.append("")
        elif kind == 1:
            lines.append("# lan " + draw(names_good) + " lan http://a:1 -")
        else:
            n, a = draw(site_line)
            line = f"{n} {a} http://192.0.2.1:80 -"
            if kind == 2:
                line = line.replace(" ", "\t")
            if draw(st.booleans()):
                line += "  # trailing"
            lines.append(line)
    nl = draw(st.sampled_from(["\n", "\r\n"]))
    return nl.join(lines) + (nl if lines else "")


class VerifyTarget(unittest.TestCase):
    @PROFILE
    @given(verify_files())
    @example("web\ttailnet\thttp://a:1\t-\r\nlan1\tlan\thttp://a:1\t-\r\n")
    @example("web tailnet http://a:1 -\r\n")
    @example("# lan x lan http://a:1 -\r\nweb lan http://a:1 - # t\r\n")
    def test_target_is_reachable_by_the_address_it_names(self, text):
        with tempfile.TemporaryDirectory(prefix="ingress-prop-") as tmp:
            f = pathlib.Path(tmp) / "sites.tsv"
            f.write_bytes(text.encode())
            p = subprocess.run([str(VERIFY), str(f), TS], capture_output=True, text=True, env=ENV, timeout=30)
            sites = []
            for line in text.replace("\r", "").split("\n"):
                parts = line.split("#", 1)[0].split()
                if parts:
                    sites.append((parts[0], parts[1]))
            if not sites:
                self.assertEqual(p.returncode, 1)
                return
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(p.stderr, "", "a success prints nothing on stderr")
            name, addr = p.stdout.split()
            lans = [n for n, a in sites if a == "lan"]
            # a lan site accepts any client, so 127.0.0.1 works; a tailnet site is refused from
            # 127.0.0.1, so it is only ever checked from the tailnet address
            if lans:
                self.assertEqual((name, addr), (lans[0], "127.0.0.1"))
            else:
                self.assertEqual((name, addr), (sites[0][0], TS))


# --------------------------------------------------------- docs and defaults

class DocsAndDefaults(unittest.TestCase):
    def docs(self):
        return sorted(list((MOD / "docs").glob("*.md")) + [MOD / "README.md"])

    def test_documented_container_memory_is_at_least_512_mib(self):
        """PR #45: 256 MB was documented and the container swapped. Every --memory the docs show must be >= 512."""
        seen = []
        for f in self.docs():
            for m in re.finditer(r"--memory\s+(\d+)", f.read_text()):
                seen.append((f.name, int(m.group(1))))
        self.assertTrue(seen, "no pve-guest.sh --memory example found in the docs")
        small = [s for s in seen if s[1] < 512]
        self.assertEqual(small, [], f"docs create a container below 512 MiB: {small}")

    def test_documented_lifetime_is_the_one_render_writes(self):
        """PR #45: the 72 h lifetime lives in render.sh and in certificates.md; they must agree and stay under the 7 day intermediate."""
        written = re.findall(r"lifetime (\d+)h", RENDER.read_text())
        self.assertEqual(len(written), 1, "render.sh must set exactly one leaf lifetime")
        hours = int(written[0])
        self.assertLess(hours, 7 * 24, "a leaf must expire before Caddy's 7 day intermediate")
        doc = (MOD / "docs" / "certificates.md").read_text()
        self.assertIn(f"lifetime {hours}h", doc)
        # The prose states the lifetime as "lifetime to 72 hours" (and contrasts it with Caddy's
        # "12 hour default"). Every `lifetime ... N hours` and every `lifetime Nh` in any doc
        # must be the one render.sh writes, and certificates.md must state it at least once.
        stated = {}
        for f in self.docs():
            text = f.read_text()
            prose = [int(h) for h in re.findall(r"\blifetime(?:\s+\w+){0,2}?\s+(\d+) hours?\b", text)]
            stated[f.name] = prose + [int(h) for h in re.findall(r"\blifetime (\d+)h\b", text)]
            if f.name == "certificates.md":
                self.assertTrue(prose, "certificates.md states no `lifetime ... N hours` in prose; the check would be vacuous")
        wrong = {name: hs for name, hs in stated.items() if any(h != hours for h in hs)}
        self.assertEqual(wrong, {}, f"docs name a different lifetime than render.sh's {hours}h")


if __name__ == "__main__":
    unittest.main(verbosity=2)
