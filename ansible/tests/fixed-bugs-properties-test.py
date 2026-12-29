#!/usr/bin/env python3
"""Property and exhaustive checks for bugs fixed in the ansible module, plus
invariants the module relies on but never stated.

Needs python3 with jinja2 and pyyaml; run from anywhere:

    python3 -I ansible/tests/fixed-bugs-properties-test.py

Input spaces here are finite (every playbook, every role template, every
example-inventory host, every value of a small domain), so each check is an
enumeration over the whole set, not a sample.

Every property is a function `checker(files) -> [error, ...]` over a dict of
file texts. The test runs it on the real files (expecting no errors) and on
mutated copies (expecting errors that contain the substring the mutation names),
so a checker that stops detecting its bug fails here, without editing the
repository. Mutations of YAML files edit the parsed document (find the task by
name, change one key), so reformatting a playbook does not turn a real mutation
into a no-op.

The alert annotation, alerting-file and Loki reject-window checks (bugs #23 and
#39) are not here: monitoring/tests/alert-rules-test.py owns them, so one fix to
those files breaks one test, in one PR.

Bugs (fix commit or PR) and the property each one violated:
  * #26 onboard.yml validated the private ingest certificate against the
    system trust store: EVERY uri task that talks to the ingest URL passes the
    homelab CA as ca_path, staged before it and removed after it. The ca_path
    expression is RENDERED: omitted when collector_ingest_ca_file is empty or
    blank, the staged path otherwise; the staging and removal tasks run exactly
    then; no ingest uri task turns certificate validation off.
  * #46 rootcheck on LXC guests: wazuh_rootcheck_enabled maps every value of
    its domain (bools, "true"/"false" in any case from -e) to one tag, and the
    default is "on" exactly when the guest is not an LXC; every play that
    applies the agent (roles: or include_role/import_role) gathers the fact
    the default reads: gather_facts is not false and gather_subset, when set,
    still collects `virtual`.
  * #11 upgrade-redis.yml copied the AOF directory while Redis rewrote it:
    the copy runs only with Redis stopped, and a failed copy removes the
    partial backup, starts Redis again and fails the play. No task before or
    inside the backup block ignores errors or overrides failed_when, the stat
    task checks the copy's own destination and the block runs exactly when it
    is absent, and nothing restarts or re-images Redis before the block.
  * #10 (registry 3.x reads /etc/distribution/config.yml, 2.x reads
    /etc/docker/registry/config.yml): the mounted config path matches the
    image major version, and the rendered compose file publishes only
    127.0.0.1:<image_registry_port>:5000 and nothing else.
  * #9/#10 fleet policy: desk appliances are never auto-patched by the fleet
    roles, and the tailnet router is never in tailscale_nodes.

Invariants (stated nowhere before this file):
  * every playbook `hosts:` names a group the example inventory defines
  * overlay groups only hold monitored hosts; autoupdate and no_autoupdate do
    not overlap; one central host; every monitored host has one platform leaf
    and a monitor_role once group_vars are applied
  * rules-availability.yaml names every monitored host exactly once
  * every variable a role template reads is defined by role defaults or vars,
    inventory vars, a set_fact/register of the role, or is read through
    `| default(...)` / is a documented exception
  * a role that reads gathered facts, used by a fact-free play, runs setup
  * no two listeners the role defaults, group_vars/all and group_vars/central
    configure share a port (the example inventory has no no_autoupdate host, so
    the autoupdate/no_autoupdate overlap check only runs on its mutation)
"""
import copy
import functools
import itertools
import pathlib
import re
import sys

import jinja2
import jinja2.meta
import yaml

ANSIBLE = pathlib.Path(__file__).resolve().parent.parent
REPO = ANSIBLE.parent
errors = []


def fail(msg):
    errors.append(msg)


_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


@functools.lru_cache(maxsize=None)
def yload(text):
    """Parsed YAML of a text, cached: the checkers re-read the same files many times and the
    pure-Python loader was most of the run time. The result is shared, so callers must not
    modify it (use copy.deepcopy)."""
    return yaml.load(text, Loader=_LOADER)


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def read(p):
    return pathlib.Path(p).read_text()


def env(**kw):
    e = jinja2.Environment(undefined=jinja2.StrictUndefined, keep_trailing_newline=True, **kw)
    e.tests["match"] = lambda v, pat: re.match(pat, str(v)) is not None
    e.filters["ternary"] = lambda c, a, b=None: a if c else b
    e.filters["bool"] = lambda v: str(v).lower() in ("1", "true", "yes", "on")
    return e


def flat(tasks):
    """Every task, descending into block/rescue/always."""
    for t in tasks or []:
        yield t
        for k in ("block", "rescue", "always"):
            if k in t:
                yield from flat(t[k])


def play_tasks(play):
    for k in ("pre_tasks", "tasks", "post_tasks"):
        yield from flat(play.get(k))


def module(task, name):
    for k in (name, "ansible.builtin." + name):
        if k in task:
            v = task[k]
            return v if isinstance(v, dict) else {"_raw_params": v}
    return None


def same(a, b):
    """Whether two file texts mean the same: equal parsed YAML when both parse, else equal text."""
    if a == b:
        return True
    if not (isinstance(a, str) and isinstance(b, str)):
        return False
    try:
        return yload(a) == yload(b)
    except yaml.YAMLError:
        return False


def judge(name, label, errs, expect):
    """A mutation must be caught, and by the error it is named for."""
    if not errs:
        fail("%s: mutation %r was NOT caught" % (name, label))
    elif not any(expect in e for e in errs):
        fail("%s: mutation %r was caught, but not for %r: %s" % (name, label, expect, errs[:3]))


def run(name, checker, files, mutations):
    """checker(files) must be clean on the real files and dirty on every
    mutation. A mutation is (label, file key, function text -> text, expected error substring)."""
    real = checker(files)
    for e in real:
        fail("%s: %s" % (name, e))
    if real:
        return  # mutations only mean something on a clean baseline
    for label, key, fn, expect in mutations:
        m = dict(files)
        m[key] = fn(files[key])
        if same(m[key], files[key]):
            fail("%s: mutation %r changed nothing (the mutation is a no-op)" % (name, label))
            continue
        judge(name, label, checker(m), expect)


def all_tasks(play):
    """Every task of a play, handlers included, descending into block/rescue/always."""
    for k in ("pre_tasks", "tasks", "post_tasks", "handlers"):
        yield from flat(play.get(k))


def edit_yaml(fn):
    """A text -> text mutation that edits the parsed document: fn(plays) changes it in place."""
    def apply(text):
        plays = copy.deepcopy(yload(text))
        fn(plays)
        return yaml.safe_dump(plays, sort_keys=False, width=10000)
    return apply


def edit_task(name, fn):
    """Like edit_yaml, on every task called `name` (a missing task is a test bug, not a pass)."""
    def edit(plays):
        hit = [t for play in plays for t in all_tasks(play) if t.get("name") == name]
        if not hit:
            raise SystemExit("edit_task: no task named %r" % name)
        for t in hit:
            fn(t)
    return edit_yaml(edit)


def render_expr(expr, **ctx):
    """Render a Jinja expression (a `{{ }}` string, or a bare `when:` expression) with
    `omit` as a visible sentinel."""
    text = str(expr).strip()
    m = re.fullmatch(r"\{\{(.*)\}\}", text, re.S)
    return env().from_string("{{ " + (m.group(1) if m else text) + " }}").render(omit=OMIT, **ctx)


OMIT = "__omit__"


def when_holds(task, **ctx):
    w = task.get("when", True)
    for part in (w if isinstance(w, list) else [w]):
        if part is True:
            continue
        if part is False or render_expr(part, **ctx) != "True":
            return False
    return True


def drop_task(text, name):
    """Remove the YAML task whose `- name:` line equals `name` (text-level)."""
    lines = text.split("\n")
    out, i, hit = [], 0, False
    while i < len(lines):
        m = re.match(r"^(\s*)- name: (.*)$", lines[i])
        if m and m.group(2).strip().strip("\"'") == name:
            hit = True
            ind = len(m.group(1))
            i += 1
            while i < len(lines) and (not lines[i].strip() or len(lines[i]) - len(lines[i].lstrip()) > ind):
                i += 1
            continue
        out.append(lines[i])
        i += 1
    if not hit:
        raise SystemExit("drop_task: no task named %r" % name)
    return "\n".join(out)


# --------------------------------------------------------------------------
# inventory model (example inventory + group_vars + host_vars)
# --------------------------------------------------------------------------
def load_inventory(text):
    inv = yload(text)["all"]
    groups = {}

    def walk(name, node):
        g = groups.setdefault(name, {"hosts": {}, "children": set()})
        for h, v in (node.get("hosts") or {}).items():
            g["hosts"][h] = v or {}
        for c, cn in (node.get("children") or {}).items():
            g["children"].add(c)
            walk(c, cn or {})

    for c, cn in inv["children"].items():
        walk(c, cn or {})
    return inv, groups


def members(groups, g):
    r = set(groups[g]["hosts"])
    for c in groups[g]["children"]:
        r |= members(groups, c)
    return r


def host_groups(groups, h):
    return {g for g in groups if h in members(groups, g)}


def group_vars(g):
    f = ANSIBLE / "inventory" / "group_vars" / g / "main.yml"
    return yload(f.read_text()) or {} if f.exists() else {}


def host_vars(h):
    f = ANSIBLE / "inventory" / "host_vars" / (h + ".yml")
    return yload(f.read_text()) or {} if f.exists() else {}


def resolved_var(inv, groups, h, name):
    """Value of a variable for a host, ignoring Jinja: host_vars, inventory
    host entry, then group_vars of every group the host is in, then all."""
    hv = host_vars(h)
    if name in hv:
        return hv[name]
    for g in groups.values():
        if h in g["hosts"] and name in g["hosts"][h]:
            return g["hosts"][h][name]
    for g in sorted(host_groups(groups, h)):
        gv = group_vars(g)
        if name in gv:
            return gv[name]
    allv = group_vars("all")
    if name in allv:
        return allv[name]
    return inv.get("vars", {}).get(name)


def check_inventory(files):
    errs = []
    inv, groups = load_inventory(files["inventory"])
    mon = members(groups, "monitored")
    for g in ("wazuh_agents", "autoupdate", "no_autoupdate", "lan_guests", "security_guests"):
        extra = members(groups, g) - mon
        if extra:
            errs.append("group %s holds hosts that are not monitored: %s" % (g, sorted(extra)))
    both = members(groups, "autoupdate") & members(groups, "no_autoupdate")
    if both:
        errs.append("in both autoupdate and no_autoupdate: %s" % sorted(both))
    desk = members(groups, "desk_appliances") & (members(groups, "autoupdate") | members(groups, "no_autoupdate"))
    if desk:
        errs.append("desk_appliances patched by the fleet roles too: %s" % sorted(desk))
    if "tailscale-router" in members(groups, "tailscale_nodes"):
        errs.append("tailscale-router is in tailscale_nodes")
    if members(groups, "wazuh_manager") & members(groups, "wazuh_agents"):
        errs.append("the Wazuh manager is also in wazuh_agents")
    if len(members(groups, "central")) != 1:
        errs.append("central must hold exactly one host (central_host_label reads the first): %s"
                    % sorted(members(groups, "central")))
    leaves = [g for g in groups if g.endswith("_debian") and g != "monitored"]
    for h in sorted(mon):
        mine = [g for g in leaves if h in groups[g]["hosts"]]
        if len(mine) != 1:
            errs.append("%s is in %d platform leaves %s, want exactly 1" % (h, len(mine), mine))
        if not resolved_var(inv, groups, h, "monitor_role"):
            errs.append("%s has no monitor_role (inventory, host_vars or group_vars)" % h)
    return errs


def check_availability(files):
    errs = []
    inv, groups = load_inventory(files["inventory"])
    mon = sorted(members(groups, "monitored"))
    hostvars = {}
    for h in mon:
        mh = resolved_var(inv, groups, h, "monitor_hostname")
        if not mh or "{{" in str(mh):
            mh = h  # group_vars/all: "{{ inventory_hostname }}"
        hostvars[h] = {"monitor_hostname": mh}
    text = env().from_string(files["availability"]).render(
        groups={"monitored": mon}, hostvars=hostvars, central_host_label="main-server")
    doc = yload(text)
    rules = {r["uid"]: r for g in doc["groups"] for r in g["rules"]}
    expr = next(d for d in rules["fleet-host-down"]["data"] if d["refId"] == "A")["model"]["expr"]
    labels = re.findall(r'label_replace\(vector\(0\), "host", "([^"]+)"', expr)
    want = sorted(hostvars[h]["monitor_hostname"] for h in mon)
    if sorted(labels) != want:
        errs.append("fleet-host-down floors %s != monitored host labels %s" % (sorted(labels), want))
    # A host that lends its GPU out is off during a lease: the portal's metric stands in for it, before the floors.
    lent = dict(hostvars, **{mon[0]: dict(hostvars[mon[0]], grafana_alerting_lends_gpu=True)})
    lend_doc = yload(env().from_string(files["availability"]).render(
        groups={"monitored": mon}, hostvars=lent, central_host_label="main-server"))
    name = hostvars[mon[0]]["monitor_hostname"]
    for uid, word in (("fleet-host-down", "or"), ("fleet-collector-lagging", "unless on (host)")):
        with_, without = ((next(d for g in x["groups"] for r in g["rules"] if r["uid"] == uid for d in r["data"] if d["refId"] == "A"))
                          ["model"]["expr"] for x in (lend_doc, doc))
        if "gpu_lease_live" in without:
            errs.append(uid + " follows leases for a host that lends nothing")
        found = re.findall(re.escape(word) + r' label_replace\(max\(max_over_time\(gpu_lease_live\{[^}]*\}\[10m\]\)\) > 0, "host", "([^"]+)"', with_)
        if found != [name]:
            errs.append("%s does not follow the leases of %s: %s" % (uid, name, found))
        if uid == "fleet-host-down" and found and with_.index("gpu_lease_live") > with_.index("vector(0)"):
            errs.append("the floor of a lent host comes before its lease")
    if len(set(want)) != len(want):
        errs.append("two monitored hosts share a monitor_hostname: %s" % want)
    return errs


# --------------------------------------------------------------------------
# #26  private ingest CA in every ingest reachability check
# --------------------------------------------------------------------------
BLANKS = ["", " ", "\t", " \n "]
STAGED = "/staged/ca.crt"


def check_ingest_ca(files):
    errs, n = [], 0
    for pb, text in files["playbooks"].items():
        for play in yload(text):
            tasks = list(play_tasks(play))
            for i, t in enumerate(tasks):
                uri = module(t, "uri")
                if not uri or not re.search(r"prometheus_remote_write_url|loki_write_url", str(uri.get("url", ""))):
                    continue
                n += 1
                where = "%s: task %r" % (pb, t.get("name"))
                if uri.get("validate_certs", True) not in (True, "true", "yes", "{{ true }}"):
                    errs.append(where + " sets validate_certs to %r: certificate validation must stay on" % uri["validate_certs"])
                ca = str(uri.get("ca_path", ""))
                try:
                    names = jinja2.meta.find_undeclared_variables(
                        env().parse("{{ %s }}" % re.sub(r"^\{\{|\}\}$", "", ca.strip())))
                except jinja2.TemplateSyntaxError:
                    names = set()
                others = sorted(names - {"collector_ingest_ca_file", "omit"})
                if not ca or "collector_ingest_ca_file" not in names or len(others) != 1:
                    errs.append(where + " does not pass ca_path (it must depend only on collector_ingest_ca_file "
                                "and one staged-path variable): %r" % ca)
                    continue
                var = others[0]
                if not (play.get("vars") or {}).get(var):
                    errs.append(where + ": ca_path variable %s is not defined in the play vars" % var)
                # The expression, rendered: omitted for an empty or blank file name, the staged path otherwise.
                for blank in BLANKS:
                    got = render_expr(ca, collector_ingest_ca_file=blank, **{var: STAGED})
                    if got != OMIT:
                        errs.append(where + ": ca_path renders %r for collector_ingest_ca_file=%r, want omit" % (got, blank))
                got = render_expr(ca, collector_ingest_ca_file="/x/ca.crt", **{var: STAGED})
                if got != STAGED:
                    errs.append(where + ": ca_path renders %r for a CA file, want the staged path" % got)
                staged = [x for x in tasks[:i] if module(x, "copy") and
                          str(module(x, "copy").get("dest", "")) == "{{ %s }}" % var]
                removed = [x for x in tasks[i + 1:] if module(x, "file") and
                           module(x, "file").get("state") == "absent" and
                           str(module(x, "file").get("path", "")) == "{{ %s }}" % var]
                if not staged:
                    errs.append(where + ": no earlier copy stages the CA at %s" % var)
                elif "collector_ingest_ca_file" not in str(module(staged[-1], "copy").get("src", "")):
                    errs.append(where + ": the staged CA does not come from collector_ingest_ca_file")
                if not removed:
                    errs.append(where + ": no later file/absent task removes %s" % var)
                for x in staged[-1:] + removed[:1]:
                    if x.get("changed_when") is not False:
                        errs.append(where + ": staging/removal task %r can report a change (breaks changed=0)"
                                    % x.get("name"))
                    # runs exactly when a CA file is configured
                    for blank in BLANKS:
                        if when_holds(x, collector_ingest_ca_file=blank):
                            errs.append(where + ": staging/removal task %r runs for collector_ingest_ca_file=%r"
                                        % (x.get("name"), blank))
                    if not when_holds(x, collector_ingest_ca_file="/x/ca.crt"):
                        errs.append(where + ": staging/removal task %r does not run when a CA file is configured"
                                    % x.get("name"))
    if n == 0:
        errs.append("found no uri task that talks to the ingest URL: the checker is looking in the wrong place")
    return errs


def ingest_ca_matrix():
    """collector_ingest_ca_file over every combination of the inventory vars
    that decide it, using the real expressions from group_vars/all and
    group_vars/central."""
    errs = []
    base_vars = group_vars("all")
    central = group_vars("central")
    e = env()
    for is_central, base, ca in itertools.product(
            (False, True), (None, "", "https://10.0.0.10", "http://10.0.0.10"), (None, "/pki/ca.crt")):
        v = dict(base_vars)
        v.update({"monitoring_domain": "monitor.example.com", "vault_collector_basic_auth_password": "x"})
        if is_central:
            v.update(central)
        if base is not None:
            v["monitoring_ingest_base_url"] = base
        if ca is not None:
            v["monitoring_ingest_ca_file"] = ca
        for _ in range(6):  # resolve references between vars
            for k, val in list(v.items()):
                if isinstance(val, str) and ("{{" in val or "{%" in val):
                    ctx = {a: b for a, b in v.items() if a != k}
                    try:
                        v[k] = e.from_string(val).render(**ctx).strip()
                    except jinja2.UndefinedError:
                        pass
        url = v["prometheus_remote_write_url"]
        got = v["collector_ingest_ca_file"]
        tag = "central=%s base=%r ca=%r" % (is_central, base, ca)
        if got and not url.startswith("https://"):
            errs.append("%s: a CA is staged for the non-TLS URL %s" % (tag, url))
        want = ca if (ca and base and base.startswith("https://") and not is_central) else ""
        if got != want:
            errs.append("%s: collector_ingest_ca_file=%r want %r (url %s)" % (tag, got, want, url))
    return errs


# --------------------------------------------------------------------------
# #46  rootcheck follows one flag
# --------------------------------------------------------------------------
def check_rootcheck(files):
    errs = []
    defaults = yload(files["wazuh_defaults"])
    e = env()
    tmpl = e.from_string(files["ossec"])

    def disabled(value):
        v = dict(defaults)
        v.update(wazuh_rootcheck_enabled=value, wazuh_manager_address="10.0.0.1", inventory_hostname="h")
        m = re.search(r"<rootcheck>\s*<disabled>(\w+)</disabled>", tmpl.render(**v))
        return m.group(1) if m else None

    truthy = [True, "true", "True", "TRUE", "tRuE"]
    falsy = [False, "false", "False", "FALSE", "fAlSe"]
    for val in truthy:
        if disabled(val) != "no":
            errs.append("wazuh_rootcheck_enabled=%r renders <disabled>%s</disabled>, want no" % (val, disabled(val)))
    for val in falsy:
        if disabled(val) != "yes":
            errs.append("wazuh_rootcheck_enabled=%r renders <disabled>%s</disabled>, want yes" % (val, disabled(val)))
    # The default: on exactly when the guest is not an LXC (fact unset counts as not LXC).
    expr = defaults["wazuh_rootcheck_enabled"]
    for virt in ("lxc", "kvm", "qemu", "docker", "xen", "vmware", "NA", "", None):
        facts = {} if virt is None else {"ansible_virtualization_type": virt}
        try:
            got = jinja2.Environment(undefined=jinja2.StrictUndefined).from_string(expr).render(**facts)
        except jinja2.UndefinedError as ex:
            errs.append("default for virtualization %r fails: %s" % (virt, ex))
            continue
        want = "False" if virt == "lxc" else "True"
        if got != want:
            errs.append("default for virtualization %r is %s, want %s" % (virt, got, want))
        if disabled(got) != ("yes" if virt == "lxc" else "no"):
            errs.append("default for %r renders <disabled>%s</disabled>" % (virt, disabled(got)))
    return errs


def collects_virtual(subset):
    """Whether an Ansible gather_subset still collects the `virtual` facts (ansible_virtualization_type)."""
    parts = [x for x in ([subset] if isinstance(subset, str) else list(subset or [])) if x]
    if "!virtual" in parts:
        return False
    return "all" in parts or "virtual" in parts or not parts


def applies_wazuh(play):
    roles = [r if isinstance(r, str) else r.get("role") for r in play.get("roles", [])]
    if "wazuh_agent" in roles:
        return True
    for t in play_tasks(play):
        for m in ("include_role", "import_role"):
            if (module(t, m) or {}).get("name") == "wazuh_agent":
                return True
    return False


def runs_setup_first(play):
    for t in play_tasks(play):
        setup = module(t, "setup")
        if setup is not None:
            return collects_virtual(setup.get("gather_subset"))
    return False


def check_rootcheck_fact_gathered(files):
    """The default reads ansible_virtualization_type: a play that applies the role with
    gather_facts false, or with a gather_subset that leaves out `virtual`, would leave it
    undefined and silently turn rootcheck back on in every LXC."""
    errs, n = [], 0
    for pb, text in files["playbooks"].items():
        for play in yload(text):
            if not applies_wazuh(play):
                continue
            n += 1
            where = "%s: play %r uses wazuh_agent" % (pb, play.get("name"))
            if play.get("gather_facts", True) is False and not runs_setup_first(play):
                errs.append(where + " with gather_facts: false")
            if "gather_subset" in play and not collects_virtual(play["gather_subset"]):
                errs.append(where + " with gather_subset %r, which leaves out the virtual facts" % play["gather_subset"])
    if n == 0:
        errs.append("no playbook installs wazuh_agent")
    return errs


# --------------------------------------------------------------------------
# #11  Redis AOF copied only while Redis is stopped
# --------------------------------------------------------------------------
def command_text(task):
    c = module(task, "command") or module(task, "shell") or {}
    return str(c.get("cmd", "")) + " " + str(c.get("_raw_params", ""))


def check_redis(files):
    errs = []
    play = yload(files["upgrade-redis"])[0]
    tasks = play["tasks"]
    copies = [(i, t) for i, t in enumerate(tasks) if "block" in t and
              any("cp -a" in command_text(x) for x in t["block"])]
    if len(copies) != 1:
        return ["want exactly one block that copies the Redis data, found %d" % len(copies)]
    idx, blk = copies[0]
    body = blk["block"]
    cp_pos = next(i for i, x in enumerate(body) if "cp -a" in command_text(x))
    stops = [i for i, x in enumerate(body) if "docker stop redis" in command_text(x)]
    if not stops or min(stops) > cp_pos:
        errs.append("the copy is not preceded by `docker stop redis` inside the same block")
    cp = module(body[cp_pos], "command")
    dest = cp["cmd"].split()[-1]
    if cp.get("creates") != dest:
        errs.append("the copy's creates: does not guard %s" % dest)
    # No task that must succeed may swallow its failure, or the copy runs with Redis up,
    # the rescue never runs, or the backup is skipped without anyone noticing.
    for x in body + tasks[:idx]:
        if x.get("ignore_errors") not in (None, False) or x.get("ignore_unreachable") not in (None, False):
            errs.append("task %r ignores errors (ignore_errors), so a failed step does not stop the backup" % x.get("name"))
        if "failed_when" in x:
            errs.append("task %r overrides failed_when, so a failed step does not stop the backup" % x.get("name"))
    # The skip guard: the stat task looks at the copy's own destination, and the block runs
    # exactly when that does not exist.
    stats = [t for t in tasks[:idx] if (module(t, "stat") or {}).get("path") == dest and t.get("register")]
    if len(stats) != 1:
        errs.append("want one stat task of %s with a register before the backup block, found %d" % (dest, len(stats)))
    else:
        when = blk.get("when")
        when = when[0] if isinstance(when, list) and len(when) == 1 else when
        want = "not %s.stat.exists" % stats[0]["register"]
        if re.sub(r"[\s()]", "", str(when)) != re.sub(r"\s", "", want):
            errs.append("the backup block's when is %r, want exactly %r (skipped only when the backup exists)" % (when, want))
    rescue = blk.get("rescue") or []
    if not any((module(x, "file") or {}).get("path") == dest and (module(x, "file") or {}).get("state") == "absent"
               for x in rescue):
        errs.append("rescue does not remove the partial backup %s" % dest)
    if not any("docker start redis" in command_text(x) for x in rescue):
        errs.append("rescue does not start Redis again")
    if not any(module(x, "fail") for x in rescue):
        errs.append("rescue does not fail the play")
    # Nothing that changes or restarts Redis, or its image, may run before the backup block.
    for t in tasks[:idx]:
        if any(module(t, m) for m in ("replace", "lineinfile", "blockinfile", "copy", "template")):
            errs.append("task %r changes the image before the backup" % t.get("name"))
        if re.search(r"compose|sed -i|docker (pull|run|rm|rmi|restart|stop|start|kill)", command_text(t)):
            errs.append("task %r changes or restarts Redis before the backup: %s" % (t.get("name"), command_text(t).strip()))
    after = [t for t in tasks[idx + 1:] if "up -d" in command_text(t)]
    if not after:
        errs.append("no `up -d` after the backup block brings Redis back")
    return errs


# --------------------------------------------------------------------------
# #10  registry config path follows the image major version
# --------------------------------------------------------------------------
def registry_context(files, **over):
    ctx = {"ansible_facts": {"distribution": "Debian", "architecture": "x86_64"}}
    ctx.update(yload(files["registry_defaults"]) or {})
    ctx.update(yload(files["registry_vars"]) or {})
    ctx.update(over)
    e = env()
    for _ in range(5):  # resolve references between variables
        for k, v in list(ctx.items()):
            if isinstance(v, str) and ("{{" in v or "{%" in v):
                try:
                    ctx[k] = e.from_string(v).render(**ctx).strip()
                except jinja2.UndefinedError:
                    pass
    return ctx


def check_registry(files):
    errs = []
    image = yload(files["registry_defaults"])["image_registry_image"]
    cfg = yload(files["registry_vars"])["image_registry_container_config"]
    m = re.fullmatch(r"registry:(\d+)\.\d+\.\d+", image)
    if not m:
        return ["image_registry_image %r is not pinned to registry:<major>.<minor>.<patch>" % image]
    want = "/etc/distribution/config.yml" if int(m.group(1)) >= 3 else "/etc/docker/registry/config.yml"
    if cfg != want:
        errs.append("image %s reads %s, but the role mounts the config at %s" % (image, want, cfg))
    # The compose file, rendered with the defaults and with another port: it publishes the
    # registry on loopback only, and nothing else. A comment or a second mapping cannot hide.
    for port in (yload(files["registry_defaults"])["image_registry_port"], 5443):
        ctx = registry_context(files, image_registry_port=port)
        doc = yload(env().from_string(files["registry_compose"]).render(**ctx))
        services = doc.get("services") or {}
        if "registry" not in services:
            errs.append("the rendered compose file has no registry service")
            continue
        for svc, spec in services.items():
            ports = [str(x) for x in spec.get("ports") or []]
            if spec.get("network_mode") == "host":
                errs.append("service %s uses network_mode host" % svc)
            if svc == "registry" and ports != ["127.0.0.1:%s:5000" % port]:
                errs.append("registry publishes ports %s, want exactly ['127.0.0.1:%s:5000']" % (ports, port))
            elif svc != "registry" and any(not x.startswith("127.0.0.1:") for x in ports):
                errs.append("service %s publishes ports %s outside loopback" % (svc, ports))
    return errs


# --------------------------------------------------------------------------
# invariant: templates read only defined variables
# --------------------------------------------------------------------------
MAGIC = {"inventory_hostname", "hostvars", "groups", "group_names", "ansible_facts", "play_hosts", "playbook_dir",
         "role_path", "omit", "lookup", "query", "ansible_managed", "item", "loop", "lookup"}
# Reads that are guarded where they are used; each needs the reason it is safe.
UNDEFINED_OK = {
    ("alloy_collector", "gpu_exporter_listen_addr"): "gpu_exporter role default; only read inside `if gpu_exporter_available`",
    ("desk_appliance", "desk_appliance_audio_default_sink"): "optional, guarded by `is defined`",
    ("desk_appliance", "desk_appliance_audio_default_source"): "optional, guarded by `is defined`",
}


def names_in_tasks(obj, out):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "register" and isinstance(v, str):
                out.add(v)
            if k in ("ansible.builtin.set_fact", "set_fact") and isinstance(v, dict):
                out |= set(v)
            if k == "vars" and isinstance(v, dict):
                out |= set(v)
            if k == "loop_var":
                out.add(v)
            names_in_tasks(v, out)
    elif isinstance(obj, list):
        for v in obj:
            names_in_tasks(v, out)


def check_template_vars(files):
    errs = []
    inv_vars = set()
    for k, text in files["inventory_vars"].items():
        d = yload(text)
        if isinstance(d, dict):
            inv_vars |= set(d.get("all", {}).get("vars", {})) if "all" in d else set(d)
    class AnyName(dict):  # Ansible adds hundreds of filters and tests; only names matter here
        def __contains__(self, k):
            return True

        def __getitem__(self, k):
            return lambda *a, **kw: None

        def get(self, k, default=None):
            return lambda *a, **kw: None

    e = jinja2.Environment()
    e.filters = AnyName(e.filters)
    e.tests = AnyName(e.tests)
    seen = set()
    for role, parts in files["roles"].items():
        defined = set()
        for text in parts["vars"]:
            defined |= set(yload(text) or {})
        for text in parts["tasks"]:
            names_in_tasks(yload(text), defined)
        for rel, text in parts["templates"].items():
            try:
                tree = e.parse(text)
            except jinja2.TemplateSyntaxError as ex:
                errs.append("%s/%s does not parse: %s" % (role, rel, ex))
                continue
            guarded = {n.node.name for n in tree.find_all(jinja2.nodes.Filter)
                       if n.name == "default" and isinstance(n.node, jinja2.nodes.Name)}
            # meta also lists names a `{% set %}` inside an `if` only binds (`{% set _ = x.append(y) %}`),
            # so keep those the template really reads; NSRef is `{% set ns.attr = v %}` reading `ns`
            read_names = {n.name for n in tree.find_all(jinja2.nodes.Name) if n.ctx == "load"}
            read_names |= {n.name for n in tree.find_all(jinja2.nodes.NSRef)}
            for name in jinja2.meta.find_undeclared_variables(tree) & read_names:
                if name in MAGIC or name.startswith("ansible_"):
                    continue
                # a name some playbook happens to set is not defined for every role; reading it
                # through `| default(...)` is the way to say the template copes with it missing
                if name in defined or name in inv_vars or name in guarded:
                    continue
                key = (role, name)
                seen.add(key)
                if key not in UNDEFINED_OK:
                    errs.append("%s/%s reads %s, defined nowhere" % (role, rel, name))
    for key in sorted(set(UNDEFINED_OK) - seen):
        errs.append("%s is no longer an undefined read: drop it from UNDEFINED_OK" % (key,))
    return errs


# --------------------------------------------------------------------------
# invariant: playbook host patterns name real groups
# --------------------------------------------------------------------------
HOSTNAMES_OK = {"memory", "cloud-services"}  # upgrade-redis.yml targets two named hosts


def check_playbook_hosts(files):
    errs = []
    inv, groups = load_inventory(files["inventory"])
    known = set(groups) | members(groups, "monitored") | HOSTNAMES_OK | {"all", "localhost"}
    for pb, text in files["playbooks"].items():
        for play in yload(text):
            pattern = play.get("hosts")
            if pattern is None:
                continue
            if "{{" in str(pattern):
                for g in re.findall(r"groups\['(\w+)'\]", str(pattern)):
                    if g not in groups:
                        errs.append("%s: hosts expression names undefined group %s" % (pb, g))
                continue
            for part in re.split(r"[:,]", str(pattern)):
                part = part.lstrip("!&")
                if part not in known:
                    errs.append("%s: hosts: %s is not a group in hosts.example.yml" % (pb, part))
    return errs


# --------------------------------------------------------------------------
# invariant: fact readers in fact-free plays run setup
# --------------------------------------------------------------------------
NONFACT = (r"check_mode|host|user|limit|play_hosts|play_batch|version|port|connection|python_interpreter|ssh_\w+|"
           r"become\w*|managed|run_tags|skip_tags|diff_mode|verbosity|inventory_sources|config_file|forks|"
           r"playbook_python|facts_gathered")
FACT = re.compile(r"\bansible_(?!(?:%s)\b)\w+|\bansible_facts\b" % NONFACT)


def check_fact_free(files):
    errs = []
    for pb, text in files["playbooks"].items():
        for play in yload(text):
            if play.get("gather_facts", True) is not False:
                continue
            for r in play.get("roles", []):
                r = r if isinstance(r, str) else r.get("role")
                parts = files["role_text"][r]
                if FACT.search(parts) and not re.search(r"ansible\.builtin\.setup|^\s*setup:", parts, re.M):
                    errs.append("%s: fact-free play %r uses role %s, which reads %s and never runs setup"
                                % (pb, play.get("name"), r, sorted(set(FACT.findall(parts)))))
    return errs


# --------------------------------------------------------------------------
# invariant: no two listeners share a port
# --------------------------------------------------------------------------
REMOTE = {"network_history_db_port", "wazuh_manager_enrollment_port", "wazuh_manager_event_port"}


def listeners(files):
    found = {}
    for role, text in files["role_defaults"].items():
        for k, v in (yload(text) or {}).items():
            if k in REMOTE or not re.search(r"listen|_port$", k):
                continue
            port = None
            if isinstance(v, int) and v > 0:
                port = v
            elif isinstance(v, str) and re.search(r":(\d+)$", v):
                port = int(re.search(r":(\d+)$", v).group(1))
            elif isinstance(v, str) and v.isdigit() and int(v) > 0:
                port = int(v)
            if port:
                found["%s.%s" % (role, k)] = port
    # The central host runs every role's defaults with group_vars/all and group_vars/central on top.
    for text in (files["all_vars"], files["central_vars"]):
        for k, v in (yload(text) or {}).items():
            for key in [x for x in found if x.split(".", 1)[1] == k]:
                port = re.search(r":(\d+)$", str(v))
                if port:
                    found[key] = int(port.group(1))
                elif str(v).isdigit() and int(v) > 0:
                    found[key] = int(v)
    central = yload(files["central_vars"])
    for k in ("prometheus_remote_write_url", "loki_write_url"):
        found["central.%s" % k] = int(re.search(r":(\d+)/", central[k]).group(1))
    found["central.alloy_syslog_listener_port"] = int(central["alloy_syslog_listener_port"])
    found["grafana_alerting.grafana_api_url"] = int(re.search(r":(\d+)$", yload(
        files["role_defaults"]["grafana_alerting"])["grafana_api_url"]).group(1))
    return found


def check_ports(files):
    by_port = {}
    for k, p in listeners(files).items():
        by_port.setdefault(p, []).append(k)
    errs = ["port %d is bound by %s" % (p, ks) for p, ks in sorted(by_port.items()) if len(ks) > 1]
    if len(by_port) < 8:
        errs.append("only %d distinct listener ports found: the extraction is broken" % len(by_port))
    return errs


# --------------------------------------------------------------------------
# gather the real files
# --------------------------------------------------------------------------
def collect():
    pbs = {p.name: read(p) for p in sorted((ANSIBLE / "playbooks").glob("*.yml"))}
    roles, role_text, role_defaults = {}, {}, {}
    for r in sorted((ANSIBLE / "roles").iterdir()):
        parts = {"vars": [], "tasks": [], "templates": {}}
        for sub in ("defaults", "vars"):
            d = r / sub
            if d.exists():
                parts["vars"] += [read(f) for f in sorted(d.glob("*.yml"))]
        if (r / "defaults" / "main.yml").exists():
            role_defaults[r.name] = read(r / "defaults" / "main.yml")
        if (r / "tasks").exists():
            parts["tasks"] = [read(f) for f in sorted((r / "tasks").glob("*.yml"))]
        if (r / "templates").exists():
            parts["templates"] = {str(f.relative_to(r / "templates")): read(f)
                                  for f in sorted((r / "templates").rglob("*")) if f.is_file()}
        roles[r.name] = parts
        role_text[r.name] = "\n".join(read(f) for f in sorted(r.rglob("*"))
                                      if f.is_file() and f.suffix in (".yml", ".j2", ".yaml", ".sh", ".py"))
    inv_vars = {str(f): read(f) for f in sorted((ANSIBLE / "inventory").rglob("*.yml"))
                if f.name not in ("vault.yml", "hosts.example.yml")}
    inv_vars["example"] = read(ANSIBLE / "inventory" / "hosts.example.yml")
    return {
        "playbooks": pbs,
        "inventory": read(ANSIBLE / "inventory" / "hosts.example.yml"),
        "inventory_vars": inv_vars,
        "availability": read(ANSIBLE / "roles/grafana_alerting/templates/rules-availability.yaml.j2"),
        "wazuh_defaults": read(ANSIBLE / "roles/wazuh_agent/defaults/main.yml"),
        "ossec": read(ANSIBLE / "roles/wazuh_agent/templates/ossec.conf.j2"),
        "upgrade-redis": pbs["upgrade-redis.yml"],
        "registry_defaults": read(ANSIBLE / "roles/image_registry/defaults/main.yml"),
        "registry_vars": read(ANSIBLE / "roles/image_registry/vars/main.yml"),
        "registry_compose": read(ANSIBLE / "roles/image_registry/templates/compose.yml.j2"),
        "roles": roles,
        "role_text": role_text,
        "role_defaults": role_defaults,
        "all_vars": read(ANSIBLE / "inventory/group_vars/all/main.yml"),
        "central_vars": read(ANSIBLE / "inventory/group_vars/central/main.yml"),
    }


def selftest():
    """The helpers on explicit inputs that reach every branch, so a helper that stops rejecting
    what it must fails here instead of silently passing every playbook."""
    cases = {
        None: True, "": True, "all": True, "!all": False, "virtual": True, "!virtual": False,
        ("!all", "virtual"): True, ("all", "!virtual"): False, ("!all", "network"): False, ("min",): False,
    }
    for subset, want in cases.items():
        got = collects_virtual(list(subset) if isinstance(subset, tuple) else subset)
        if got != want:
            fail("selftest: collects_virtual(%r) = %r, want %r" % (subset, got, want))
    for ca, want in (("", OMIT), (" ", OMIT), ("/x", "S")):
        got = render_expr("{{ S if c | trim | length > 0 else omit }}", c=ca, S="S")
        if got != want:
            fail("selftest: render_expr(%r) = %r, want %r" % (ca, got, want))
    if when_holds({"when": "c | trim | length > 0"}, c="") or not when_holds({"when": "c | trim | length > 0"}, c="x"):
        fail("selftest: when_holds is wrong")
    if not when_holds({}) or when_holds({"when": False}) or when_holds({"when": ["c", "not c"]}, c=True):
        fail("selftest: when_holds is wrong for absent, false and list conditions")
    bound = ("{% for a, (b, c) in [] %}{% if a %}{% set _ = b ~ c %}{% endif %}{% endfor %}"
             "{% if true %}{% set u, v = 1, 2 %}{% endif %}{% macro m(p) %}{{ p }}{% endmacro %}"
             "{% with w = 1 %}{{ w }}{% endwith %}")
    unbound = "{% if true %}{% set x = 1 %}{% endif %}{{ nope }}{% set ns.attr = 1 %}"
    for tpl, want in ((bound, []), (unbound, ["nope", "ns"])):
        files = {"inventory_vars": {}, "roles": {"r": {"vars": [], "tasks": [], "templates": {"t": tpl}}}}
        got = sorted(e.split()[2].rstrip(",") for e in check_template_vars(files) if "defined nowhere" in e)
        if got != want:
            fail("selftest: check_template_vars(%r) flags %r, want %r" % (tpl, got, want))


def main():
    f = collect()
    selftest()
    N = "Confirm this host can reach the central ingest endpoint"
    STAGE = "Stage the private ingest CA for the reachability check"

    def run_pb(name, checker, pb, mutations):
        real = checker(f)
        for e in real:
            fail("%s: %s" % (name, e))
        if real:
            return
        for label, fn, expect in mutations:
            m = dict(f)
            m["playbooks"] = dict(f["playbooks"])
            m["playbooks"][pb] = fn(f["playbooks"][pb])
            if same(m["playbooks"][pb], f["playbooks"][pb]):
                fail("%s: mutation %r changed nothing" % (name, label))
            else:
                judge(name, label, checker(m), expect)

    def uri(fn):
        return edit_task(N, lambda t: fn(t["ansible.builtin.uri"]))

    # #26
    run_pb("onboard ingest check uses the homelab CA", check_ingest_ca, "onboard.yml", [
        ("no ca_path", uri(lambda u: u.pop("ca_path")), "does not pass ca_path"),
        ("CA never staged", lambda t: drop_task(t, STAGE), "no earlier copy stages"),
        ("staged CA never removed", lambda t: drop_task(t, "Remove the staged ingest CA"), "no later file/absent task removes"),
        ("staging reports changed", edit_task(STAGE, lambda t: t.pop("changed_when")), "can report a change"),
        ("ca_path from the wrong variable", uri(lambda u: u.update(ca_path=u["ca_path"].replace("collector_ingest_ca_file", "monitoring_domain"))), "does not pass ca_path"),
        ("ca_path omitted when a CA is set (inverted test)", uri(lambda u: u.update(ca_path=u["ca_path"].replace("length > 0 else", "length == 0 else"))), "renders"),
        ("a blank CA file name counts as set", uri(lambda u: u.update(ca_path=u["ca_path"].replace("| trim ", ""))), "renders"),
        ("certificate validation turned off", uri(lambda u: u.update(validate_certs=False)), "validate_certs"),
        ("staging inverted", edit_task(STAGE, lambda t: t.update(when="collector_ingest_ca_file | trim | length == 0")), "staging/removal task"),
        ("removal always runs", edit_task("Remove the staged ingest CA", lambda t: t.pop("when")), "runs for"),
        ("removal never runs", edit_task("Remove the staged ingest CA", lambda t: t.update(when="false")), "does not run when a CA file is configured"),
    ])
    for e in ingest_ca_matrix():
        fail("collector_ingest_ca_file matrix: " + e)

    # #46
    run("wazuh_rootcheck_enabled", check_rootcheck, f, [
        ("template inverts the flag", "ossec", lambda t: t.replace("'no' if", "'yes' if").replace("else 'yes'", "else 'no'"), "renders"),
        ("string 'false' counts as true", "ossec", lambda t: t.replace("(wazuh_rootcheck_enabled | string | lower) == 'true'", "wazuh_rootcheck_enabled"), "wazuh_rootcheck_enabled"),
        ("default ignores LXC", "wazuh_defaults", lambda t: t.replace("!= 'lxc'", "!= 'kvm'"), "default for virtualization"),
        ("default breaks without the fact", "wazuh_defaults", lambda t: t.replace("(ansible_virtualization_type | default(''))", "ansible_virtualization_type"), "fails"),
    ])

    def wazuh_play(fn):
        return edit_yaml(lambda plays: [fn(pl) for pl in plays if applies_wazuh(pl)])

    def via_include(pl):
        pl["roles"] = [r for r in pl["roles"] if (r if isinstance(r, str) else r.get("role")) != "wazuh_agent"]
        pl["gather_facts"] = False
        pl.setdefault("tasks", []).append({"name": "x", "ansible.builtin.include_role": {"name": "wazuh_agent"}})

    run_pb("rootcheck default needs the virtualization fact", check_rootcheck_fact_gathered, "wazuh-agents.yml", [
        ("play is fact-free", wazuh_play(lambda pl: pl.update(gather_facts=False)), "gather_facts: false"),
        ("gather_subset leaves out virtual", wazuh_play(lambda pl: pl.update(gather_subset=["!all"])), "gather_subset"),
        ("gather_subset excludes virtual", wazuh_play(lambda pl: pl.update(gather_subset=["all", "!virtual"])), "gather_subset"),
        ("role applied by include_role in a fact-free play", wazuh_play(via_include), "gather_facts: false"),
    ])

    # #11
    redis_block = "Back up the persistent Redis files with Redis stopped"
    STOP = "Stop Redis so the AOF cannot be rewritten during the copy"
    COPY = "Copy the persistent Redis files outside their Docker volume"

    def redis_task(name, fn):
        return edit_task(name, fn)

    def before_block(task):
        return edit_yaml(lambda plays: plays[0]["tasks"].insert(0, task))

    run("upgrade-redis backs up with Redis stopped", check_redis, f, [
        ("no stop before the copy", "upgrade-redis", lambda t: drop_task(t, STOP), "preceded by `docker stop redis`"),
        ("no partial-backup cleanup", "upgrade-redis", lambda t: drop_task(t, "Remove the partial backup"), "remove the partial backup"),
        ("no Redis restart on failure", "upgrade-redis", lambda t: drop_task(t, "Start Redis again after the failed backup"), "start Redis again"),
        ("failure does not fail the play", "upgrade-redis", lambda t: drop_task(t, "Stop before the image change"), "fail the play"),
        ("copy not guarded by creates", "upgrade-redis", redis_task(COPY, lambda t: t["ansible.builtin.command"].pop("creates")), "creates"),
        ("backup always re-run", "upgrade-redis", redis_task(redis_block, lambda t: t.pop("when")), "backup block's when"),
        ("backup guard inverted", "upgrade-redis", redis_task(redis_block, lambda t: t.update(when="memory_redis_backup.stat.exists")), "backup block's when"),
        ("stop ignores errors (copy with Redis up)", "upgrade-redis", redis_task(STOP, lambda t: t.update(ignore_errors=True)), "ignores errors"),
        ("copy failure swallowed (rescue never runs)", "upgrade-redis", redis_task(COPY, lambda t: t.update(failed_when=False)), "failed_when"),
        ("stat looks at the source volume", "upgrade-redis", redis_task("Check whether the Redis backup already exists", lambda t: t["ansible.builtin.stat"].update(path="/var/lib/docker/volumes/memory_redis_data/_data")), "stat task"),
        ("image changed by sed before the block", "upgrade-redis", before_block({"name": "x", "ansible.builtin.command": "sed -i s/redis:7/redis:8/ /root/memory/docker-compose.yml"}), "before the backup"),
        ("Redis recreated before the block", "upgrade-redis", before_block({"name": "x", "ansible.builtin.command": "docker compose -f /root/memory/docker-compose.yml up -d redis"}), "before the backup"),
        ("image replaced before the block", "upgrade-redis", before_block({"name": "x", "ansible.builtin.replace": {"path": "/x", "regexp": "a", "replace": "b"}}), "changes the image"),
    ])

    # #10
    run("registry config path matches the image major", check_registry, f, [
        ("2.x path with a 3.x image", "registry_vars", lambda t: t.replace("/etc/distribution/config.yml", "/etc/docker/registry/config.yml"), "reads"),
        ("image back to 2.x only", "registry_defaults", lambda t: t.replace("registry:3.1.2", "registry:2.8.3"), "reads"),
        ("registry published on all interfaces", "registry_compose", lambda t: t.replace('"127.0.0.1:{{ image_registry_port }}:5000"', '"{{ image_registry_port }}:5000"'), "publishes ports"),
        ("loopback line commented out, all interfaces added", "registry_compose", lambda t: t.replace('      - "127.0.0.1:{{ image_registry_port }}:5000"', '      # - "127.0.0.1:{{ image_registry_port }}:5000"\n      - "{{ image_registry_port }}:5000"'), "publishes ports"),
        ("second mapping beside the loopback one", "registry_compose", lambda t: t.replace('      - "127.0.0.1:{{ image_registry_port }}:5000"\n', '      - "127.0.0.1:{{ image_registry_port }}:5000"\n      - "5001:5000"\n'), "publishes ports"),
        ("port fixed instead of following the variable", "registry_compose", lambda t: t.replace('127.0.0.1:{{ image_registry_port }}:5000', '127.0.0.1:5000:5000'), "publishes ports"),
        ("host network", "registry_compose", lambda t: t.replace("    restart: unless-stopped\n", "    restart: unless-stopped\n    network_mode: host\n"), "network_mode host"),
    ])

    # inventory invariants
    run("example inventory groups", check_inventory, f, [
        ("router in tailscale_nodes", "inventory", lambda t: t.replace("tailscale_nodes:\n      hosts: {}", "tailscale_nodes:\n      hosts:\n        tailscale-router: {}"), "tailscale_nodes"),
        ("host in autoupdate and no_autoupdate", "inventory", lambda t: t.replace("no_autoupdate:\n      hosts: {}", "no_autoupdate:\n      hosts:\n        pi-01: {}"), "both autoupdate and no_autoupdate"),
        ("desk appliance also auto-patched", "inventory", lambda t: t.replace("      hosts: {}\n\n    autoupdate:", "      hosts:\n        server-01: {}\n\n    autoupdate:"), "desk_appliances patched"),
        ("unmonitored host in wazuh_agents", "inventory", lambda t: t.replace("        server-01: {}\n        workstation-01: {}\n\n    desk", "        server-01: {}\n        workstation-01: {}\n        ghost-01: {}\n\n    desk"), "not monitored"),
        ("two central hosts", "inventory", lambda t: t.replace("            monitor-lxc: {}\n\n    # The PostgreSQL", "            monitor-lxc: {}\n            pi-01: {}\n\n    # The PostgreSQL"), "exactly one host"),
        ("host without monitor_role", "inventory", lambda t: t.replace("                  monitor_role: server\n", "", 1), "no monitor_role"),
    ])
    run("playbook host patterns", check_playbook_hosts, f, [
        ("a group that does not exist", "inventory", lambda t: t.replace("    wazuh_agents:\n", "    wazuh_agentz:\n", 1), "is not a group"),
    ])
    run("rules-availability names every monitored host", check_availability, f, [
        ("loop over the wrong group", "availability", lambda t: t.replace("(groups['monitored'] | sort)", "(groups['monitored'] | sort)[:-1]"), "floors"),
        ("a lent host counts as down", "availability", lambda t: t.replace("gpu_lease_live", "gpu_lease_dead"), "does not follow the leases"),
        ("two hosts, one label", "availability", lambda t: t.replace("hostvars[h].monitor_hostname | default(h)", "'same'"), "floors"),
    ])
    run("templates read only defined variables", check_template_vars, f, [
        ("an undefined read", "roles", lambda r: {**r, "wazuh_agent": {**r["wazuh_agent"], "templates": {
            **r["wazuh_agent"]["templates"], "ossec.conf.j2": r["wazuh_agent"]["templates"]["ossec.conf.j2"] + "{{ wazuh_nonexistent_var }}"}}}, "wazuh_nonexistent_var"),
        ("a name another playbook sets, read unguarded", "roles", lambda r: {**r, "wazuh_agent": {**r["wazuh_agent"], "templates": {
            **r["wazuh_agent"]["templates"], "ossec.conf.j2": r["wazuh_agent"]["templates"]["ossec.conf.j2"] + "{{ onboard_ingest_ca_tmp }}"}}}, "onboard_ingest_ca_tmp"),
    ])
    run("fact readers in fact-free plays run setup", check_fact_free, f, [
        ("gpu_exporter stops running setup", "role_text", lambda r: {**r, "gpu_exporter": r["gpu_exporter"].replace("ansible.builtin.setup", "ansible.builtin.ping")}, "never runs setup"),
        ("a fact-free play's role starts reading a fact", "role_text", lambda r: {**r, "update_metrics": r["update_metrics"] + "\n{{ ansible_distribution }}"}, "never runs setup"),
    ])
    run("no two listeners share a port", check_ports, f, [
        ("alloy collides with snmp_exporter", "role_defaults", lambda d: {**d, "alloy_collector": d["alloy_collector"].replace("alloy_listen_addr: 127.0.0.1:12345", "alloy_listen_addr: 127.0.0.1:9116")}, "9116"),
        ("registry on Prometheus' port", "role_defaults", lambda d: {**d, "image_registry": d["image_registry"].replace("image_registry_port: 5000", "image_registry_port: 9091")}, "9091"),
        ("central group_vars move alloy onto the network_history port", "central_vars", lambda t: t + "\nalloy_listen_addr: 127.0.0.1:9091\n", "9091"),
    ])

    if errors:
        print("FAIL")
        for e in errors:
            print(" -", e)
        sys.exit(1)
    print("ok: fixed-bugs-properties-test")


main()
