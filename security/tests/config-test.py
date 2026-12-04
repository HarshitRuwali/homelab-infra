#!/usr/bin/env python3
"""Exhaustive property checks for the security module's scripts and docs.

The input space of each check is finite (every installer script, every guest,
every published-version combination, every HTTP status class, every curl
call), so each check enumerates all of it. Standard library only, no root, no
network, no package installed: the scripts run against shims that log every
call and change nothing.

    python3 -I security/tests/config-test.py        # or ./tests/run.sh

SECURITY_DIR_UNDER_TEST points the test at another copy of the module (used to
run it against the code before a fix, e.g. `git archive <sha>^ security`).

Properties, and the change each one guards:

  * upgrade-sec-wazuh.sh changes nothing, and exits non-zero, unless apt
    publishes the target version of all three packages: every one of the 8
    publish/withhold combinations, plus a missing package, a downgrade and no
    candidate. (eace429: the check was added after the script stopped services
    first and failed halfway.)
  * its dashboard check passes only on a 2xx or 3xx status, for every status
    class. (eace429: it only printed the code.)
  * a refused API call (HTTP 4xx or 5xx) stops the script before the indexer is
    stopped, for each of the calls that must not be ignored. (eace429: `curl -f`.)
  * every curl call in the module's scripts turns an HTTP error into a failure,
    unless it only reads a status code.
  * without --apply no installer script runs a mutating tool (dry run is the
    default, and the default must be safe), and every script parses.
  * provision-security-stack.sh and docs/reference/index.md describe the same
    guests, and the documented totals are the sums of the rows. (PR #46: the
    guest was resized in the script and the docs had to follow.)
  * --only with any one-character edit of a guest name, including regex
    metacharacters, exits 2 before it touches anything, and a real name is
    accepted. (The script's own comment: a typo used to print a green "RAM
    fits: 0 MB" and exit 0; 45188d3 made the match literal.)
  * the packages upgrade-sec-wazuh.sh releases are exactly the ones
    install-sec-wazuh.sh holds, and every subset of them is held again after the
    upgrade, whether it succeeds or stops at a refused call or a failed install.
    A dry run releases nothing. (008beed, 307148d)
  * configure-sec-wazuh.sh --apply exits 0 only if the agent group exists, for a
    group that appears on any call from the 1st to beyond the 30-try loop, and
    never calls agent_groups while the manager is stopped. (008beed: it printed
    a warning, exited 0, and the script reported success with no group.)
  * a missing or empty input file stops an --apply before any mutating call.
    (9b34adf)
  * download_file refuses plain http (real curl against a local server), and
    replaces the destination only with a complete, non-empty download; every
    curl and wget in the module is https-only, and one that follows redirects
    pins --proto and --proto-redir. (45188d3, 9b34adf)
  * the guests sit in VMIDs 110 to 119 and every doc quotes the same ids (6b60c9e);
    the sec-wazuh disk holds the documented disk budget with a quarter free
    (cb99095).
  * every test file is run by tests/run.sh and named in the README.
"""
import itertools
import os
import pathlib
import re
import shutil
import stat
import subprocess
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
SEC = pathlib.Path(os.environ.get("SECURITY_DIR_UNDER_TEST", HERE.parent)).resolve()
INSTALL = SEC / "install"
BASE_PATH = "/usr/bin:/bin"

PACKAGES = ["wazuh-indexer", "wazuh-manager", "wazuh-dashboard"]


# ----------------------------------------------------------------- sandbox

SHIM = r"""#!/bin/bash
name="$(basename "$0")"
printf '%s\n' "$name $*" >>"$CALLS"
has_fail_flag() { for a in "$@"; do case "$a" in --fail*) return 0 ;; -[a-zA-Z]*) [[ "$a" == *f* ]] && return 0 ;; esac; done; return 1; }
case "$name" in
  apt-cache)
    if [[ "$1" == policy ]]; then echo "  Candidate: $(cat "$STATE/candidate")"
    elif [[ "$1" == madison ]]; then
      [[ -f "$STATE/published.$2" ]] && while read -r v; do echo " $2 | $v | https://packages.example stable/main amd64 Packages"; done <"$STATE/published.$2"
    fi ;;
  dpkg-query)
    pkg="${@: -1}"
    if [[ "$*" == *"-f"* ]]; then [[ -f "$STATE/installed.$pkg" ]] || exit 1; printf '%s' "$(cat "$STATE/installed.$pkg")"
    else for p in "$@"; do [[ "$p" == -W ]] || echo "$p $(cat "$STATE/installed.$p" 2>/dev/null)"; done; fi ;;
  apt-mark)
    case "$1" in
      showhold) cat "$STATE/held" ;;
      hold) { cat "$STATE/held"; printf '%s\n' "${@:2}"; } | sort -u >"$STATE/held.new"; /bin/mv "$STATE/held.new" "$STATE/held" ;;
      unhold) for p in "${@:2}"; do grep -vxF -- "$p" "$STATE/held" >"$STATE/held.new"; /bin/mv "$STATE/held.new" "$STATE/held"; done ;;
    esac ;;
  apt-get) [[ "$1" == install && "$(cat "$STATE/fail")" == install ]] && exit 100 ;;
  systemctl)
    [[ "$1" == is-active ]] && echo active
    [[ "$*" == "start wazuh-manager" ]] && : >"$STATE/manager_up"
    [[ "$*" == "stop wazuh-manager" ]] && /bin/rm -f "$STATE/manager_up" ;;
  openssl) echo same-key ;;
  curl)
    args="$*"
    # " -w " as a word: a temporary directory name such as sec-prop-w7p... contains "-w" too
    if [[ " $args " == *" -w "* ]]; then printf '%s' "$(cat "$STATE/code")"; exit 0; fi
    if [[ "$args" == *raw.githubusercontent.com* ]]; then exit 6; fi
    fail=""
    [[ "$args" == *"_cluster/health"* && "$(cat "$STATE/fail")" == health ]] && fail=1
    [[ "$args" == *"-X PUT"* && "$(cat "$STATE/fail")" == put ]] && fail=1
    [[ "$args" == *"_flush"* && "$(cat "$STATE/fail")" == flush ]] && fail=1
    if [[ -n "$fail" ]]; then
      # a server answering 503: curl exits 22 only when told to fail on HTTP errors
      if has_fail_flag "$@"; then echo "curl: (22) The requested URL returned error: 503" >&2; exit 22; fi
      echo '{"error":"service unavailable","status":503}'; exit 0
    fi
    echo '{"status":"green"}' ;;
  *) : ;;
esac
exit 0
"""
TOOLS = ["apt-get", "apt-cache", "apt-mark", "dpkg-query", "systemctl", "curl", "tar", "install", "cp", "filebeat",
         "sleep", "wget", "docker", "mkdir", "mv", "chmod", "chown", "rm", "cscli", "crowdsec", "pveam", "qm", "pct", "pvesm",
         "python3", "openssl"]

# Stands in for /var/ossec/bin/agent_groups. Like the real one it prints a message and exits 0 whether or not it
# did anything, and it only creates the group while the manager is running, from the Nth running call on.
AGENT_GROUPS = r"""#!/bin/bash
up=down; [[ -f "$STATE/manager_up" ]] && up=up
printf '%s\n' "agent_groups[$up] $*" >>"$CALLS"
if [[ $up == up ]]; then
  n=$(( $(cat "$STATE/attempts" 2>/dev/null || echo 0) + 1 )); echo "$n" >"$STATE/attempts"
  [[ $n -ge $(cat "$STATE/group_after") ]] && /bin/mkdir -p "$OSSEC/etc/shared/$3"
fi
echo "Some Wazuh daemons are not ready yet"
exit 0
"""


def is_mutating(call):
    name, _, rest = call.partition(" ")
    if name == "apt-get":
        return not rest.startswith("update")
    if name == "systemctl":
        return not rest.startswith("is-active")
    if name == "apt-mark":
        return "hold" in rest and "showhold" not in rest
    if name in ("tar", "install", "cp", "filebeat", "wget", "docker", "mkdir", "mv", "chmod", "chown", "cscli", "crowdsec",
                "pveam", "qm", "pct"):
        return True
    if name.startswith("agent_groups"):
        return True
    if name == "python3":
        return "_configure.py" in rest
    if name == "curl":
        return "-X PUT" in rest or "-X POST" in rest
    return False


class Sandbox:
    def __init__(self, script="upgrade-sec-wazuh.sh", extra_tools=()):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="sec-prop-"))
        self.inst = self.tmp / "install"
        shutil.copytree(INSTALL, self.inst)
        # no root in a test: the root check is the only line of _common.sh that is patched
        common = self.inst / "_common.sh"
        common.write_text(common.read_text().replace("[[ $EUID -eq 0 ]]", "true"))
        certs = self.tmp / "certs"
        certs.mkdir()
        for f in ("root-ca.pem", "admin.pem", "admin-key.pem"):
            (certs / f).write_text("x")
        self.ossec = self.tmp / "ossec"
        (self.ossec / "bin").mkdir(parents=True)
        (self.ossec / "etc" / "shared").mkdir(parents=True)
        ag = self.ossec / "bin" / "agent_groups"
        ag.write_text(AGENT_GROUPS)
        ag.chmod(0o755)
        authd = self.ossec / "bin" / "wazuh-authd"
        authd.write_text('#!/bin/bash\necho "wazuh-authd $*" >>"$CALLS"\n')
        authd.chmod(0o755)
        for f in self.inst.glob("*.sh"):
            f.write_text(f.read_text().replace("/etc/wazuh-indexer/certs", str(certs)).replace("/var/ossec", str(self.ossec)))
        self.shims = self.tmp / "shims"
        self.shims.mkdir()
        for t in TOOLS:
            p = self.shims / t
            p.write_text(SHIM)
            p.chmod(0o755)
        self.state = self.tmp / "state"
        self.state.mkdir()
        self.calls = self.tmp / "calls.log"
        self.calls.write_text("")
        self.set(candidate="4.9.0-1", fail="none", code="200", held="", group_after="1")
        for p in PACKAGES:
            self.set(**{f"published.{p}": "4.8.0-1\n4.9.0-1\n", f"installed.{p}": "4.8.0-1"})

    def set(self, **kw):
        for k, v in kw.items():
            if v is None:
                (self.state / k).unlink(missing_ok=True)
            else:
                (self.state / k).write_text(v)

    def run(self, script, *args, env=None):
        self.calls.write_text("")
        e = {"PATH": f"{self.shims}:{BASE_PATH}", "CALLS": str(self.calls), "STATE": str(self.state), "HOME": str(self.tmp),
             "LC_ALL": "C", "OSSEC": str(self.ossec)}
        e.update(env or {})
        p = subprocess.run(["bash", str(self.inst / script), *args], capture_output=True, text=True, env=e, timeout=60, cwd=self.tmp)
        calls = [c for c in self.calls.read_text().splitlines() if c]
        return p, calls

    def close(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


# --------------------------------------------------------------------- tests

class Upgrade(unittest.TestCase):
    def setUp(self):
        self.sb = Sandbox()
        self.addCleanup(self.sb.close)

    def test_the_sandbox_reaches_the_end_of_a_normal_upgrade(self):
        p, calls = self.sb.run("upgrade-sec-wazuh.sh", "--apply")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("systemctl stop wazuh-indexer", calls)
        self.assertEqual(len([c for c in calls if c.startswith("apt-get install")]), 3)

    def test_nothing_changes_unless_all_three_packages_publish_the_target(self):
        for flags in itertools.product([True, False], repeat=3):
            with self.subTest(publishes=dict(zip(PACKAGES, flags))):
                for pkg, has in zip(PACKAGES, flags):
                    self.sb.set(**{f"published.{pkg}": "4.8.0-1\n" + ("4.9.0-1\n" if has else "4.9.0-2\n")})
                p, calls = self.sb.run("upgrade-sec-wazuh.sh", "--apply")
                if all(flags):
                    self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                else:
                    self.assertNotEqual(p.returncode, 0)
                    self.assertEqual([c for c in calls if is_mutating(c)], [], "services were touched before the preflight failed")
                    missing = [pkg for pkg, has in zip(PACKAGES, flags) if not has]
                    self.assertIn(missing[0], p.stderr)  # the first one short of the target is named

    def test_missing_package_downgrade_and_no_candidate_change_nothing(self):
        cases = {
            "not installed": dict(**{"installed.wazuh-dashboard": None}),
            "downgrade": dict(**{"installed.wazuh-manager": "5.0.0-1"}),
            "no candidate": dict(candidate="(none)"),
            "empty candidate": dict(candidate=""),
        }
        for label, kw in cases.items():
            with self.subTest(label):
                sb = Sandbox()
                try:
                    sb.set(**kw)
                    p, calls = sb.run("upgrade-sec-wazuh.sh", "--apply")
                    self.assertNotEqual(p.returncode, 0)
                    self.assertEqual([c for c in calls if is_mutating(c)], [])
                finally:
                    sb.close()

    def test_dashboard_check_passes_only_on_2xx_and_3xx(self):
        # the boundaries of every status class, and the two non-numeric answers curl can print
        codes = ["", "000", "199", "200", "299", "300", "399", "400", "599", "abc"]
        for code in codes:
            with self.subTest(code=code):
                self.sb.set(code=code)
                p, _ = self.sb.run("upgrade-sec-wazuh.sh", "--apply")
                self.assertEqual(p.returncode == 0, code[:1] in ("2", "3") and len(code) == 3 and code.isdigit(),
                                 f"status {code!r}: exit {p.returncode}")

    def test_a_refused_api_call_stops_the_upgrade_before_the_indexer_is_stopped(self):
        for fail in ("health", "put", "flush"):
            with self.subTest(failing=fail):
                self.sb.set(fail=fail)
                p, calls = self.sb.run("upgrade-sec-wazuh.sh", "--apply")
                self.assertNotEqual(p.returncode, 0, f"an HTTP 503 on {fail} was treated as success")
                self.assertNotIn("systemctl stop wazuh-indexer", calls)
                self.assertEqual([c for c in calls if c.startswith("apt-get install")], [])


class Scripts(unittest.TestCase):
    SCRIPTS = sorted(p.name for p in INSTALL.glob("*.sh") if not p.name.startswith("_"))

    def test_there_are_scripts_to_check(self):
        self.assertGreaterEqual(len(self.SCRIPTS), 6)

    def test_every_script_parses(self):
        for f in [*INSTALL.glob("*.sh"), SEC / "provision-security-stack.sh", *(SEC / "opnsense").rglob("*.sh")]:
            with self.subTest(f.name):
                p = subprocess.run(["bash", "-n", str(f)], capture_output=True, text=True)
                self.assertEqual(p.returncode, 0, p.stderr)

    def test_a_dry_run_runs_no_mutating_tool(self):
        """The default (no --apply) must change nothing, for every installer script."""
        for script in self.SCRIPTS:
            with self.subTest(script):
                sb = Sandbox()
                try:
                    p, calls = sb.run(script)
                    self.assertIn("DRY RUN", p.stdout, p.stdout + p.stderr)
                    self.assertEqual([c for c in calls if is_mutating(c)], [], f"{script} ran a mutating tool in a dry run")
                finally:
                    sb.close()

    def test_every_curl_call_fails_on_an_http_error(self):
        """A 4xx or 5xx body must never pass for success: every curl needs -f/--fail, or only reads the status code."""
        pat = re.compile(r"(?:^|\$\(|\brun\s|\bif\s|[;|&]\s*|\{\s)curl\s(?P<rest>.*)")
        seen = 0
        for f in sorted([*SEC.rglob("*.sh")]):
            text = f.read_text().replace("\\\n", " ")
            for n, line in enumerate(text.splitlines(), 1):
                if line.lstrip().startswith("#"):
                    continue
                m = pat.search(line)
                if not m:
                    continue
                seen += 1
                rest = m.group("rest")
                flags = re.findall(r"(?:^|\s)(-[A-Za-z]+|--[a-z-]+)", rest)
                fails = any(fl.startswith("--fail") or (not fl.startswith("--") and "f" in fl) for fl in flags)
                status_only = "-w" in flags or any(fl.startswith("-") and not fl.startswith("--") and "w" in fl for fl in flags)
                self.assertTrue(fails or status_only, f"{f.relative_to(SEC)}:{n}: curl without -f/--fail: {line.strip()}")
        self.assertGreaterEqual(seen, 3, "the scan found no curl calls; the pattern is stale")


GUESTS_RE = re.compile(r'^\s*"([a-z-]+):(vm|lxc):(\d+):(\d+):(\d+):(\d+):(ssd|hdd):(trusted|sandbox)"\s*$', re.M)


def guests():
    text = (SEC / "provision-security-stack.sh").read_text()
    rows = [m.groups() for m in GUESTS_RE.finditer(text)]
    bridges = dict(re.findall(r'^(BRIDGE(?:_SANDBOX)?)="\$\{\1:-(vmbr\d+)\}"', text, re.M))
    return rows, bridges


class Provisioning(unittest.TestCase):
    def test_the_docs_describe_the_guests_the_script_creates(self):
        rows, bridges = guests()
        self.assertEqual(len(rows), 4)
        ref = (SEC / "docs" / "reference" / "index.md").read_text()
        table = {}
        for m in re.finditer(r"^\| `([a-z-]+)` \| (VM|LXC) \| (\d+) \| (\d+) \| ([\d.]+) (GB|MB) \| (\d+) GB \| (SSD|HDD) \| (trusted|sandbox) \(`(vmbr\d+)`\) \|$",
                             ref, re.M):
            table[m.group(1)] = m.groups()
        self.assertEqual(sorted(table), sorted(r[0] for r in rows), "guest table and GUESTS list name different guests")
        for name, typ, vmid, cores, mem, disk, tier, net in rows:
            _, dtyp, dvmid, dcores, dmem, dunit, ddisk, dtier, dnet, dbridge = table[name]
            with self.subTest(name):
                self.assertEqual((dtyp.lower(), dvmid, dcores, ddisk, dtier.lower(), dnet), (typ, vmid, cores, disk, tier, net))
                mem_mb = int(float(dmem) * (1024 if dunit == "GB" else 1))
                self.assertEqual(mem_mb, int(mem), f"docs say {dmem} {dunit}, script says {mem} MB")
                self.assertEqual(dbridge, bridges["BRIDGE" if net == "trusted" else "BRIDGE_SANDBOX"])

    def test_the_documented_totals_are_the_sums_of_the_rows(self):
        rows, _ = guests()
        cpu = sum(int(r[3]) for r in rows)
        ram_gb = sum(int(r[4]) for r in rows) / 1024
        disk = sum(int(r[5]) for r in rows)
        ssd = sum(int(r[5]) for r in rows if r[6] == "ssd")
        hdd = disk - ssd
        ref = (SEC / "docs" / "reference" / "index.md").read_text()
        m = re.search(r"Totals: \*\*(\d+) vCPU, ([\d.]+) GB RAM, (\d+) GB disk\*\*, of which (\d+) GB on SSD and (\d+) GB on\s+bulk storage", ref)
        self.assertTrue(m, "totals sentence not found")
        self.assertEqual((int(m.group(1)), float(m.group(2)), int(m.group(3)), int(m.group(4)), int(m.group(5))),
                         (cpu, ram_gb, disk, ssd, hdd))

    def test_vmids_and_names_are_unique_and_each_guest_has_an_installer(self):
        rows, _ = guests()
        self.assertEqual(len({r[0] for r in rows}), len(rows))
        self.assertEqual(len({r[2] for r in rows}), len(rows))
        for r in rows:
            self.assertTrue((INSTALL / f"install-{r[0]}.sh").is_file(), f"no install-{r[0]}.sh for guest {r[0]}")

    def test_guests_sit_in_the_security_vmid_range_and_every_doc_names_the_same_ids(self):
        """Guests are grouped by VMID range, security in 110 to 119 (6b60c9e); the docs quote the ids in three shapes."""
        rows, _ = guests()
        ids = {r[0]: int(r[2]) for r in rows}
        for name, vmid in ids.items():
            self.assertTrue(110 <= vmid <= 119, f"{name} has VMID {vmid}, outside the 110 to 119 range of the security stack")
        found = 0
        for doc in sorted((SEC / "docs").rglob("*.md")):
            text = doc.read_text()
            claims = [(m.group(1), m.group(2)) for m in re.finditer(r"`(sec-[a-z]+)` \((\d{3})\)", text)]
            claims += [(m.group(1), m.group(2)) for m in re.finditer(r"^\| `(sec-[a-z]+)` \|.*\| (\d{3}) \|$", text, re.M)]
            claims += [("sec-wazuh", m.group(1)) for m in re.finditer(r"qm resize (\d+) ", text)]
            for name, vmid in claims:
                found += 1
                self.assertEqual(int(vmid), ids[name], f"{doc.relative_to(SEC)} gives {name} VMID {vmid}")
        self.assertGreaterEqual(found, 9, "the docs scan found no VMIDs; the patterns are stale")

    def test_the_wazuh_disk_holds_the_documented_budget_with_a_quarter_free(self):
        """Sizing (cb99095): the rows of the disk budget table, the feed counted twice for its update, must fit in 75 percent of the disk."""
        rows, _ = guests()
        disk = int([r for r in rows if r[0] == "sec-wazuh"][0][5])
        ops = (SEC / "docs" / "operations" / "index.md").read_text()
        self.assertRegex(ops, r"25 percent of the disk free", "the free-space rule the budget relies on is gone from the docs")
        retention = int(re.search(r"ALERT_RETENTION_DAYS=\$\{ALERT_RETENTION_DAYS:-(\d+)\}",
                                  (INSTALL / "configure-sec-wazuh-cleanup.sh").read_text()).group(1))
        total_gb, seen = 0.0, 0
        for line in ops.splitlines():
            m = re.match(r"\| ([^|]+) \| (?:about|under) ([\d.]+) (GB|MB)( per day)? \| ([^|]*) \|$", line)
            if not m:
                continue
            seen += 1
            size = float(m.group(2)) / (1 if m.group(3) == "GB" else 1024)
            if m.group(4):
                size *= retention
            if "second copy" in m.group(5):
                size *= 2
            total_gb += size
        self.assertEqual(seen, 5, "the disk budget table changed shape")
        self.assertLessEqual(total_gb, disk * 0.75, f"{total_gb:.1f} GB of budget does not leave a quarter of {disk} GB free")

    def run_only(self, value):
        env = {"PATH": BASE_PATH, "HOME": "/nonexistent", "LC_ALL": "C"}
        return subprocess.run(["bash", str(SEC / "provision-security-stack.sh"), "--only", value], capture_output=True, text=True,
                              env=env, timeout=30, cwd=tempfile.gettempdir())

    def test_only_rejects_every_one_character_edit_of_a_guest_name(self):
        rows, _ = guests()
        edits = set()
        for name in (r[0] for r in rows):
            for i in range(len(name)):
                edits.add(name[:i] + name[i + 1:])
                edits.add(name[:i] + "x" + name[i + 1:])
            for i in range(len(name) + 1):
                edits.add(name[:i] + "x" + name[i:])
            for i in range(len(name)):
                edits.add(name[:i] + "." + name[i + 1:])  # a regex dot matches the real character
                edits.add(name[:i] + "[a-z]" + name[i + 1:])
            edits.add(name[:-1] + ".*")
            edits.add("^" + name)
            edits.add(name + "$")
            edits.add(name.upper())
            edits.add(name + ",")
        real = {r[0] for r in rows}
        edits = {e for e in edits if e.strip(",") not in real and e}
        edits |= {"nosuch", "sec-dns,nosuch", "nosuch,sec-dns", "*", "sec-*"}
        for e in sorted(edits):
            p = self.run_only(e)
            self.assertEqual(p.returncode, 2, f"--only {e!r}: exit {p.returncode}\n{p.stdout}{p.stderr}")
            self.assertIn("no such guest", p.stderr)

    def test_only_accepts_every_real_name_and_every_pair(self):
        rows, _ = guests()
        names = [r[0] for r in rows]
        for combo in [*[(n,) for n in names], *itertools.combinations(names, 2)]:
            p = self.run_only(",".join(combo))
            self.assertNotEqual(p.returncode, 2, p.stderr)
            self.assertNotIn("no such guest", p.stderr)


# ------------------------------------------------------------- new properties

HELD_WAZUH = ["filebeat", "wazuh-dashboard", "wazuh-indexer", "wazuh-manager"]


class Holds(unittest.TestCase):
    """The apt holds that keep Wazuh from upgrading by accident (008beed, 307148d)."""

    def held(self, sb):
        return sorted(x for x in (sb.state / "held").read_text().split() if x)

    def test_the_installer_holds_exactly_the_packages_the_upgrade_script_releases(self):
        """One list in two scripts: a package held by only one of them is either upgraded by accident or never put back."""
        inst = (INSTALL / "install-sec-wazuh.sh").read_text()
        held = re.search(r"^run apt-mark hold (.+)$", inst, re.M)
        self.assertTrue(held, "install-sec-wazuh.sh no longer holds the Wazuh packages")
        upg = (INSTALL / "upgrade-sec-wazuh.sh").read_text()
        pat = re.search(r"showhold \| grep -xE '([^']+)'", upg).group(1)
        for pkg in held.group(1).split():
            self.assertTrue(re.fullmatch(pat, pkg), f"the installer holds {pkg}, the upgrade script does not manage it")
        for pkg in HELD_WAZUH:
            self.assertIn(pkg, held.group(1).split(), f"the upgrade script manages {pkg}, the installer does not hold it")

    def test_every_subset_of_held_packages_is_held_again_after_a_successful_upgrade(self):
        for n in range(len(HELD_WAZUH) + 1):
            for subset in itertools.combinations(HELD_WAZUH, n):
                with self.subTest(held=subset):
                    sb = Sandbox()
                    try:
                        before = sorted([*subset, "vim"])  # a hold of another package is never touched
                        sb.set(held="\n".join(before) + "\n")
                        p, calls = sb.run("upgrade-sec-wazuh.sh", "--apply")
                        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                        self.assertEqual(self.held(sb), before)
                        released = [c for c in calls if c.startswith("apt-mark unhold")]
                        self.assertEqual(len(released), 1 if subset else 0)
                    finally:
                        sb.close()

    def test_the_holds_come_back_however_the_upgrade_ends(self):
        before = sorted([*HELD_WAZUH, "vim"])
        for fail in ("health", "put", "flush", "install"):
            with self.subTest(failing=fail):
                sb = Sandbox()
                try:
                    sb.set(held="\n".join(before) + "\n", fail=fail)
                    p, calls = sb.run("upgrade-sec-wazuh.sh", "--apply")
                    self.assertNotEqual(p.returncode, 0)
                    self.assertEqual(self.held(sb), before, "a failed upgrade left Wazuh packages unheld")
                finally:
                    sb.close()

    def test_a_dry_run_does_not_release_any_hold(self):
        sb = Sandbox()
        try:
            sb.set(held="\n".join(HELD_WAZUH) + "\n")
            p, calls = sb.run("upgrade-sec-wazuh.sh")
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertEqual(self.held(sb), HELD_WAZUH)
            self.addCleanup(sb.close)
        except Exception:
            sb.close()
            raise


class AgentGroup(unittest.TestCase):
    """configure-sec-wazuh.sh must not report success without the agent group (008beed)."""

    def configure(self, sb, group_after, **kw):
        inputs = {}
        for k, v in (("pw", "p" * 24), ("crt", "c"), ("key", "k")):
            f = sb.tmp / f"in.{k}"
            f.write_text(v)
            inputs[k] = str(f)
        sb.set(group_after=str(group_after), attempts=None, **kw)
        shutil.rmtree(sb.ossec / "etc" / "shared", ignore_errors=True)
        (sb.ossec / "etc" / "shared").mkdir()
        return sb.run("configure-sec-wazuh.sh", "--apply", env={
            "WAZUH_ENROLLMENT_PASSWORD_FILE": inputs["pw"], "WAZUH_TLS_CERT_FILE": inputs["crt"], "WAZUH_TLS_KEY_FILE": inputs["key"],
            "WAZUH_AGENT_GROUP": "homelab"})

    def test_success_means_the_group_exists_and_it_is_only_created_while_the_manager_runs(self):
        # the group appears on the Nth call made while the manager runs: 1 and 2 at once, 29 and 30 at the edge of the
        # retry loop, 31 and "never" after it
        for n in (1, 2, 29, 30, 31, 10 ** 6):
            with self.subTest(group_after=n):
                sb = Sandbox()
                try:
                    p, calls = self.configure(sb, n)
                    exists = (sb.ossec / "etc" / "shared" / "homelab").is_dir()
                    self.assertEqual(p.returncode == 0, exists, f"exit {p.returncode} but group exists={exists}\n{p.stdout}{p.stderr}")
                    self.assertEqual(exists, n <= 30)
                    self.assertEqual([c for c in calls if c.startswith("agent_groups[down]")], [],
                                     "agent_groups ran while the manager was stopped; it prints a warning and exits 0")
                finally:
                    sb.close()

    def test_an_existing_group_is_left_alone(self):
        sb = Sandbox()
        try:
            (sb.ossec / "etc" / "shared" / "homelab").mkdir(parents=True)
            inputs = {}
            for k in ("pw", "crt", "key"):
                f = sb.tmp / f"in.{k}"
                f.write_text("x" * 24)
                inputs[k] = str(f)
            p, calls = sb.run("configure-sec-wazuh.sh", "--apply", env={
                "WAZUH_ENROLLMENT_PASSWORD_FILE": inputs["pw"], "WAZUH_TLS_CERT_FILE": inputs["crt"], "WAZUH_TLS_KEY_FILE": inputs["key"]})
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertEqual([c for c in calls if c.startswith("agent_groups")], [])
        finally:
            sb.close()

    def test_a_missing_or_empty_input_file_stops_an_apply_before_anything_changes(self):
        """Exhaustive: each of the three inputs, missing and empty."""
        names = ["WAZUH_ENROLLMENT_PASSWORD_FILE", "WAZUH_TLS_CERT_FILE", "WAZUH_TLS_KEY_FILE"]
        for bad in names:
            for how in ("missing", "empty"):
                with self.subTest(file=bad, how=how):
                    sb = Sandbox()
                    try:
                        env = {}
                        for n in names:
                            f = sb.tmp / f"in.{n}"
                            f.write_text("x" * 24)
                            env[n] = str(f)
                        if how == "missing":
                            pathlib.Path(env[bad]).unlink()
                        else:
                            pathlib.Path(env[bad]).write_text("")
                        p, calls = sb.run("configure-sec-wazuh.sh", "--apply", env=env)
                        self.assertNotEqual(p.returncode, 0)
                        self.assertEqual([c for c in calls if is_mutating(c)], [])
                    finally:
                        sb.close()


class Downloads(unittest.TestCase):
    """download_file runs as root on a URL from the internet (45188d3, 9b34adf)."""

    HARNESS = 'set -- --apply\nsource "$INST/_common.sh"\ndownload_file "$URL" "$DEST"\n'

    def harness(self, tmp, extra_path=None, env=None):
        script = tmp / "harness.sh"
        script.write_text(self.HARNESS)
        e = {"PATH": f"{extra_path}:{BASE_PATH}" if extra_path else BASE_PATH, "INST": str(INSTALL), "HOME": str(tmp), "LC_ALL": "C"}
        e.update(env or {})
        return subprocess.run(["bash", str(script)], capture_output=True, text=True, env=e, timeout=60, cwd=tmp)

    def test_a_plain_http_url_is_refused_and_nothing_is_written(self):
        import functools
        import http.server
        import threading
        if not shutil.which("curl", path=BASE_PATH):
            self.skipTest("curl is not installed")
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="sec-dl-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        web = tmp / "web"
        web.mkdir()
        (web / "install.sh").write_text("echo pwned\n")

        class Quiet(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *a):
                pass
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(web)))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        dest = tmp / "got.sh"
        p = self.harness(tmp, env={"URL": f"http://127.0.0.1:{srv.server_address[1]}/install.sh", "DEST": str(dest)})
        self.assertNotEqual(p.returncode, 0, "an http:// download was accepted: " + p.stdout + p.stderr)
        self.assertFalse(dest.exists())
        self.assertFalse((tmp / "got.sh.part").exists())

    def curl_shim(self, tmp):
        shims = tmp / "shims"
        shims.mkdir()
        c = shims / "curl"
        c.write_text('#!/bin/bash\nwhile [[ $# -gt 0 ]]; do [[ "$1" == --output ]] && out="$2"; shift; done\n'
                     '[[ -n "$CURL_BODY" ]] && printf %s "$CURL_BODY" >"$out"; [[ -z "$CURL_BODY" ]] && : >"$out"\nexit "${CURL_RC:-0}"\n')
        c.chmod(0o755)
        return shims

    def test_only_a_complete_non_empty_download_replaces_the_destination(self):
        cases = [("a body", "0", True), ("", "0", False), ("half a bo", "22", False), ("", "22", False)]
        for body, rc, installed in cases:
            with self.subTest(body=body, curl_exit=rc):
                tmp = pathlib.Path(tempfile.mkdtemp(prefix="sec-dl-"))
                try:
                    dest = tmp / "dest.sh"
                    dest.write_text("previous good copy")
                    p = self.harness(tmp, self.curl_shim(tmp), {"URL": "https://example.invalid/x", "DEST": str(dest), "CURL_BODY": body, "CURL_RC": rc})
                    self.assertEqual(p.returncode == 0, installed, p.stdout + p.stderr)
                    self.assertEqual(dest.read_text(), body if installed else "previous good copy")
                    if installed:
                        self.assertFalse((tmp / "dest.sh.part").exists())
                finally:
                    shutil.rmtree(tmp, ignore_errors=True)

    def test_every_download_in_the_module_is_https_only_including_redirects(self):
        """Static, over every shell script: no http:// fetch, and no redirect-following fetch without --proto-redir."""
        seen = 0
        for f in sorted(SEC.rglob("*.sh")):
            text = f.read_text().replace("\\\n", " ")
            for n, line in enumerate(text.splitlines(), 1):
                m = re.search(r"(?:^|[\s;|&(])(curl|wget)\s(.*)", line)
                if line.lstrip().startswith("#") or not m:
                    continue
                rest = m.group(2)
                url = re.search(r"(https?)://([^/\s'\"]+)", rest)
                if url and url.group(2).startswith(("127.0.0.1", "localhost")):
                    continue  # the local Wazuh API and dashboard
                seen += 1
                where = f"{f.relative_to(SEC)}:{n}"
                if url:
                    self.assertEqual(url.group(1), "https", f"{where}: plain http download: {line.strip()}")
                # the URL may be a variable (download_file): redirects are what matters then
                if re.search(r"(?:^|\s)(-[A-Za-z]*L[A-Za-z]*|--location)\b", rest):
                    self.assertRegex(rest, r"--proto-redir\s+'?=https'?", f"{where}: follows redirects to any protocol")
                    self.assertRegex(rest, r"--proto\s+'?=https'?", f"{where}: does not pin the protocol")
        # the download_file callers pass the URL as an argument; every literal one must be https
        for f in sorted(INSTALL.glob("*.sh")):
            for n, line in enumerate(f.read_text().splitlines(), 1):
                m = re.match(r"\s*download_file\s+(\S+)", line)
                if m:
                    seen += 1
                    self.assertFalse(m.group(1).strip("'\"").startswith("http://"), f"{f.name}:{n}: {line.strip()}")
        self.assertGreaterEqual(seen, 3, "the scan found no downloads; the pattern is stale")


class TestSuite(unittest.TestCase):
    def test_every_test_file_is_run_by_run_sh_and_named_in_the_readme(self):
        run = (HERE / "run.sh").read_text()
        readme = (SEC / "README.md").read_text()
        # a .py with a .sh next to it is run through that wrapper
        files = sorted(f.name for f in HERE.glob("*-test.*") if not (f.suffix == ".py" and f.with_suffix(".sh").exists()))
        self.assertGreaterEqual(len(files), 2)
        # Run, not merely named: a command line (not a comment or printf) that invokes the
        # file and turns its failure into the script's exit status.
        code = [l for l in run.splitlines() if l.strip() and not l.lstrip().startswith(("#", "printf", "echo"))]
        for name in files:
            calls = [l for l in code if re.search(r"(^|[\s/])" + re.escape(name) + r"(\s|$)", l)]
            self.assertTrue(calls, f"tests/run.sh does not run {name}")
            self.assertTrue(all(re.search(r"\|\|\s*rc=1\s*$", l) for l in calls),
                            f"tests/run.sh runs {name} without recording its failure (|| rc=1)")
            self.assertIn(name, readme, f"README.md does not mention {name}")
        self.assertRegex(run, r"(?m)^exit \"?\$rc\"?\s*$", "tests/run.sh does not exit with the recorded status")
        for cmd in re.findall(r"\./tests/([\w.-]+)", readme):
            self.assertTrue((HERE / cmd).is_file(), f"README names ./tests/{cmd}, which does not exist")


if __name__ == "__main__":
    unittest.main(verbosity=2)
