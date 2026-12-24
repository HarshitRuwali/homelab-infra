#!/usr/bin/env python3
"""Test the sshd_hardening, bastion and admin_keys roles by rendering them.

Needs ansible-core's Python (it uses Ansible's own templating, inventory and
variable manager, so the filters and tests the roles use are the real ones). Run
from anywhere:

    python3 -I ansible/tests/bastion-test.py

If the interpreter has no ansible, the test re-runs itself with the one behind
the `ansible` command on PATH. Nothing here touches a host: no SSH, no
playbook run (only `ansible-playbook --syntax-check`), no package installed.

Checks:
  * sshd_hardening: the drop-in renders byte-identical to the file live on the
    hypervisor for a host Ansible reaches as root, and with PermitRootLogin no
    for any other host; the preflight finds a late Include, a keyword set
    before it, a missing Include and an earlier conflicting drop-in, and
    accepts Debian's stock sshd_config
  * bastion firewall: the nftables ruleset renders from the example inventory,
    passes `nft -c` (in an alpine container, when docker is available), has
    policy drop on input and output, builds its tcp/22 allowlist from the
    inventory groups, has no input tcp/22 rule open to every address, and the
    role refuses a /0 source
  * bastion netplan drop-in and ssh config: routes per inside subnet, one Host
    block per fleet host with the key of its group and its user
  * admin_keys: the from= option names the bastion's LAN address for the
    home_lan and inside groups and its tailnet address for hypervisor and
    personal, every key carries restrict,pty, a host override wins, an empty
    tailnet address is refused, and a host in two groups is refused
  * the three playbooks pass `ansible-playbook --syntax-check`
"""
import base64
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

try:
    import ansible  # noqa: F401
except ImportError:
    exe = shutil.which("ansible")
    if exe:
        shebang = pathlib.Path(exe).read_text().splitlines()[0]
        interpreter = shebang[2:].strip() if shebang.startswith("#!") else ""
        if interpreter and os.path.exists(interpreter) and os.environ.get("BASTION_TEST_REEXEC") != "1":
            os.environ["BASTION_TEST_REEXEC"] = "1"
            os.execv(interpreter, [interpreter, "-I", __file__] + sys.argv[1:])
    if os.environ.get("CI"):
        print("FAILED: this test needs ansible-core's Python (no ansible module, no ansible on PATH) and CI is set")
        sys.exit(1)
    print("SKIPPED: this test needs ansible-core's Python (no ansible module, no ansible on PATH)")
    sys.exit(0)

import yaml  # noqa: E402
from ansible.inventory.manager import InventoryManager  # noqa: E402
from ansible.parsing.dataloader import DataLoader  # noqa: E402
from ansible.template import Templar, trust_as_template  # noqa: E402
from ansible.vars.manager import VariableManager  # noqa: E402

ANSIBLE = pathlib.Path(__file__).resolve().parent.parent
ROLES = ANSIBLE / "roles"
INVENTORY = ANSIBLE / "inventory"
errors = []
checks = 0


def check(cond, msg):
    global checks
    checks += 1
    if not cond:
        errors.append(msg)


# The file as it is live on the hypervisor (2026-12-07).
LIVE_DROPIN = (
    "# Phase 0 of the admin-access plan (2026-12-07): keys only, no password logins.\n"
    "# Console and the Proxmox web UI keep the root password. Remove this file to undo.\n"
    "PermitRootLogin prohibit-password\n"
    "PasswordAuthentication no\n"
    "KbdInteractiveAuthentication no\n"
    "AllowAgentForwarding no\n"
    "LogLevel VERBOSE\n"
)

# Debian 13's sshd_config, directive lines only matter here.
DEBIAN_SSHD_CONFIG = """\
# This is the sshd server system-wide configuration file.  See
# sshd_config(5) for more information.

Include /etc/ssh/sshd_config.d/*.conf

#PermitRootLogin prohibit-password
KbdInteractiveAuthentication no
UsePAM yes
X11Forwarding yes
PrintMotd no
AcceptEnv LANG LC_*
Subsystem	sftp	/usr/lib/openssh/sftp-server
"""


# --- A real Ansible, over the example inventory --------------------------------------
def build_inventory(tmp):
    """Copy the example inventory and the group_vars it needs (never the
    encrypted vault.yml) into tmp, so nothing needs the vault password."""
    inv = pathlib.Path(tmp) / "inventory"
    (inv / "group_vars").mkdir(parents=True)
    shutil.copy(INVENTORY / "hosts.example.yml", inv / "hosts.yml")
    for group_dir in (INVENTORY / "group_vars").iterdir():
        if not group_dir.is_dir():
            continue
        target = inv / "group_vars" / group_dir.name
        target.mkdir()
        for f in group_dir.glob("*.yml"):
            if f.name != "vault.yml":
                shutil.copy(f, target / f.name)
    return inv


def trust_all(obj):
    """Ansible templates only strings marked trusted; vars read from a file by
    hand are not, so mark them the way a playbook's own vars are."""
    if isinstance(obj, str):
        return trust_as_template(obj)
    if isinstance(obj, list):
        return [trust_all(o) for o in obj]
    if isinstance(obj, dict):
        return {k: trust_all(v) for k, v in obj.items()}
    return obj


def load_role(role):
    """A role's defaults and vars, as Ansible loads them."""
    loader = DataLoader()
    out = {"defaults": {}, "vars": {}}
    for key in out:
        path = ROLES / role / key / "main.yml"
        if path.exists():
            out[key] = loader.load_from_file(str(path)) or {}
    return out


class World:
    """The example inventory with the roles' variables laid over it, in
    Ansible's precedence order: role defaults, then inventory, then role vars,
    then extra vars."""

    def __init__(self, tmp, roles, extra=None, inventory_edit=None):
        inv = build_inventory(tmp)
        if inventory_edit:
            hosts_file = inv / "hosts.yml"
            data = yaml.safe_load(hosts_file.read_text())
            inventory_edit(data)
            hosts_file.write_text(yaml.safe_dump(data))
        self.loader = DataLoader()
        self.inventory = InventoryManager(loader=self.loader, sources=[str(inv / "hosts.yml")])
        self.vm = VariableManager(loader=self.loader, inventory=self.inventory)
        self.roles = [load_role(r) for r in roles]
        self.extra = extra or {}
        self.hostvars = {}
        for name in self.inventory.hosts:
            self.hostvars[name] = self.vm.get_vars(host=self.inventory.hosts[name])
        self.hostvars_all = self.hostvars

    def variables(self, host):
        merged = {}
        for r in self.roles:
            merged.update(r["defaults"])
        merged.update(self.hostvars[host])
        for r in self.roles:
            merged.update(r["vars"])
        merged.update(self.extra)
        merged["hostvars"] = self.hostvars
        merged["inventory_hostname"] = host
        return merged

    def templar(self, host, _drop=(), **overrides):
        v = self.variables(host)
        for name in _drop:
            v.pop(name, None)
        v.update(overrides)
        return Templar(loader=self.loader, variables=trust_all(v))

    def render(self, host, text, **overrides):
        return self.templar(host, **overrides).template(trust_as_template(text))

    def value_with(self, host, expr, **overrides):
        return self.render(host, "{{ " + expr + " }}", **overrides)

    def render_file(self, role, name, host, **overrides):
        return self.render(host, (ROLES / role / "templates" / name).read_text(), **overrides)

    def value(self, host, expr, **overrides):
        return self.render(host, "{{ " + expr + " }}", **overrides)


def task_by_name(role, filename, name):
    tasks = yaml.safe_load((ROLES / role / "tasks" / filename).read_text())

    def walk(items):
        for t in items:
            if t.get("name") == name:
                return t
            for key in ("block", "rescue", "always"):
                if key in t:
                    found = walk(t[key])
                    if found:
                        return found
        return None

    found = walk(tasks)
    if not found:
        errors.append("no task named %r in roles/%s/tasks/%s" % (name, role, filename))
    return found


def flat_tasks(role, filename):
    """Every task of a file in execution order (blocks, then rescue, then always)."""
    out = []

    def walk(items):
        for t in items:
            if any(k in t for k in ("block", "rescue", "always")):
                walk(t.get("block", []))
                out.append(t)
                walk(t.get("rescue", []))
                walk(t.get("always", []))
            else:
                out.append(t)

    walk(yaml.safe_load((ROLES / role / "tasks" / filename).read_text()))
    return out


def names_in_order(role, filename, names):
    flat = [t.get("name") for t in flat_tasks(role, filename)]
    idx = []
    for n in names:
        if n not in flat:
            errors.append("roles/%s/tasks/%s has no task %r" % (role, filename, n))
            return
        idx.append(flat.index(n))
    check(idx == sorted(idx) and len(set(idx)) == len(idx), "roles/%s/tasks/%s: steps out of order: %r at %r" % (role, filename, names, idx))


def assert_holds(world, host, task, _drop=(), **overrides):
    """Evaluate every condition of an assert task; True only if all hold."""
    t = world.templar(host, _drop=_drop, **overrides)
    return all(bool(t.template(trust_as_template("{{ " + str(cond) + " }}"))) for cond in task["ansible.builtin.assert"]["that"])


with tempfile.TemporaryDirectory() as tmp:
    # ===================================================================================
    # sshd_hardening
    # ===================================================================================
    w = World(tmp + "/ssh", ["sshd_hardening"])
    root_host, other_host = "hypervisor-01", "bastion"
    check(w.value(root_host, "ansible_user") == "root", "example inventory: hypervisor-01 must log in as root")
    check(w.value(other_host, "ansible_user") != "root", "example inventory: bastion must not log in as root")

    got = w.render_file("sshd_hardening", "10-homelab-hardening.conf.j2", root_host)
    check(got == LIVE_DROPIN, "root host: the drop-in is not byte-identical to the live hypervisor file:\n" + repr(got))
    got_other = w.render_file("sshd_hardening", "10-homelab-hardening.conf.j2", other_host)
    # admin_keys writes to authorized_keys2 on Proxmox, so the drop-in must leave
    # OpenSSH's default AuthorizedKeysFile (authorized_keys and authorized_keys2) alone.
    check("authorizedkeysfile" not in (got + got_other).lower(), "the hardening drop-in must not set AuthorizedKeysFile")
    check(got_other == LIVE_DROPIN.replace("PermitRootLogin prohibit-password", "PermitRootLogin no"),
          "non-root host: expected the live file with PermitRootLogin no:\n" + repr(got_other))
    check("PermitRootLogin no\n" in got_other and "prohibit-password" not in got_other,
          "non-root host must not allow root login")

    check(w.value(root_host, "sshd_hardening_permit_root_login", sshd_hardening_permit_root_login="no") == "no",
          "sshd_hardening_permit_root_login must be overridable")

    # No ansible_user, no guess: the role refuses, because under become the connecting user is not in the facts.
    need_user = task_by_name("sshd_hardening", "preflight.yml", "Check ansible_user is set")
    check(assert_holds(w, other_host, need_user), "preflight must accept a host with ansible_user")
    check(not assert_holds(w, other_host, need_user, _drop=("ansible_user",)), "preflight must refuse a host with no ansible_user")
    check("user_id" not in (ROLES / "sshd_hardening" / "defaults" / "main.yml").read_text(), "no fallback to the user_id fact")

    # What sshd -T must print.
    rest = ["passwordauthentication no", "kbdinteractiveauthentication no", "allowagentforwarding no", "loglevel VERBOSE"]
    check(w.value(root_host, "sshd_hardening_wanted_effective") == ["permitrootlogin without-password"] + rest, "root host: wanted sshd -T lines")
    check(w.value(other_host, "sshd_hardening_wanted_effective") == ["permitrootlogin no"] + rest, "non-root host: wanted sshd -T lines")
    eff_task = task_by_name("sshd_hardening", "main.yml", "Check the candidate's effective settings are the ones asked for")
    good = [l for l in w.value(other_host, "sshd_hardening_wanted_effective")] + ["port 22"]
    check(assert_holds(w, other_host, eff_task, sshd_hardening_candidate_effective={"stdout_lines": good}), "effective check must accept the wanted lines")
    for i in range(5):
        broken = good[:i] + good[i + 1:]
        check(not assert_holds(w, other_host, eff_task, sshd_hardening_candidate_effective={"stdout_lines": broken}),
              "effective check must refuse a configuration missing %r" % good[i])

    # Step order: validate the candidate before installing; arm, reload, fresh login, cancel, record.
    names_in_order("sshd_hardening", "main.yml", [
        "Render the candidate", "Check the candidate configuration", "Check the candidate's effective settings are the ones asked for",
        "Install the candidate", "Check the whole sshd configuration", "Decide whether sshd must be reloaded",
        "Write the revert script", "Arm the revert timer", "Reload sshd", "Confirm a new login works",
        "Cancel the revert timer", "Record the drop-in sshd has loaded"])
    names_in_order("sshd_hardening", "confirm.yml", ["Drop the old connection so the next one is a new login", "Wait for a new connection"])
    names_in_order("sshd_hardening", "main.yml", ["Refuse to run inside a revert window", "Keep a copy of the current drop-in for the revert", "Arm the revert timer"])
    # A reload an interrupted run skipped happens next time: the decision reads the marker, not only the template result.
    # Idempotency: the test configuration is a scratch file written and removed in the same
    # run, so neither task may report a change (a second run would otherwise always show two).
    for scratch in ("Write a test configuration that includes the candidate", "Remove the test configuration"):
        st = task_by_name("sshd_hardening", "main.yml", scratch) or {}
        check(st.get("changed_when") is False, "sshd_hardening %r must not report a change (scratch file)" % scratch)
    decide = task_by_name("sshd_hardening", "main.yml", "Decide whether sshd must be reloaded")
    expr = decide["ansible.builtin.set_fact"]["sshd_hardening_needs_reload"]
    for installed, marker, want in ((False, "abc", False), (True, "abc", True), (False, "old", True), (False, "", True)):
        got = w.render(other_host, expr, sshd_hardening_installed={"changed": installed},
                       sshd_hardening_loaded={"content": base64.b64encode(marker.encode()).decode()} if marker else {},
                       sshd_hardening_cand={"checksum": "abc"})
        check(bool(got) is want, "needs_reload with installed=%s marker=%r should be %s, got %r" % (installed, marker, want, got))

    def preflight(config, others=None):
        main = {"content": base64.b64encode(config.encode()).decode()}
        setting = {"files": [{"path": p} for p in (others or [])]}
        t = w.templar(other_host, sshd_hardening_main=main, sshd_hardening_setting=setting)
        include = int(t.template(trust_as_template("{{ sshd_hardening_include_line }}")))
        conflicts = t.template(trust_as_template("{{ sshd_hardening_conflict_lines }}"))
        earlier = t.template(trust_as_template("{{ sshd_hardening_earlier_conflicts }}"))
        ok = assert_holds(w, other_host, task_by_name("sshd_hardening", "preflight.yml", "Check the Include comes first and nothing earlier conflicts"),
                          sshd_hardening_main=main, sshd_hardening_setting=setting)
        return include, conflicts, earlier, ok

    include, conflicts, earlier, ok = preflight(DEBIAN_SSHD_CONFIG)
    check(ok and include == 0 and conflicts == [] and earlier == [],
          "preflight must accept Debian's stock sshd_config (got %r)" % ((include, conflicts, earlier, ok),))

    late = "PasswordAuthentication yes\nLogLevel INFO\n" + DEBIAN_SSHD_CONFIG
    include, conflicts, earlier, ok = preflight(late)
    check(not ok and include == 2 and conflicts == ["PasswordAuthentication yes", "LogLevel INFO"],
          "preflight must refuse keywords set before the Include (got %r)" % ((include, conflicts, ok),))

    no_include = DEBIAN_SSHD_CONFIG.replace("Include /etc/ssh/sshd_config.d/*.conf", "")
    include, conflicts, earlier, ok = preflight(no_include)
    check(not ok and include == -1, "preflight must refuse a missing Include (got %r)" % ((include, ok),))

    include, conflicts, earlier, ok = preflight(
        DEBIAN_SSHD_CONFIG, others=["/etc/ssh/sshd_config.d/00-legacy.conf", "/etc/ssh/sshd_config.d/50-cloud-init.conf"])
    check(not ok and earlier == ["/etc/ssh/sshd_config.d/00-legacy.conf"],
          "preflight must refuse an earlier conflicting drop-in and ignore a later one (got %r)" % ((earlier, ok),))

    # ===================================================================================
    # bastion
    # ===================================================================================
    BASTION = "bastion"
    wb = World(tmp + "/bastion", ["bastion"])
    fleet = wb.value(BASTION, "fleet_access_targets")
    groups = wb.value(BASTION, "fleet_access_groups")
    check(groups == ["home_lan", "hypervisor", "inside", "personal"], "fleet_access_groups from the example inventory: %r" % (groups,))
    check(len(fleet) >= 8, "the example inventory must put at least eight hosts in admin_keys_targets (got %r)" % (fleet,))

    ruleset = wb.render_file("bastion", "bastion.nft.j2", BASTION)
    check("{{" not in ruleset and "{%" not in ruleset, "nftables ruleset still contains Jinja")

    def chain(text, name):
        m = re.search(r"chain %s \{\n(.*?)\n    \}" % name, text, re.S)
        return m.group(1) if m else ""

    inp, out = chain(ruleset, "input"), chain(ruleset, "output")
    check(re.search(r"type filter hook input priority 0; policy drop;", inp) is not None, "input chain must have policy drop")
    # SSH replies must leave whether or not conntrack saw the session start: the
    # first apply runs over a session opened before the table existed.
    est = out.find("ct state established,related accept")
    ts_if = wb.value(BASTION, "bastion_tailscale_interface")
    for rule in ('oifname "%s" tcp sport 22 accept' % ts_if,
                 "ip daddr { %s } tcp sport 22 accept" % ", ".join(wb.value(BASTION, "bastion_ssh_sources"))):
        pos = out.find(rule)
        check(pos != -1, "output must let SSH replies out: %s" % rule)
    check("tcp sport 22 accept" not in out.replace('oifname "%s" tcp sport 22 accept' % ts_if, "").replace(
        "ip daddr { %s } tcp sport 22 accept" % ", ".join(wb.value(BASTION, "bastion_ssh_sources")), ""),
        "no other output rule may accept tcp sport 22")
    check(re.search(r"type filter hook output priority 0; policy drop;", out) is not None, "output chain must have policy drop")
    check("ct state established,related accept" in inp and "ct state established,related accept" in out,
          "both chains must accept established,related")
    check('iifname "lo" accept' in inp and 'oifname "lo" accept' in out, "both chains must accept loopback")
    check('log prefix "bastion-nft-in-drop: "' in inp and "limit rate" in inp, "input must log and rate-limit before dropping")
    check('log prefix "bastion-nft-out-drop: "' in out and "limit rate" in out, "output must log and rate-limit before dropping")
    code = "\n".join(l for l in ruleset.splitlines() if not l.lstrip().startswith("#"))
    check("flush ruleset" not in code, "the ruleset must not flush Tailscale's tables")
    check(re.search(r"^add table inet bastion\ndelete table inet bastion\n", ruleset, re.M) is not None,
          "the table must be added then deleted so the load is an atomic replace")

    # Input tcp/22: tailnet interface and named sources only.
    ssh_in = [l.strip() for l in inp.splitlines() if re.search(r"tcp dport (22|\{[^}]*\b22\b[^}]*\})( |$)", l)]
    check(len(ssh_in) == 2, "expected exactly two input tcp/22 rules (tailscale0 and the named sources): %r" % (ssh_in,))
    for line in ssh_in:
        qualified = 'iifname "tailscale0"' in line or re.search(r"ip saddr \{ [^}]+ \}", line) is not None
        check(qualified, "an input tcp/22 rule has no interface or source: " + line)
        check("0.0.0.0/0" not in line and "/0 " not in line and "::/0" not in line, "an input tcp/22 rule is open to everyone: " + line)
    sources = wb.value(BASTION, "bastion_ssh_sources")
    saddr = next((l for l in ssh_in if "saddr" in l), "")
    for s in sources:
        check(s in saddr, "bootstrap source %s missing from the input tcp/22 rule" % s)
    unqualified = [l for l in inp.splitlines() if re.search(r"tcp dport (22|\{[^}]*\b22\b[^}]*\})\b", l)
                   and "iifname" not in l and "saddr" not in l]
    check(not unqualified, "an input rule accepts tcp/22 from anywhere: %r" % (unqualified,))

    # Output allowlist is built from the inventory groups.
    ssh_out = next((l for l in out.splitlines() if "tcp dport 22" in l), "")
    check(ssh_out != "", "output must have a tcp/22 rule")
    for name in fleet:
        hv = wb.hostvars[name]
        addr = hv.get("bastion_ssh_address") or hv.get("ansible_host")
        check(re.match(r"^\d+\.\d+\.\d+\.\d+$", addr or "") is not None, "fleet host %s has no IPv4 address in the example inventory" % name)
        check(re.search(r"(?<![\d.])" + re.escape(addr) + r"(?![\d.])", ssh_out) is not None,
              "fleet host %s (%s) missing from the output tcp/22 allowlist" % (name, addr))
    # A dual-homed host: the allowlist has the address the bastion uses, not the controller's.
    check(wb.hostvars["monitor-lxc"]["bastion_ssh_address"] != wb.hostvars["monitor-lxc"]["ansible_host"], "example: monitor-lxc must carry a bastion_ssh_address")
    check(re.search(r"(?<![\d.])" + re.escape(wb.hostvars["monitor-lxc"]["ansible_host"]) + r"(?![\d.])", ssh_out) is None,
          "the controller-side address of a dual-homed host must not be in the allowlist")
    for subnet in wb.value(BASTION, "bastion_inside_subnets"):
        check(subnet in ssh_out, "inside subnet %s missing from the output tcp/22 allowlist" % subnet)
    not_a_target = [h for h in wb.hostvars if h not in fleet and wb.hostvars[h].get("ansible_host")
                    and re.match(r"^\d+\.", str(wb.hostvars[h].get("ansible_host")))
                    and str(wb.hostvars[h]["ansible_host"]) not in wb.value(BASTION, "bastion_inside_subnets")]
    for name in not_a_target:
        addr = wb.hostvars[name]["ansible_host"]
        check(re.search(r"(?<![\d.])" + re.escape(addr) + r"(?![\d.])", ssh_out) is None,
              "%s (%s) is not in admin_keys_targets but is in the tcp/22 allowlist" % (name, addr))
    dns_list = wb.value(BASTION, "bastion_dns_servers")
    check(len(dns_list) >= 2, "the example inventory must set two resolvers")
    dns_rules = [l for l in out.splitlines() if "dport 53" in l]
    check(len(dns_rules) == 2, "expected one udp and one tcp DNS rule: %r" % (dns_rules,))
    for dns in dns_list:
        check(all(dns in l for l in dns_rules), "DNS server %s missing from a DNS rule" % dns)
    for l in dns_rules:
        named = set(re.findall(r"\d+\.\d+\.\d+\.\d+", l))
        check(named == set(dns_list), "a DNS rule names addresses outside bastion_dns_servers: %r" % (named,))
    check(re.search(r"udp dport 53 accept", out) and re.search(r"tcp dport 53 accept", out), "DNS must be udp and tcp 53")
    check("udp dport 123 accept" in out, "NTP udp/123 missing")
    check("tcp dport { 80, 443 } accept" in out, "tcp 80 and 443 missing")
    check("udp dport 3478 accept" in out and "udp sport 41641 accept" in out, "Tailscale udp ports missing")
    out_code = "\n".join(l for l in out.splitlines() if not l.lstrip().startswith("#"))
    check("41641" not in re.sub(r"udp sport 41641 accept", "", out_code), "udp 41641 must be matched only on the source port")
    check("icmp type echo-request accept" in out, "ping out missing from output")
    check("icmp type echo-request accept" in inp, "ICMP echo missing from input")
    check(not re.search(r"dhcpv6|mld", code, re.I), "no DHCPv6 or MLD rule: the host has link-local IPv6 only")

    r_none = wb.render_file("bastion", "bastion.nft.j2", BASTION, bastion_ssh_sources=[])
    ssh_none = [l for l in chain(r_none, "input").splitlines() if re.search(r"tcp dport (22|\{[^}]*\b22\b[^}]*\})( |$)", l)]
    check(len(ssh_none) == 1 and "tailscale0" in ssh_none[0], "with no bootstrap sources only the tailnet interface may ssh in: %r" % (ssh_none,))

    # Extra tailnet ports (443 for `tailscale serve`): on the tailnet interface only,
    # never for the bootstrap sources, and the role refuses a list without 22.
    r_443 = wb.render_file("bastion", "bastion.nft.j2", BASTION, bastion_tailnet_tcp_ports=[22, 443])
    in_443 = chain(r_443, "input")
    tail_rule = [l.strip() for l in in_443.splitlines() if 'iifname "tailscale0"' in l and "tcp dport" in l]
    check(tail_rule == ['iifname "tailscale0" tcp dport { 22, 443 } accept'], "tailnet ports 22 and 443 on tailscale0: %r" % (tail_rule,))
    code_443 = [l for l in in_443.splitlines() if not l.lstrip().startswith("#")]
    check(not [l for l in code_443 if "443" in l and "tailscale0" not in l], "443 must be accepted on the tailnet interface only")
    default_in = [l for l in chain(wb.render_file("bastion", "bastion.nft.j2", BASTION), "input").splitlines() if not l.lstrip().startswith("#")]
    check(not [l for l in default_in if "443" in l], "the default accepts no 443 in")
    guard = task_by_name("bastion", "firewall.yml", "Refuse a tailnet port list that would drop SSH")
    check(assert_holds(wb, BASTION, guard, bastion_tailnet_tcp_ports=[22, 443]), "22 and 443: the run proceeds")
    check(not assert_holds(wb, BASTION, guard, bastion_tailnet_tcp_ports=[443]), "a tailnet port list without 22 must stop the run")
    check(not assert_holds(wb, BASTION, guard, bastion_tailnet_tcp_ports=[22, 70000]), "a port above 65535 must stop the run")

    # bastion_extra_egress: one host and one port each, with its reason; nothing by default.
    r_ex = wb.render_file("bastion", "bastion.nft.j2", BASTION,
                          bastion_extra_egress=[{"address": "10.0.50.190", "port": 8080, "why": "memory API (alert triage); drop"}])
    ex_rules = [l.strip() for l in chain(r_ex, "output").splitlines() if "8080" in l and not l.lstrip().startswith("#")]
    check(ex_rules == ['ip daddr 10.0.50.190 tcp dport 8080 accept comment "memory API (alert triage) drop"'],
          "extra egress renders one rule with its sanitised reason: %r" % (ex_rules,))
    check(not [l for l in chain(r_ex, "input").splitlines() if "8080" in l], "extra egress must not open anything inbound")
    check("8080" not in "\n".join(l for l in chain(ruleset, "output").splitlines() if not l.lstrip().startswith("#")),
          "no extra egress by default")
    eg = task_by_name("bastion", "firewall.yml", "Refuse an extra egress entry that is not one host and one port")
    ok_item = {"address": "10.0.50.190", "port": 8080, "why": "memory"}
    check(assert_holds(wb, BASTION, eg, item=ok_item), "a single host and port passes")
    for bad, label in ((dict(ok_item, address="10.0.50.0/24"), "a network"), (dict(ok_item, address="0.0.0.0"), "0.0.0.0"),
                       (dict(ok_item, port=0), "port 0"), (dict(ok_item, port=70000), "port 70000"),
                       ({"address": "10.0.50.190", "port": 8080}, "no reason")):
        check(not assert_holds(wb, BASTION, eg, item=bad), "extra egress with %s must stop the run" % label)

    # The Loki push endpoint: an IPv4 host gets its own rule, a name does not.
    check("tcp dport 3100" not in out, "example inventory ingests through a name: no explicit endpoint rule expected")
    wi = World(tmp + "/bastion-ip", ["bastion"], extra={"monitoring_ingest_base_url": "https://10.0.50.185:3100"})
    r_ip = wi.render_file("bastion", "bastion.nft.j2", BASTION)
    check(r_ip.count("ip daddr 10.0.50.185 tcp dport 3100 accept") == 1,
          "an IPv4 ingest URL must get exactly one explicit rule (loki and prometheus share it)")

    # The role refuses a /0 source.
    guard = task_by_name("bastion", "firewall.yml", "Refuse a source range that would open ssh to everyone")
    check(assert_holds(wb, BASTION, guard), "the /0 guard must pass for the example sources")
    for bad in (["0.0.0.0/0"], ["10.0.0.114", "::/0"], ["0.0.0.0"]):
        check(not assert_holds(wb, BASTION, guard, bastion_ssh_sources=bad), "the /0 guard must refuse %r" % (bad,))

    # Routes.
    netplan = yaml.safe_load(wb.render_file("bastion", "60-bastion-routes.yaml.j2", BASTION))
    routes = netplan["network"]["ethernets"][wb.value(BASTION, "bastion_netplan_interface")]["routes"]
    check(sorted(r["to"] for r in routes) == sorted(wb.value(BASTION, "bastion_inside_subnets")), "one route per inside subnet: %r" % (routes,))
    check(all(r["via"] == wb.value(BASTION, "bastion_inside_gateway") for r in routes), "every route via the inside gateway")
    nic = netplan["network"]["ethernets"]["eth0"]
    check("match" not in nic, "the drop-in must not redefine the match (cloud-init owns it)")
    check(nic["dhcp4-overrides"] == {"use-dns": False}, "DHCP-provided DNS must be off")
    check(nic["nameservers"]["addresses"] == dns_list, "the resolver must be the firewall's list, in order: %r" % (nic["nameservers"],))
    no_routes = yaml.safe_load(wb.render_file("bastion", "60-bastion-routes.yaml.j2", BASTION, bastion_inside_subnets=[]))
    check("routes" not in no_routes["network"]["ethernets"]["eth0"], "no inside subnets means no routes key")

    # ssh config.
    cfg = wb.render_file("bastion", "ssh_config.j2", BASTION)
    blocks = {}
    for m in re.finditer(r"^Host (.+)\n((?:    .+\n)+)", cfg, re.M):
        blocks[m.group(1).split()[0]] = (m.group(1).split(), m.group(2))
    check(sorted(blocks) == sorted(fleet), "ssh config must have one Host block per fleet host: %r vs %r" % (sorted(blocks), sorted(fleet)))
    for g in groups:
        for name in wb.inventory.groups["admin_keys_" + g].get_hosts():
            names, body = blocks.get(name.name, ([], ""))
            hv = wb.hostvars[name.name]
            check("IdentityFile ~/.ssh/fleet-%s\n" % g in body, "%s must use the key of group %s" % (name.name, g))
            check("User %s\n" % hv["ansible_user"] in body, "%s must use its ansible_user" % name.name)
            check(hv["ansible_host"] in names and name.name in names, "%s must match by name and by address" % name.name)
            via = hv.get("bastion_ssh_address") or hv["ansible_host"]
            check("HostName %s\n" % via in body, "%s: HostName must be the address the bastion uses (%s)" % (name.name, via))
            check("IdentitiesOnly yes" in body, "%s must set IdentitiesOnly" % name.name)

    # Firewall step order: guard, save the restore point, arm, load, fresh connection, cancel, persist.
    names_in_order("bastion", "firewall.yml", [
        "Render the candidate ruleset and check it with nft -c", "Refuse to run inside a revert window", "Save what to restore",
        "Arm the revert timer", "Load the candidate ruleset", "Confirm a new connection works",
        "Check the revert timer has not fired yet", "Stop if the revert already ran", "Cancel the revert timer",
        "Persist the ruleset for the next boot"])
    names_in_order("bastion", "firewall_confirm.yml", ["Drop the old connection so the next one is a new session", "Wait for a new connection"])
    window = task_by_name("bastion", "firewall.yml", "Refuse to run inside a revert window")
    check(assert_holds(wb, BASTION, window, bastion_revert_active={"rc": 3}), "no active timer: the run proceeds")
    check(not assert_holds(wb, BASTION, window, bastion_revert_active={"rc": 0}), "an active revert timer must stop the run")

    # The login user: created before packages (which installs into its home), sudo
    # through a file visudo has checked, cloud-init switched off.
    main_steps = [t.get("ansible.builtin.import_tasks") or t.get("import_tasks")
                  for t in yaml.safe_load((ROLES / "bastion" / "tasks" / "main.yml").read_text())]
    check("user.yml" in main_steps and "packages.yml" in main_steps
          and main_steps.index("user.yml") < main_steps.index("packages.yml"),
          "roles/bastion/tasks/main.yml must import user.yml before packages.yml (collections go to that user's home)")
    sudo = task_by_name("bastion", "user.yml", "Let the login user use sudo") or {}
    sudo_copy = sudo.get("ansible.builtin.copy", {})
    check(sudo_copy.get("validate") == "visudo -cf %s", "the sudoers drop-in must be validated with visudo -cf before it is installed")
    check(sudo_copy.get("mode") == "0440", "the sudoers drop-in must be mode 0440")
    check(wb.render(BASTION, sudo_copy.get("content", ""), bastion_admin_user="owner") == "owner ALL=(ALL) NOPASSWD:ALL\n",
          "the sudoers line must name bastion_admin_user")
    ci = task_by_name("bastion", "user.yml", "Stop cloud-init from provisioning the VM again") or {}
    check(ci.get("ansible.builtin.copy", {}).get("dest") == "/etc/cloud/cloud-init.disabled", "cloud-init is switched off with /etc/cloud/cloud-init.disabled")
    check(ci.get("when") == "bastion_disable_cloud_init | bool", "switching cloud-init off follows bastion_disable_cloud_init")
    check(wb.value(BASTION, "bastion_disable_cloud_init") is True or wb.value(BASTION, "bastion_disable_cloud_init") in ("True", True),
          "bastion_disable_cloud_init defaults to true")

    # ansible-core: the pinned release from pipx, Debian's package removed, and the
    # collections installed with the pinned ansible-galaxy (sudo to the login user
    # does not load its PATH, so the full path is used).
    check("ansible-core" not in wb.value(BASTION, "bastion_packages"), "Debian's ansible-core must not be in bastion_packages")
    rm_deb = task_by_name("bastion", "packages.yml", "Remove Debian's ansible-core") or {}
    check(rm_deb.get("ansible.builtin.apt", {}).get("state") == "absent", "Debian's ansible-core must be removed")
    pin = task_by_name("bastion", "packages.yml", "Install the pinned ansible-core for every user") or {}
    pin_cond = pin.get("when", "")
    render_when = lambda rc, out: wb.render(BASTION, "{{ " + pin_cond.replace("\n", " ") + " }}", bastion_ansible_version={"rc": rc, "stdout": out}) in ("True", True)
    check(not render_when(0, "ansible [core 2.21.4]\n  config file = None"), "the pinned version already there: pipx must not run again")
    check(render_when(0, "ansible [core 2.19.11]"), "another version there: pipx must install the pinned one")
    check(render_when(2, ""), "no ansible there: pipx must install the pinned one")
    check("--global" in pin.get("ansible.builtin.command", {}).get("argv", []), "ansible-core must be installed with pipx --global (on every PATH, root-owned)")
    check("become_user" not in pin, "the global install runs as root, not as the login user")
    galaxy = task_by_name("bastion", "packages.yml", "Install the collections for the admin user") or {}
    check(wb.render(BASTION, galaxy.get("ansible.builtin.command", {}).get("argv", [""])[0]) == "/usr/local/bin/ansible-galaxy",
          "the collections must be installed with the pinned ansible-galaxy, by full path")
    # Connection reuse: in every fleet block by default, nowhere when switched off,
    # and never as a Host * block (that would change ssh to every other host too).
    reuse = "    ControlMaster auto\n    ControlPath ~/.ssh/cm-%C\n    ControlPersist 5m\n"
    check(all(body.endswith(reuse) for _, body in blocks.values()), "every fleet Host block must end with the connection reuse settings")
    check(not re.search(r"^Host .*[*?]", cfg, re.M), "connection reuse must not be a pattern Host block")
    cfg_off = wb.render_file("bastion", "ssh_config.j2", BASTION, bastion_ssh_control_persist="")
    check("Control" not in cfg_off, "an empty bastion_ssh_control_persist must leave out every Control* setting and its comment")
    check(re.sub(r"(?m)^    Control.*\n|^#.*\n", "", cfg) == re.sub(r"(?m)^#.*\n", "", cfg_off),
          "switching connection reuse off must change nothing but the Control* lines and the comments")
    names_in_order("bastion", "packages.yml", ["Install the packages", "Remove Debian's ansible-core",
                                               "Install the pinned ansible-core for every user", "Install the collections for the admin user"])

    # bastion_ssh_extra_hosts: one block each, nothing by default, guarded.
    extra = [{"name": "opnsense", "address": "10.0.0.114", "user": "root", "key": "opnsense"},
             {"name": "work-01", "address": "100.64.0.7", "user": "owner", "key": "work-vms", "aliases": ["work-01.ts"]}]
    egress = [{"address": "10.0.0.114", "port": 22, "why": "firewall ssh"}, {"address": "100.64.0.7", "port": 22, "why": "work VM ssh"}]
    cfg_extra = wb.render_file("bastion", "ssh_config.j2", BASTION, bastion_ssh_extra_hosts=extra, bastion_extra_egress=egress)
    check("Host opnsense 10.0.0.114\n    HostName 10.0.0.114\n    User root\n    IdentityFile ~/.ssh/opnsense\n    IdentitiesOnly yes" in cfg_extra,
          "an extra host gets its own block with its key and IdentitiesOnly")
    check("Host work-01 work-01.ts 100.64.0.7\n" in cfg_extra, "aliases and the address both match the extra host")
    check("    IdentityFile ~/.ssh/opnsense\n    IdentitiesOnly yes\n" + reuse in cfg_extra, "an extra host shares its connection too")
    check("bastion_ssh_extra_hosts" not in wb.render_file("bastion", "ssh_config.j2", BASTION) and "outside the admin_keys" not in wb.render_file("bastion", "ssh_config.j2", BASTION),
          "no extra-host section by default")
    xg = task_by_name("bastion", "ssh_config.yml", "Refuse an extra ssh host that is incomplete or not allowed out")
    check(assert_holds(wb, BASTION, xg, item=extra[0], bastion_extra_egress=egress), "a complete extra host with its egress passes")
    check(not assert_holds(wb, BASTION, xg, item=extra[0], bastion_extra_egress=[]), "an extra host without a port-22 egress entry must stop the run")
    check(not assert_holds(wb, BASTION, xg, item=dict(extra[0], key="../id_rsa"), bastion_extra_egress=egress), "a key with a path must stop the run")
    check(not assert_holds(wb, BASTION, xg, item={"name": "x", "address": "10.0.0.114"}, bastion_extra_egress=egress), "an incomplete extra host must stop the run")

    # Preflight: the inventory derivations fail loudly.
    def pf(task_name, edit=None, **kw):
        world = wb if edit is None else World(tmp + "/pf-" + str(abs(hash(task_name + str(kw)))), ["bastion"], inventory_edit=edit, extra=kw)
        return assert_holds(world, BASTION, task_by_name("bastion", "preflight.yml", task_name))

    def second_bastion(data):
        data["all"]["children"]["bastions"]["hosts"]["server-01"] = {}

    def name_address(data):
        data["all"]["children"]["monitored"]["children"]["vm"]["children"]["vm_debian"]["hosts"]["server-01"]["ansible_host"] = "server-01.example.com"

    def dup_group(data):
        data["all"]["children"]["admin_keys_targets"]["children"]["admin_keys_inside"]["hosts"]["sec-dns"] = {}

    def excluded_host(data):
        data["all"]["children"]["opnsense"]["hosts"]["sec-dns"] = {}

    check(pf("Check there is exactly one bastion"), "one bastion passes")
    check(not pf("Check there is exactly one bastion", second_bastion), "two bastions must be refused")
    check(pf("Check the resolvers and routes are set"), "the example resolvers and routes pass")
    check(not pf("Check the resolvers and routes are set", bastion_dns_servers=[], edit=lambda d: None), "an empty resolver list must be refused")
    check(not pf("Check the resolvers and routes are set", bastion_inside_gateway="", edit=lambda d: None), "subnets without a gateway must be refused")
    check(pf("Check every fleet host has an address the firewall can use"), "IPv4 addresses pass")
    check(not pf("Check every fleet host has an address the firewall can use", name_address), "a name instead of an IPv4 address must be refused, not dropped")
    check(pf("Check no host is in two key groups"), "one group per host passes")
    check(not pf("Check no host is in two key groups", dup_group), "a host in two key groups must be refused")
    check(pf("Check the excluded groups hold no key-group host"), "no excluded host passes")
    check(not pf("Check the excluded groups hold no key-group host", excluded_host), "an OPNsense or work VM host in a key group must be refused")
    check(set(wb.value(BASTION, "fleet_access_excluded_groups")) == {"opnsense", "work_vms"}, "the excluded groups are opnsense and work_vms")
    check({"opnsense", "work_vms"} <= set(wb.inventory.groups), "the example inventory must define the excluded groups")

    # ===================================================================================
    # admin_keys
    # ===================================================================================
    TAILNET, LAN = "100.64.0.5", wb.hostvars[BASTION]["ansible_host"]
    wk = World(tmp + "/keys", ["admin_keys"], extra={"ansible_facts": {"user_dir": "/home/admin"}})
    check(wk.value("hypervisor-01", "admin_keys_bastion_tailnet") == TAILNET, "a target must see the bastion's tailnet address from its inventory entry")
    check(wk.value("hypervisor-01", "admin_keys_bastion_lan_address") == LAN, "a target must see the bastion's ansible_host as the LAN address")
    opt_task = task_by_name("admin_keys", "authorize.yml", "Authorize the group's key")
    mod = opt_task["ansible.posix.authorized_key"]
    key_options_expr = mod["key_options"]
    check("exclusive" not in mod, "authorize must never use exclusive (it would remove other keys)")
    check(mod.get("follow") is True, "authorize must follow a symlinked authorized_keys rather than replace it")
    # Proxmox: authorized_keys is a link into /etc/pve (pmxcfs refuses chmod and
    # rename), so the key goes into authorized_keys2; anything else keeps the default.
    choose = (task_by_name("admin_keys", "authorize.yml", "Choose the file the key goes into") or {}).get("ansible.builtin.set_fact", {}).get("admin_keys_file", "")
    pick = lambda st, user="root": wk.render("hypervisor-01", choose, admin_keys_ak={"stat": st}, ansible_user=user).strip()
    check(pick({"exists": True, "islnk": True, "lnk_source": "/etc/pve/priv/authorized_keys"}) == "~root/.ssh/authorized_keys2",
          "a link into /etc/pve must send the key to authorized_keys2")
    check(pick({"exists": True, "islnk": False}) == "", "a regular authorized_keys keeps the module's default file")
    check(pick({"exists": True, "islnk": True, "lnk_source": "/srv/keys/root"}) == "", "a link elsewhere keeps the default file (followed)")
    check(pick({"exists": False}) == "", "no authorized_keys yet keeps the default file")
    try:
        chosen = wk.render("hypervisor-01", mod.get("path", ""), admin_keys_file="~root/.ssh/authorized_keys2")
    except Exception as exc:  # an omitted or broken path renders to an error, not a value
        chosen = "<%s>" % type(exc).__name__
    check(chosen == "~root/.ssh/authorized_keys2", "authorize must write to the chosen file, got %r" % chosen)

    # The pin follows the address the bastion uses for the TARGET, not its key group.
    def pin(name, **kw):
        return wk.render(name, key_options_expr, **kw)

    cases = {  # host: (address the bastion uses, who the target sees)
        "hypervisor-01": ("10.0.0.5", LAN),          # hypervisor group, reached on the LAN
        "pi-01": ("100.64.0.21", TAILNET),           # home_lan group, reached over the tailnet
        "sec-dns": ("10.0.0.211", LAN),
        "sec-wazuh": ("10.0.0.200", LAN),
        "app-01": ("10.0.1.11", LAN),                # inside, routed through OPNsense: the LAN address
        "monitor-lxc": ("10.0.0.129", LAN),          # inside group, dual-homed: its bastion_ssh_address
        "server-01": ("100.64.0.11", TAILNET),
        "workstation-01": ("100.64.0.12", TAILNET),
    }
    check(set(cases) == set(fleet), "every example fleet host has a pin case: %r" % (set(fleet) ^ set(cases),))
    for name, (addr, sees) in cases.items():
        hv = wb.hostvars[name]
        check((hv.get("bastion_ssh_address") or hv["ansible_host"]) == addr, "example inventory: %s should be reached at %s" % (name, addr))
        check(pin(name) == 'from="%s",restrict,pty' % sees, "%s: key_options %r, expected from=%s" % (name, pin(name), sees))
    check(wk.value("hypervisor-01", "admin_keys_group") == "hypervisor" and wk.value("pi-01", "admin_keys_group") == "home_lan",
          "example groups: hypervisor-01 and pi-01")
    # The same group, either answer: only the address decides.
    check(pin("hypervisor-01", ansible_host="100.81.1.1") == 'from="%s",restrict,pty' % TAILNET, "a hypervisor on a tailnet address sees the tailnet address")
    check(pin("pi-01", ansible_host="10.0.0.21") == 'from="%s",restrict,pty' % LAN, "a home_lan host on a LAN address sees the LAN address")
    # The edges of 100.64.0.0/10.
    for addr, sees in (("100.64.0.0", TAILNET), ("100.127.255.255", TAILNET), ("100.71.1.1", TAILNET), ("100.123.1.1", TAILNET),
                       ("100.63.255.255", LAN), ("100.128.0.0", LAN), ("100.0.0.1", LAN), ("10.100.64.1", LAN), ("101.64.0.1", LAN)):
        check(pin("sec-dns", ansible_host=addr) == 'from="%s",restrict,pty' % sees, "address %s should give from=%s" % (addr, sees))
    # bastion_ssh_address beats ansible_host.
    check(pin("sec-dns", ansible_host="100.64.0.9", bastion_ssh_address="10.0.0.9") == 'from="%s",restrict,pty' % LAN, "bastion_ssh_address decides the pin")
    # A per-host override wins; both addresses are allowed together.
    check(pin("sec-dns", admin_keys_from=[LAN, TAILNET]) == 'from="%s,%s",restrict,pty' % (LAN, TAILNET), "host override of from")
    # The address must be an IPv4 literal.
    ipv4 = task_by_name("admin_keys", "authorize.yml", "Check the address the bastion uses for this host is an IPv4 literal")
    check(assert_holds(wk, "sec-dns", ipv4), "an IPv4 address passes")
    for bad in ("sec-dns.example.com", "", "fd00::1", "10.0.0"):
        check(not assert_holds(wk, "sec-dns", ipv4, ansible_host=bad), "address %r must be refused" % bad)

    # An empty tailnet address is refused where it is needed (a tailnet-reached host), and not elsewhere.
    def no_tailnet(data):
        data["all"]["children"]["bastions"]["vars"]["admin_keys_bastion_tailnet_address"] = ""

    wn = World(tmp + "/keys-notailnet", ["admin_keys"], inventory_edit=no_tailnet)
    need = task_by_name("admin_keys", "authorize.yml", "Check the bastion address this key is pinned to is known")
    check(not assert_holds(wn, "pi-01", need), "an empty tailnet address must be refused for a host reached over the tailnet")
    check(assert_holds(wn, "hypervisor-01", need), "a LAN-reached host does not need the tailnet address")
    check(assert_holds(wk, "pi-01", need), "pi-01 is fine once the tailnet address is set")

    # A host in two key groups, or in an excluded group, is refused.
    one = task_by_name("admin_keys", "authorize.yml", "Check the host is in exactly one key group and is not excluded")
    check(assert_holds(wk, "sec-dns", one), "a host in one key group must pass")

    def second_group(data):
        data["all"]["children"]["admin_keys_targets"]["children"]["admin_keys_inside"]["hosts"]["sec-dns"] = {}

    def in_opnsense(data):
        data["all"]["children"]["opnsense"]["hosts"]["sec-dns"] = {}

    w2 = World(tmp + "/keys2", ["admin_keys"], inventory_edit=second_group)
    check(not assert_holds(w2, "sec-dns", one), "a host in two key groups must be refused")
    check(w2.value("sec-dns", "admin_keys_host_groups") == ["home_lan", "inside"], "both groups must be seen")
    w3 = World(tmp + "/keys3", ["admin_keys"], inventory_edit=in_opnsense)
    check(not assert_holds(w3, "sec-dns", one), "a host in an excluded group must be refused")
    check("admin_keys_source_by_group" not in (ROLES / "admin_keys" / "defaults" / "main.yml").read_text().replace("# ", ""), "the per-group pin table is gone")

    # The generate part: one key per group, never passphrase-protected, named by group.
    gen = task_by_name("admin_keys", "generate.yml", "Generate a key for each group")
    argv = gen["ansible.builtin.command"]["argv"]
    check(argv[argv.index("-N") + 1] == "" and argv[argv.index("-t") + 1] == "ed25519", "keys are ed25519 with an empty passphrase")
    check(gen["ansible.builtin.command"]["creates"].endswith("{{ item }}"), "ssh-keygen must be skipped when the key exists (creates)")
    check(wk.render(BASTION, gen["ansible.builtin.command"]["creates"], item="inside") == "/home/admin/.ssh/fleet-inside",
          "key path must be ~/.ssh/fleet-<group>")
    check(wk.value(BASTION, "admin_keys_prefix ~ 'inside'") == "fleet-inside", "key file prefix is fleet-")

    # ===================================================================================
    # syntax checks
    # ===================================================================================
    inv = build_inventory(tmp + "/syntax")
    empty_cfg = pathlib.Path(tmp) / "ansible.cfg"
    empty_cfg.write_text("[defaults]\n")
    env = dict(os.environ, ANSIBLE_ROLES_PATH=str(ROLES), ANSIBLE_CONFIG=str(empty_cfg))
    ap = shutil.which("ansible-playbook")
    for play in ("bastion", "admin-keys", "ssh-hardening"):
        r = subprocess.run([ap, "--syntax-check", "-i", str(inv / "hosts.yml"), str(ANSIBLE / "playbooks" / (play + ".yml"))],
                           env=env, capture_output=True, text=True, cwd=tmp)
        check(r.returncode == 0, "%s.yml failed --syntax-check:\n%s" % (play, r.stdout + r.stderr))

    # ===================================================================================
    # nft -c, in a container (alpine's nftables; nothing is installed on the host)
    # ===================================================================================
    docker = shutil.which("docker")
    # A client without a daemon (the shared test image) counts as not available.
    if docker and subprocess.run([docker, "info"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode:
        docker = None
    nft_ran = False
    if docker:
        for label, text in (("example inventory", ruleset), ("IPv4 ingest URL", r_ip)):
            f = pathlib.Path(tmp) / "rules.nft"
            f.write_text(text)
            r = subprocess.run(
                [docker, "run", "--rm", "--cap-add", "NET_ADMIN", "-v", "%s:/rules.nft:ro" % f, "alpine:latest",
                 "sh", "-c", "apk add -q --no-progress nftables >/dev/null 2>&1 && nft -c -f /rules.nft"],
                capture_output=True, text=True)
            nft_ran = True
            check(r.returncode == 0, "nft -c rejected the ruleset (%s):\n%s%s" % (label, r.stdout, r.stderr))
        # The checker must be able to fail: a broken rule is rejected.
        f.write_text(ruleset.replace("policy drop;", "policy dropp;", 1))
        r = subprocess.run(
            [docker, "run", "--rm", "--cap-add", "NET_ADMIN", "-v", "%s:/rules.nft:ro" % f, "alpine:latest",
             "sh", "-c", "apk add -q --no-progress nftables >/dev/null 2>&1 && nft -c -f /rules.nft"],
            capture_output=True, text=True)
        check(r.returncode != 0, "nft -c accepted a ruleset with a misspelt policy, so the nft check proves nothing")
    else:
        print("SKIPPED nft -c: docker is not available")

if errors:
    print("FAILED (%d of %d checks):" % (len(errors), checks))
    for e in errors:
        print(" - " + e)
    sys.exit(1)
print("ok: %d checks%s" % (checks, "" if nft_ran else " (nft -c skipped)"))
