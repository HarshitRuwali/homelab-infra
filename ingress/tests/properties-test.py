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

from hypothesis import HealthCheck, given, settings, strategies as st

HERE = pathlib.Path(__file__).resolve().parent
MOD = pathlib.Path(os.environ.get("INGRESS_DIR", HERE.parent)).resolve()
RENDER = MOD / "render.sh"
VERIFY = MOD / "verify-target.sh"
LAN, TS = "192.0.2.50", "100.64.0.50"
CA_FILES = ["pve-root-ca.pem", "w.pem", "a_b-1.crt"]
ENV = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LC_ALL": "C"}

PROFILE = settings(max_examples=int(os.environ.get("PROP_EXAMPLES", "120")), deadline=None,
                   database=None, suppress_health_check=list(HealthCheck))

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
name_f = st.one_of(names_good, names_good, st.sampled_from(["ingress", "-a", "a-", "A", "a_b", "a.b"]), junk)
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


POOL = ["grafana", "a", "b2", "nas", "x-y", "ingress"]


@st.composite
def good_site(draw):
    name = draw(st.sampled_from(POOL))
    access = draw(st.sampled_from(["lan", "tailnet"]))
    host = draw(st.sampled_from(["192.0.2.9", "svc", "[::1]"]))
    port = draw(st.one_of(st.integers(1, 65535), st.sampled_from([65535, 65536, 65537, 0])))
    if draw(st.booleans()):
        return [name, access, f"http://{host}:{port}", draw(st.sampled_from(["-", None]))]
    return [name, access, f"https://{host}:{port}", draw(st.sampled_from(CA_FILES)).join(["ca=", ""]) + draw(st.sampled_from(["", ",sni=h"]))]


@st.composite
def sites_lines(draw):
    n = draw(st.integers(0, 4))
    out = []
    for _ in range(n):
        kind = draw(st.integers(0, 9))
        if kind == 0:
            out.append("")
        elif kind == 1:
            out.append("# a comment " + draw(junk))
        else:
            cols = draw(good_site())
            if draw(st.integers(0, 2)) == 0:  # one column replaced by something hostile
                i = draw(st.sampled_from([0, 1, 2, 2, 3]))
                cols[i] = draw([name_f, access_f, upstream_f, tls_f][i])
            cols = [c for c in cols if c is not None]
            if draw(st.integers(0, 10)) == 0:
                cols = cols[: draw(st.integers(1, 3))]
            if draw(st.integers(0, 12)) == 0:
                cols.append("extra")
            line = draw(st.sampled_from(["", " ", "\t"])) + draw(sep).join(cols)
            if draw(st.integers(0, 6)) == 0:
                line += " # note " + draw(st.sampled_from(["", "x", "http://a:1"]))
            if draw(st.integers(0, 10)) == 0:  # a control character, in the data or only in a comment
                line += draw(st.sampled_from(["", " # c"])) + draw(st.sampled_from(["\x01", "\x7f", "\r", "\x1b"]))
            out.append(line)
    return out


ip_f = st.one_of(st.sampled_from(["192.0.2.9", "100.64.0.9", "-", "", "1.2.3", "1.2.3.4.5", "a.b.c.d", "999.1.1.1", "::1"]),
                 st.tuples(*[st.integers(0, 300)] * 4).map(lambda t: ".".join(map(str, t))), junk)


@st.composite
def hosts_lines(draw):
    n = draw(st.integers(0, 4))
    out = []
    for _ in range(n):
        kind = draw(st.integers(0, 8))
        if kind == 0:
            out.append("")
        elif kind == 1:
            out.append("# " + draw(junk))
        else:
            cols = [draw(st.sampled_from(POOL)), draw(st.sampled_from(["192.0.2.9", "10.1.2.3"])),
                    draw(st.sampled_from(["-", "100.64.0.9", None]))]
            if draw(st.integers(0, 4)) == 0:
                i = draw(st.integers(0, 2))
                cols[i] = draw([name_f, ip_f, ip_f][i])
            cols = [c for c in cols if c is not None]
            if draw(st.integers(0, 12)) == 0:
                cols.append("extra")
            out.append(draw(sep).join(cols))
    return out


def join(lines, draw_nl):
    nl = "\r\n" if draw_nl == 1 else "\n"
    text = nl.join(lines)
    if draw_nl == 2 and text:
        text += "\n"
    return text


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

class RenderGrammar(unittest.TestCase):
    seen = {"accepted": 0, "rejected": 0, "accepted_nonempty": 0}

    @classmethod
    def tearDownClass(cls):
        # A grammar test that only ever saw rejects, or only empty files, would prove nothing.
        print(f"\ngrammar test inputs: {cls.seen}")
        assert cls.seen["accepted_nonempty"] > 0 and cls.seen["rejected"] > 0, cls.seen

    def agree(self, sites, hosts):
        want = model(sites, hosts)
        p, files, tmp = render(sites, hosts)
        self.seen["accepted" if want is None else "rejected"] += 1
        if want is None and any(fields_of(l) for l in logical_lines(sites + "\n" + hosts)):
            self.seen["accepted_nonempty"] += 1
        try:
            if want is None:
                self.assertEqual(p.returncode, 0, f"model accepts, render.sh rejected: {p.stderr!r}\nsites={sites!r}\nhosts={hosts!r}")
            else:
                self.assertEqual(p.returncode, 1, f"model rejects at {want}, render.sh rc={p.returncode} {p.stderr!r}\nsites={sites!r}\nhosts={hosts!r}")
                which, n = want
                path = tmp / f"{which}.tsv"
                self.assertTrue(p.stderr.startswith(f"render.sh: {path}:{n}: "),
                                f"expected the error to name {path}:{n}, got {p.stderr!r}")
        finally:
            cleanup(tmp)

    @PROFILE
    @given(sites_lines(), hosts_lines(), st.integers(0, 2), st.integers(0, 2))
    def test_render_accepts_exactly_the_documented_grammar(self, s_lines, h_lines, s_nl, h_nl):
        self.agree(join(s_lines, s_nl), join(h_lines, h_nl))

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
    @given(st.text(alphabet="0123456789.a:- ", max_size=18), st.text(alphabet="0123456789.a:- ", max_size=18))
    def test_bad_addresses_on_the_command_line_exit_2(self, lan, ts):
        lan, ts = lan or "x", ts or "x"
        want_ok = bool(IPV4.fullmatch(lan)) and bool(IPV4.fullmatch(ts))
        p, files, tmp = render("", "", lan, ts)
        try:
            self.assertEqual(p.returncode == 0, want_ok, p.stderr)
            if not want_ok:
                self.assertEqual(p.returncode, 2)
        finally:
            cleanup(tmp)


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
        self.assertRegex(doc, rf"\b{hours} hours?\b")
        self.assertIn(f"lifetime {hours}h", doc)
        for f in self.docs():
            stale = re.findall(r"\b(\d+) hours? (?:leaf|lifetime)", f.read_text())
            self.assertTrue(all(int(s) == hours for s in stale), f"{f.name} names a different lifetime: {stale}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
