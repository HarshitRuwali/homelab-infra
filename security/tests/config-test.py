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
    Each call is also refused on its own (the 2nd settings change, the final
    health query), because a script that ignored only the later ones passes
    when every call of a kind is refused.
  * every curl call in the module's scripts turns an HTTP error into a failure,
    unless it only reads a status code.
  * without --apply no installer script exits non-zero, stops before its last line,
    runs a mutating tool or changes a file (dry run is the default, and the
    default must be safe: the system paths the scripts write to are moved into the
    sandbox, so a write is seen whatever tool made it, and never reaches the host),
    and every script parses with the shell its shebang names.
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
    pins --proto and --proto-redir (every wget follows them: it must pass
    --max-redirect=0). (45188d3, 9b34adf)
  * KNOWN_VIOLATIONS lists the defects of the shipped code these checks found and
    that are not fixed here; each is reported on every run and its entry must go
    when the code is fixed.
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
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
SEC = pathlib.Path(os.environ.get("SECURITY_DIR_UNDER_TEST", HERE.parent)).resolve()
INSTALL = SEC / "install"
BASE_PATH = "/usr/bin:/bin"

PACKAGES = ["wazuh-indexer", "wazuh-manager", "wazuh-dashboard"]

# Real defects in the shipped code that these checks expose and that are not fixed in the change that adds
# the checks. Each one is reported on every run. A check fails on any violation that is not listed here, and
# fails with "no longer a violation: remove it" once the code is fixed, so a fix is never silent.
KNOWN_VIOLATIONS = {
    "only/empty-element": (
        "provision-security-stack.sh:84",
        "`--only ,` passes the name validation",
        "`for _n in ${ONLY//,/ }` drops empty elements, so a list with no guest in it selects nothing and exits 0"),
    "only/blank-element": (
        "provision-security-stack.sh:84,107",
        "`--only ' sec-dns'` passes the name validation and selects no guest",
        "word splitting trims the blank, but selected() compares the untrimmed string, so nothing matches and exit is 0"),
    "only/glob": (
        "provision-security-stack.sh:84",
        "`--only 'sec-d*'` passes the name validation in a directory that holds a file named sec-dns",
        "the unquoted `${ONLY//,/ }` is globbed against the current directory (fix: IFS=, read -ra)"),
    "docs/readme-totals": (
        "README.md:15",
        "the README totals do not equal the sums of the GUESTS rows",
        "the README still gives the old disk total; docs/reference/index.md gives the right one"),
}


def logical_lines(text):
    """(first line number, text) with backslash continuations joined, so a finding cites the line the command starts on."""
    out, buf, start = [], [], None
    for n, line in enumerate(text.splitlines(), 1):
        if start is None:
            start = n
        if line.endswith("\\"):
            buf.append(line[:-1])
            continue
        buf.append(line)
        out.append((start, " ".join(buf)))
        buf, start = [], None
    if buf:
        out.append((start, " ".join(buf)))
    return out


def check_known(test, scope, found):
    """Fail on a violation that is not in KNOWN_VIOLATIONS and on a known one that is gone; print the known ones.

    scope is the prefix of the keys this check owns; found maps a key to a detail string."""
    owned = {k for k in KNOWN_VIOLATIONS if k.startswith(scope)}
    for key in sorted(found):
        if key in owned:
            where, what, why = KNOWN_VIOLATIONS[key]
            print(f"\nKNOWN VIOLATION {key} ({where}): {what}. {why}. Found: {found[key]}", file=sys.stderr)
    new = {k: v for k, v in found.items() if k not in owned}
    test.assertEqual(new, {}, "violations that are not in KNOWN_VIOLATIONS: " + "; ".join(f"{k}: {v}" for k, v in new.items()))
    gone = sorted(owned - set(found))
    test.assertEqual(gone, [], "".join(f"{k} is no longer a violation: remove it from KNOWN_VIOLATIONS. " for k in gone))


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
    # fail is "kind" (every call of that kind) or "kind:N" (only the Nth call of that kind). Kinds: health (the
    # status queries), verify (the final health query with ?pretty), put (cluster settings), flush.
    spec="$(cat "$STATE/fail")"; fkind="${spec%%:*}"; fnth=""; [[ "$spec" == *:* ]] && fnth="${spec#*:}"
    kind=""
    [[ "$args" == *"_cluster/health"* ]] && kind=health
    [[ "$args" == *"_cluster/health?pretty"* ]] && kind=verify
    [[ "$args" == *"-X PUT"* ]] && kind=put
    [[ "$args" == *"_flush"* ]] && kind=flush
    fail=""
    if [[ -n "$kind" ]]; then
      n=$(( $(cat "$STATE/n.$kind" 2>/dev/null || echo 0) + 1 )); echo "$n" >"$STATE/n.$kind"
      [[ "$fkind" == "$kind" && ( -z "$fnth" || "$fnth" == "$n" ) ]] && fail=1
    fi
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
         "python3", "openssl", "tee", "ln", "touch", "sh"]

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
                "pveam", "qm", "pct", "rm", "tee", "ln", "touch", "sh"):
        return True
    if name.startswith("agent_groups"):
        return True
    if name == "python3":
        return "_configure.py" in rest
    if name == "curl":
        return "-X PUT" in rest or "-X POST" in rest
    return False


# Directories the installer scripts write under, and the paths that name them.
SYSTEM_DIRS = ["usr/local/sbin", "etc/systemd/system", "etc/crowdsec/tls", "etc/filebeat", "var/cache/homelab-security", "root", "opt"]
SYSTEM_PATH = re.compile(r"(?<![\w./$-])/(?:usr/local|etc|var|root|opt)(?![\w-])")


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
        # Every other absolute path the scripts write to is moved under a directory of the sandbox, so that a write the
        # shims cannot see (a redirect, `cat >`, `sed -i`, a bare `rm`) lands there, cannot reach the machine running the
        # test even as root, and shows up in snapshot().
        self.root = self.tmp / "root"
        for d in SYSTEM_DIRS:
            (self.root / d).mkdir(parents=True)
            (self.root / d / "present-before").write_text("untouched")
        for f in self.inst.glob("*.sh"):
            text = f.read_text().replace("/etc/wazuh-indexer/certs", str(certs)).replace("/var/ossec", str(self.ossec))
            f.write_text(SYSTEM_PATH.sub(lambda m: f"{self.root}{m.group(0)}", text))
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

    def removes_only_scratch(self, call):
        """`rm -f <file from mktemp>`: a script cleaning up its own scratch file under TMPDIR is not a change."""
        name, *args = call.split()
        paths = [a for a in args if not a.startswith("-")]
        return name == "rm" and bool(paths) and all(a.startswith(str(self.tmp / "tmpdir") + "/") for a in paths)

    def snapshot(self):
        """Every file under the sandboxed system directories, the Wazuh tree and the certificates, with its content."""
        out = {}
        for base in (self.root, self.ossec, self.tmp / "certs"):
            for q in sorted(base.rglob("*")):
                out[str(q.relative_to(self.tmp))] = q.read_bytes() if q.is_file() else "dir"
        return out

    def run(self, script, *args, env=None):
        self.calls.write_text("")
        (self.tmp / "tmpdir").mkdir(exist_ok=True)
        e = {"PATH": f"{self.shims}:{BASE_PATH}", "CALLS": str(self.calls), "STATE": str(self.state), "HOME": str(self.tmp),
             "LC_ALL": "C", "OSSEC": str(self.ossec), "TMPDIR": str(self.tmp / "tmpdir")}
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

    def test_every_api_call_of_the_upgrade_is_checked_one_call_at_a_time(self):
        """Refuse exactly one call (HTTP 503) and nothing else: the re-enable of allocation and the final health query
        come after the indexer was upgraded, so a script that ignored them would still look fine when every call of a
        kind is refused. Each refusal must end the run non-zero and stop everything that follows it."""
        # failing call -> what must not have happened by the time the run ends
        cases = {
            "health:1": [r"^systemctl stop wazuh-indexer", r"^apt-get install"],
            "put:1": [r"^systemctl stop wazuh-indexer", r"^apt-get install"],
            "flush:1": [r"^systemctl stop wazuh-indexer", r"^apt-get install"],
            "put:2": [r"^apt-get install .*wazuh-manager", r"^systemctl restart wazuh-manager", r"^apt-get install .*wazuh-dashboard"],
            "verify:1": [],
        }
        for fail, forbidden in cases.items():
            with self.subTest(failing=fail):
                self.sb.set(fail=fail)
                for f in self.sb.state.glob("n.*"):
                    f.unlink()
                p, calls = self.sb.run("upgrade-sec-wazuh.sh", "--apply")
                self.assertNotEqual(p.returncode, 0, f"a refused {fail} was treated as success:\n{p.stdout}{p.stderr}")
                self.assertIsNone(re.search(r"ok\S*\s+Wazuh \S+", p.stdout), "the run reported success after a refused call")
                for f in forbidden:
                    self.assertFalse([c for c in calls if re.search(f, c)], f"{f!r} ran after the refused {fail}")
        # the sandbox really issues the later calls: without a refusal all of them happen, so the cases above are not vacuous
        self.sb.set(fail="none")
        for f in self.sb.state.glob("n.*"):
            f.unlink()
        p, calls = self.sb.run("upgrade-sec-wazuh.sh", "--apply")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        counts = {f.name: int(f.read_text()) for f in self.sb.state.glob("n.*")}
        self.assertEqual((counts["n.put"], counts["n.flush"], counts["n.verify"]), (2, 1, 1), counts)
        self.assertGreaterEqual(counts["n.health"], 2)


class Scripts(unittest.TestCase):
    SCRIPTS = sorted(p.name for p in INSTALL.glob("*.sh") if not p.name.startswith("_"))

    def test_there_are_scripts_to_check(self):
        self.assertGreaterEqual(len(self.SCRIPTS), 6)

    def test_every_script_parses(self):
        # the parser is the one the shebang names: the OPNsense scripts are #!/bin/sh for FreeBSD sh, and bash -n accepts
        # bash-only syntax in them (an array, [[ ]]) that sh rejects
        probe = subprocess.run(["sh", "-n", "-c", "a=(1 2)"], capture_output=True, text=True)
        self.assertNotEqual(probe.returncode, 0, "sh accepts bash arrays, so sh -n cannot tell a POSIX script from a bash one here")
        used = set()
        for f in [*INSTALL.glob("*.sh"), SEC / "provision-security-stack.sh", *(SEC / "opnsense").rglob("*.sh")]:
            with self.subTest(f.name):
                shell = "sh" if f.read_text().startswith("#!/bin/sh") else "bash"
                used.add(shell)
                p = subprocess.run([shell, "-n", str(f)], capture_output=True, text=True)
                self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(used, {"sh", "bash"})

    # What the last line of a complete dry run says. A dry run that dies after the banner prints something else.
    DRY_RUN_ENDS = {
        "configure-sec-crowdsec.sh": "clients must trust the CA",
        "configure-sec-wazuh-cleanup.sh": "systemctl enable --now wazuh-vd-tmp-cleanup.timer",
        "configure-sec-wazuh.sh": "before enrolling agents",
        "install-sec-crowdsec.sh": "cscli metrics",
        "install-sec-dns.sh": "dig +short example.com @<this-guest>",
        "install-sec-scan.sh": "scanner.",
        "install-sec-wazuh.sh": "then stop one agent, confirm it goes Disconnected, start it again",
        "upgrade-sec-wazuh.sh": "This was a dry run. Re-run with --apply.",
    }

    def test_every_script_has_a_dry_run_end_marker(self):
        self.assertEqual(sorted(self.DRY_RUN_ENDS), self.SCRIPTS, "add the new script to DRY_RUN_ENDS")

    def test_a_dry_run_changes_nothing_and_reaches_its_end(self):
        """The default (no --apply) must change nothing, for every installer script: it exits 0, prints its last line,
        runs no mutating tool, and leaves every file of the sandboxed system directories as it was (a write the
        shims cannot see, such as a redirect or a bare rm, is caught by the snapshot)."""
        for script in self.SCRIPTS:
            with self.subTest(script):
                sb = Sandbox()
                try:
                    before = sb.snapshot()
                    self.assertTrue(before, "the snapshot sees no files, so it could not see a write")
                    p, calls = sb.run(script)
                    out = p.stdout + p.stderr
                    self.assertEqual(p.returncode, 0, f"{script} dry run failed:\n{out}")
                    self.assertIn("DRY RUN", p.stdout, out)
                    last = [l for l in p.stdout.splitlines() if l.strip()][-1]
                    self.assertIn(self.DRY_RUN_ENDS[script], last, f"{script} dry run did not reach its end:\n{out}")
                    self.assertEqual([c for c in calls if is_mutating(c) and not sb.removes_only_scratch(c)], [],
                                     f"{script} ran a mutating tool in a dry run")
                    after = sb.snapshot()
                    changed = sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))
                    self.assertEqual(changed, [], f"{script} wrote files in a dry run")
                finally:
                    sb.close()

    def test_every_curl_call_fails_on_an_http_error(self):
        """A 4xx or 5xx body must never pass for success: every curl needs -f/--fail, or only reads the status code."""
        pat = re.compile(r"(?:^|\$\(|\brun\s|\bif\s|[;|&]\s*|\{\s)curl\s(?P<rest>.*)")
        seen = 0
        for f in sorted([*SEC.rglob("*.sh")]):
            for n, line in logical_lines(f.read_text()):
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

    def test_the_readme_totals_are_the_sums_of_the_rows(self):
        rows, _ = guests()
        want = (sum(int(r[3]) for r in rows), sum(int(r[4]) for r in rows) / 1024, sum(int(r[5]) for r in rows))
        m = re.search(r"\*\*(\d+) vCPU, ([\d.]+) GB RAM, (\d+) GB disk\*\*", (SEC / "README.md").read_text())
        self.assertTrue(m, "the totals sentence is gone from README.md")
        got = (int(m.group(1)), float(m.group(2)), int(m.group(3)))
        check_known(self, "docs/", {} if got == want else {"docs/readme-totals": f"README says {got}, the guests sum to {want}"})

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

    def run_only(self, value, files=()):
        """The script with --only VALUE, run from a fresh directory that holds the given empty files (a glob in VALUE
        expands against it) and nothing else, so the outcome does not depend on what /tmp holds."""
        cwd = pathlib.Path(tempfile.mkdtemp(prefix="sec-only-"))
        self.addCleanup(shutil.rmtree, cwd, True)
        for f in files:
            (cwd / f).write_text("")
        env = {"PATH": BASE_PATH, "HOME": "/nonexistent", "LC_ALL": "C"}
        return subprocess.run(["bash", str(SEC / "provision-security-stack.sh"), "--only", value], capture_output=True, text=True,
                              env=env, timeout=30, cwd=cwd)

    def test_only_known_violations(self):
        """Values that name no guest but pass the validation, and exit 0 as root. Recorded, not fixed here."""
        rows, _ = guests()
        names = [r[0] for r in rows]
        found = {}
        for key, value, files in (("only/empty-element", ",", ()), ("only/blank-element", " sec-dns", ()),
                                  ("only/glob", "sec-d*", names), ("only/glob", "sec-dn?", names)):
            p = self.run_only(value, files)
            if p.returncode != 2:
                found.setdefault(key, f"--only {value!r}: exit {p.returncode}")
        # the same values are all rejected when nothing in the directory can be matched, except the first two
        self.assertEqual(self.run_only("sec-d*").returncode, 2, "a glob with no matching file stays literal and is rejected")
        check_known(self, "only/", found)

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


def scan_downloads(sources):
    """(violations, fetches) for {path: shell text}. A fetch is a curl or wget in command position, not a package name on
    an apt line. Line numbers are those of the line the command starts on."""
    violations, fetches = {}, {}
    start = r"(?:^|[;&|(]|\$\(|\b(?:run|then|do|if|else|exec|sudo|time)\s|\{\s)\s*(curl|wget)\s(.*)"
    pin = lambda opt, rest: re.search(rf"(?:^|\s){opt}\s+(['\"]?)=https\1(?=\s|$)", rest)  # noqa: E731
    for name, text in sources.items():
        for n, line in logical_lines(text):
            if line.lstrip().startswith("#") or re.search(r"\bapt(?:-get)?\b.*\binstall\b", line):
                continue
            m = re.search(start, line)
            if not m:
                continue
            tool, rest = m.group(1), m.group(2)
            url = re.search(r"(https?)://([^/\s'\"]+)", rest)
            local = url and url.group(2).split(":")[0] in ("127.0.0.1", "localhost")
            where = f"{name}:{n}"
            fetches[where] = line.strip()
            if local:
                continue  # the local Wazuh API and dashboard
            if url and url.group(1) != "https":
                violations[f"download/plain-http:{where}"] = line.strip()
            if tool == "wget":
                # wget follows redirects by default, to any protocol
                if not re.search(r"--max-redirect(?:=|\s+)0(?=\s|$)", rest):
                    key = "download/wget-follows-redirects" if name == "provision-security-stack.sh" else f"download/wget-redirect:{where}"
                    violations[key] = line.strip()
            elif re.search(r"(?:^|\s)(?:-[A-Za-z]*L[A-Za-z]*|--location)(?=\s|$)", rest):
                # the URL may be a variable (download_file): redirects are what matters then
                if not (pin("--proto-redir", rest) and pin("--proto", rest)):
                    violations[f"download/curl-redirect-unpinned:{where}"] = line.strip()
    return violations, fetches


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
        # a check that is skipped for want of curl protects nothing: fail, and say what to install
        self.assertTrue(shutil.which("curl", path=BASE_PATH), "curl is required for this check (README: Tests)")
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
        """Over every shell script: no plain http fetch, and no redirect-following fetch (curl -L, and every wget, which
        follows redirects by default) that does not pin the protocol."""
        sources = {str(f.relative_to(SEC)): f.read_text() for f in sorted(SEC.rglob("*.sh"))}
        violations, fetches = scan_downloads(sources)
        # not vacuous: the scan sees the fetches that exist, not only package names on an apt line
        self.assertGreaterEqual(len(fetches), 5, fetches)
        for needed in ("install/_common.sh", "install/upgrade-sec-wazuh.sh", "provision-security-stack.sh"):
            self.assertIn(needed, {w.rpartition(":")[0] for w in fetches}, f"the scan found no download in {needed}")
        # every literal download_file argument must be https
        for name, text in sources.items():
            for n, line in logical_lines(text):
                m = re.match(r"\s*download_file\s+(\S+)", line)
                if m and not m.group(1).strip("'\"").startswith("https://"):
                    if not m.group(1).strip("'\"").startswith("$"):
                        violations[f"download/plain-http:{name}:{n}"] = line.strip()
        check_known(self, "download/", violations)

    def test_the_download_scan_sees_each_way_a_fetch_can_go_wrong(self):
        """The scan run on small scripts: it must flag every bad one and accept every good one, so a pattern that goes
        stale fails here rather than passing on the real tree."""
        good = {
            "a.sh": "run curl --fail --location --proto '=https' --proto-redir '=https' --output x https://e.example/x\n",
            "b.sh": 'run wget -q --max-redirect=0 -O x "$URL"\n',
            "c.sh": 'run wget -q --max-redirect 0 -O x "$URL"\n',
            "d.sh": 'curl -sk -m10 -o /dev/null -w "%{http_code}" https://127.0.0.1/\n',
            "e.sh": 'run apt-get install -y curl wget ca-certificates\napt install curl\n',
            "f.sh": "curl -sS https://localhost:9200/ \\\n  --cacert x\n",
            "g.sh": "# curl http://example.com/x\ncommand -v wget >/dev/null\n",
        }
        bad = {
            "plain.sh": ("curl -fsS http://example.com/x -o x\n", "plain-http:plain.sh:1"),
            "evil.sh": ("curl -fsS http://localhost.evil.example/x -o x\n", "plain-http:evil.sh:1"),
            "wget.sh": ('run wget -q -O x "$URL"\n', "wget-redirect:wget.sh:1"),
            "wget2.sh": ('x=1\nif wget -q -O x "$URL"; then :; fi\n', "wget-redirect:wget2.sh:2"),
            "noredir.sh": ("curl -fsSL --proto '=https' -o x \"$URL\"\n", "curl-redirect-unpinned:noredir.sh:1"),
            "noproto.sh": ("curl -fsSL --proto-redir '=https' -o x \"$URL\"\n", "curl-redirect-unpinned:noproto.sh:1"),
            "wide.sh": ("curl -fsSL --proto '=https,http' --proto-redir '=https,http' -o x \"$URL\"\n", "curl-redirect-unpinned:wide.sh:1"),
            "wide2.sh": ("curl -fsSL --proto '=https' --proto-redir '=https,http' -o x \"$URL\"\n", "curl-redirect-unpinned:wide2.sh:1"),
            "short.sh": ("curl -fsSL -o x \"$URL\"\n", "curl-redirect-unpinned:short.sh:1"),
            "cont.sh": ("echo a\ncurl -fsS \\\n  -L \\\n  -o x \"$URL\"\n", "curl-redirect-unpinned:cont.sh:2"),
        }
        violations, fetches = scan_downloads(good)
        self.assertEqual(violations, {}, "a good script was flagged")
        for name, (text, key) in bad.items():
            with self.subTest(name):
                violations, fetches = scan_downloads({name: text})
                self.assertEqual([k.replace("download/", "") for k in violations], [key])
                self.assertEqual(len(fetches), 1)


class CloudImage(unittest.TestCase):
    """ensure_cloud_image: https-only fetch, checked against the published SHA512SUMS (no network, curl stubbed)."""

    NAME = "debian-13-genericcloud-amd64.qcow2"
    GOOD = b"good qcow2 bytes"
    BASE = "https://cloud.example.invalid/images/trixie/latest"
    # a stand-in for curl: copies the fixture named like the URL's last path component, and logs every call
    CURL = ('#!/bin/bash\nprintf "%s\\n" "$*" >>"$STUB_LOG"\nfor a in "$@"; do url="$a"; done\n'
            'while [[ $# -gt 0 ]]; do [[ "$1" == --output ]] && out="$2"; shift; done\n'
            'src="$FIXTURES/${url##*/}"; [[ -f "$src" ]] || exit 22\ncp "$src" "$out"\n')

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="sec-img-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.fix = self.tmp / "fixtures"
        self.cache = self.tmp / "cache"
        shims = self.tmp / "shims"
        for d in (self.fix, shims):
            d.mkdir()
        (shims / "curl").write_text(self.CURL)
        (shims / "curl").chmod(0o755)
        self.shims, self.log = shims, self.tmp / "curl.log"
        self.log.write_text("")

    def sums(self, lines):
        (self.fix / "SHA512SUMS").write_text("".join(f"{h}  {n}\n" for h, n in lines))

    def sha(self, data):
        import hashlib
        return hashlib.sha512(data).hexdigest()

    def ensure(self, apply=True):
        (self.fix / self.NAME).write_bytes(self.served)
        script = self.tmp / "harness.sh"
        script.write_text('source "$SEC/provision-security-stack.sh" ' + ("--apply" if apply else "") +
                          '\nensure_cloud_image\nprintf "PATH=%s\\n" "$CLOUD_IMAGE_PATH"\n')
        env = {"PATH": f"{self.shims}:{BASE_PATH}", "SEC": str(SEC), "HOME": str(self.tmp), "LC_ALL": "C", "TMPDIR": str(self.tmp),
               "FIXTURES": str(self.fix), "STUB_LOG": str(self.log), "CLOUD_IMAGE_CACHE": str(self.cache),
               "CLOUD_IMAGE_URL": f"{self.BASE}/{self.NAME}"}
        return subprocess.run(["bash", str(script)], capture_output=True, text=True, env=env, timeout=60, cwd=self.tmp)

    served = GOOD

    def test_a_matching_checksum_is_accepted(self):
        self.cache.mkdir()
        self.sums([("0" * 128, "other.qcow2"), (self.sha(self.GOOD), self.NAME)])
        p = self.ensure()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual((self.cache / self.NAME).read_bytes(), self.GOOD)
        self.assertFalse((self.cache / f"{self.NAME}.part").exists())
        calls = self.log.read_text().splitlines()
        self.assertEqual(len(calls), 2, calls)
        for c in calls:
            self.assertIn("--proto =https", c)
            self.assertIn("--proto-redir =https", c)
            self.assertTrue(c.rstrip().rsplit(" ", 1)[1].startswith("https://"), c)

    def test_a_checksum_mismatch_is_refused_and_leaves_no_file(self):
        self.cache.mkdir()
        self.sums([(self.sha(b"something else"), self.NAME)])
        p = self.ensure()
        self.assertNotEqual(p.returncode, 0, p.stdout)
        self.assertIn("checksum mismatch", p.stderr)
        self.assertEqual(sorted(x.name for x in self.cache.iterdir()), [])

    def test_an_image_missing_from_the_list_is_refused_before_it_is_fetched(self):
        self.cache.mkdir()
        # one lookalike at a time: a suffix match, a prefix match, a malformed hash and a duplicate must not count
        good = self.sha(self.GOOD)
        for label, rows in [("suffix", [(good, "x-" + self.NAME)]), ("prefix", [(good, self.NAME + ".sha")]),
                            ("bad hash", [("abc", self.NAME)]), ("unrelated only", [(good, "other.qcow2")]),
                            ("duplicate", [(good, self.NAME), (self.sha(b"other"), self.NAME)])]:
            with self.subTest(label):
                self.log.write_text("")
                self.sums(rows)
                p = self.ensure()
                self.assertNotEqual(p.returncode, 0, p.stdout)
                self.assertIn("not listed", p.stderr)
                self.assertEqual(sorted(x.name for x in self.cache.iterdir()), [])
                self.assertEqual(len(self.log.read_text().splitlines()), 1, "the image was fetched although it is not in the list")

    def test_a_cached_image_is_verified_and_a_bad_one_is_replaced(self):
        self.cache.mkdir()
        self.sums([(self.sha(self.GOOD), self.NAME)])
        (self.cache / self.NAME).write_bytes(self.GOOD)
        p = self.ensure()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(len(self.log.read_text().splitlines()), 1, "a verified cached image was downloaded again")
        (self.cache / self.NAME).write_bytes(b"truncated or tampered")
        self.log.write_text("")
        p = self.ensure()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual((self.cache / self.NAME).read_bytes(), self.GOOD)
        # and when the replacement is bad as well, nothing is left behind to be reused
        self.served = b"bad again"
        (self.cache / self.NAME).write_bytes(b"truncated or tampered")
        p = self.ensure()
        self.assertNotEqual(p.returncode, 0, p.stdout)
        self.assertFalse((self.cache / self.NAME).exists())

    def test_a_dry_run_downloads_and_writes_nothing(self):
        self.sums([(self.sha(self.GOOD), self.NAME)])
        p = self.ensure(apply=False)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.log.read_text(), "", "a dry run called curl")
        self.assertFalse(self.cache.exists(), "a dry run created the cache directory")
        self.assertEqual(sorted(x.name for x in self.tmp.iterdir()), ["curl.log", "fixtures", "harness.sh", "shims"])
        self.assertIn("--proto-redir =https", p.stdout)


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
