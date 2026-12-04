#!/usr/bin/env python3
"""Property and exhaustive checks for bugs fixed in the ansible module, plus
invariants the module relies on but never stated.

Needs python3 with jinja2 and pyyaml; run from anywhere:

    python3 -I ansible/tests/fixed-bugs-properties-test.py

Input spaces here are finite (every playbook, every role template, every
example-inventory host, every alert rule file, every value of a small domain),
so each check is an enumeration over the whole set, not a sample.

Every property is a function `checker(files) -> [error, ...]` over a dict of
file texts. The test runs it on the real files (expecting no errors) and on
mutated copies (expecting errors), so a checker that stops detecting its bug
fails here, without editing the repository.

Bugs (fix commit or PR) and the property each one violated:
  * #26 onboard.yml validated the private ingest certificate against the
    system trust store: EVERY uri task that talks to the ingest URL passes the
    homelab CA as ca_path, staged before it and removed after it.
  * #46 rootcheck on LXC guests: wazuh_rootcheck_enabled maps every value of
    its domain (bools, "true"/"false" in any case from -e) to one tag, and the
    default is "on" exactly when the guest is not an LXC; the play that
    installs the agent gathers the fact the default reads.
  * #11 upgrade-redis.yml copied the AOF directory while Redis rewrote it:
    the copy runs only with Redis stopped, and a failed copy removes the
    partial backup, starts Redis again and fails the play.
  * #23 alert annotations are expanded as Go templates, so a literal
    `docker inspect --format '{{...}}'` failed on every evaluation; and a
    rule file that was deployed but not listed in the role was deleted by the
    next run: every annotation action is a Grafana variable, and every
    committed alerting file is installed by grafana_alerting.
  * #39 Docker log lines older than Loki's accepted age were rejected:
    alloy_loki_max_entry_age is inside Loki's 168h reject_old_samples_max_age.
  * #10 (registry 3.x reads /etc/distribution/config.yml, 2.x reads
    /etc/docker/registry/config.yml): the mounted config path matches the
    image major version.
  * #9/#10 fleet policy: desk appliances are never auto-patched by the fleet
    roles, and the tailnet router is never in tailscale_nodes.

Invariants (stated nowhere before this file):
  * every playbook `hosts:` names a group the example inventory defines
  * overlay groups only hold monitored hosts; autoupdate and no_autoupdate do
    not overlap; one central host; every monitored host has one platform leaf
    and a monitor_role once group_vars are applied
  * rules-availability.yaml names every monitored host exactly once
  * every variable a role template reads is defined by role defaults or vars,
    inventory vars, a set_fact/register, or is a documented exception
  * a role that reads gathered facts, used by a fact-free play, runs setup
  * no two listeners the role defaults and central group_vars configure share
    a port
"""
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


def run(name, checker, files, mutations):
    """checker(files) must be clean on the real files and dirty on every
    mutation. A mutation is (label, file key, function text -> text)."""
    real = checker(files)
    for e in real:
        fail("%s: %s" % (name, e))
    if real:
        return  # mutations only mean something on a clean baseline
    for label, key, fn in mutations:
        m = dict(files)
        m[key] = fn(files[key])
        if m[key] == files[key]:
            fail("%s: mutation %r changed nothing (the mutation is a no-op)" % (name, label))
            continue
        if not checker(m):
            fail("%s: mutation %r was NOT caught" % (name, label))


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
    inv = yaml.safe_load(text)["all"]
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
    return yaml.safe_load(f.read_text()) or {} if f.exists() else {}


def host_vars(h):
    f = ANSIBLE / "inventory" / "host_vars" / (h + ".yml")
    return yaml.safe_load(f.read_text()) or {} if f.exists() else {}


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
    doc = yaml.safe_load(text)
    rules = {r["uid"]: r for g in doc["groups"] for r in g["rules"]}
    expr = next(d for d in rules["fleet-host-down"]["data"] if d["refId"] == "A")["model"]["expr"]
    labels = re.findall(r'label_replace\(vector\(0\), "host", "([^"]+)"', expr)
    want = sorted(hostvars[h]["monitor_hostname"] for h in mon)
    if sorted(labels) != want:
        errs.append("fleet-host-down floors %s != monitored host labels %s" % (sorted(labels), want))
    if len(set(want)) != len(want):
        errs.append("two monitored hosts share a monitor_hostname: %s" % want)
    return errs


# --------------------------------------------------------------------------
# #26  private ingest CA in every ingest reachability check
# --------------------------------------------------------------------------
def check_ingest_ca(files):
    errs = []
    for pb, text in files["playbooks"].items():
        for play in yaml.safe_load(text):
            tasks = list(play_tasks(play))
            for i, t in enumerate(tasks):
                uri = module(t, "uri")
                if not uri or not re.search(r"prometheus_remote_write_url|loki_write_url", str(uri.get("url", ""))):
                    continue
                where = "%s: task %r" % (pb, t.get("name"))
                ca = str(uri.get("ca_path", ""))
                if "collector_ingest_ca_file" not in ca or "omit" not in ca:
                    errs.append(where + " does not pass ca_path (set from collector_ingest_ca_file, else omit)")
                    continue
                var = re.match(r"\{\{\s*(\w+)", ca).group(1)
                path = (play.get("vars") or {}).get(var)
                staged = [x for x in tasks[:i] if module(x, "copy") and
                          str(module(x, "copy").get("dest", "")) == "{{ %s }}" % var]
                removed = [x for x in tasks[i + 1:] if module(x, "file") and
                           module(x, "file").get("state") == "absent" and
                           str(module(x, "file").get("path", "")) == "{{ %s }}" % var]
                if not path:
                    errs.append(where + ": ca_path variable %s is not defined in the play vars" % var)
                if not staged:
                    errs.append(where + ": no earlier copy stages the CA at %s" % var)
                elif "collector_ingest_ca_file" not in str(module(staged[-1], "copy").get("src", "")):
                    errs.append(where + ": the staged CA does not come from collector_ingest_ca_file")
                if not removed:
                    errs.append(where + ": no later file/absent task removes %s" % var)
                for x in staged + removed:
                    if x.get("changed_when") is not False:
                        errs.append(where + ": staging/removal task %r can report a change (breaks changed=0)"
                                    % x.get("name"))
    if not any("uri" in t or "ansible.builtin.uri" in t
               for t in [t for text in files["playbooks"].values() for p in yaml.safe_load(text)
                         for t in play_tasks(p)]):
        errs.append("found no uri task at all: the checker is looking in the wrong place")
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
    defaults = yaml.safe_load(files["wazuh_defaults"])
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


def check_rootcheck_fact_gathered(files):
    """The default reads ansible_virtualization_type: a play that installs the
    role with gather_facts false would leave it undefined and silently turn
    rootcheck back on in every LXC."""
    errs = []
    for pb, text in files["playbooks"].items():
        for play in yaml.safe_load(text):
            roles = [r if isinstance(r, str) else r.get("role") for r in play.get("roles", [])]
            if "wazuh_agent" in roles and play.get("gather_facts", True) is False:
                errs.append("%s: play %r uses wazuh_agent with gather_facts: false" % (pb, play.get("name")))
    if not any("wazuh_agent" in t for t in files["playbooks"].values()):
        errs.append("no playbook installs wazuh_agent")
    return errs


# --------------------------------------------------------------------------
# #11  Redis AOF copied only while Redis is stopped
# --------------------------------------------------------------------------
def check_redis(files):
    errs = []
    play = yaml.safe_load(files["upgrade-redis"])[0]
    tasks = play["tasks"]
    copies = [(i, t) for i, t in enumerate(tasks) if "block" in t and
              any("cp -a" in str((module(x, "command") or {}).get("cmd", "")) for x in t["block"])]
    if len(copies) != 1:
        return ["want exactly one block that copies the Redis data, found %d" % len(copies)]
    idx, blk = copies[0]
    body = blk["block"]
    cp_pos = next(i for i, x in enumerate(body) if "cp -a" in str((module(x, "command") or {}).get("cmd", "")))
    stops = [i for i, x in enumerate(body) if "docker stop redis" in str((module(x, "command") or {}).get("_raw_params", ""))]
    if not stops or min(stops) > cp_pos:
        errs.append("the copy is not preceded by `docker stop redis` inside the same block")
    cp = module(body[cp_pos], "command")
    dest = cp["cmd"].split()[-1]
    if cp.get("creates") != dest:
        errs.append("the copy's creates: does not guard %s" % dest)
    if "exists" not in str(blk.get("when", "")):
        errs.append("the backup block is not skipped when the backup already exists")
    rescue = blk.get("rescue") or []
    if not any((module(x, "file") or {}).get("path") == dest and (module(x, "file") or {}).get("state") == "absent"
               for x in rescue):
        errs.append("rescue does not remove the partial backup %s" % dest)
    if not any("docker start redis" in str((module(x, "command") or {}).get("_raw_params", "")) for x in rescue):
        errs.append("rescue does not start Redis again")
    if not any(module(x, "fail") for x in rescue):
        errs.append("rescue does not fail the play")
    # Nothing that changes the image may run before the backup block.
    for t in tasks[:idx]:
        if module(t, "replace"):
            errs.append("task %r changes the image before the backup" % t.get("name"))
    after = [t for t in tasks[idx + 1:] if "up -d" in str((module(t, "command") or {}).get("_raw_params", ""))]
    if not after:
        errs.append("no `up -d` after the backup block brings Redis back")
    return errs


# --------------------------------------------------------------------------
# #23  alert annotations are Go templates; every alerting file is installed
# --------------------------------------------------------------------------
ACTION_OK = re.compile(r'(?:\$(?:labels|values|value)(?:\.\w+)*|printf|"[^"]*"|\||humanize\w*|\s)+')
# Known counterexample, reported and not fixed here (see the test header): the
# runbook for fleet-container-unhealthy carries `{{json .State.Health}}`.
KNOWN_BAD_ANNOTATIONS = {("fleet-container-unhealthy", "runbook")}


def bad_annotations(files):
    bad = set()
    for name, text in files["rules"].items():
        for grp in yaml.safe_load(text).get("groups", []):
            for rule in grp.get("rules", []):
                for k, v in (rule.get("annotations") or {}).items():
                    for action in re.findall(r"\{\{(.*?)\}\}", str(v), re.S):
                        if not ACTION_OK.fullmatch(action.strip()) or "$" not in action:
                            bad.add((rule["uid"], k))
    return bad


def check_annotations(files):
    bad = bad_annotations(files)
    errs = ["rule %s annotation %s holds a template action Grafana cannot expand" % b
            for b in sorted(bad - KNOWN_BAD_ANNOTATIONS)]
    errs += ["%s %s is fixed: remove it from KNOWN_BAD_ANNOTATIONS" % b for b in sorted(KNOWN_BAD_ANNOTATIONS - bad)]
    return errs


def check_alerting_installed(files):
    errs = []
    listed = set(yaml.safe_load(files["grafana_defaults"])["grafana_alerting_static_files"])
    committed = set(files["alerting_dir_names"])
    for f in sorted(committed - listed):
        errs.append("%s is committed but not in grafana_alerting_static_files, so a deploy deletes it" % f)
    for f in sorted(listed - committed):
        errs.append("%s is listed in grafana_alerting_static_files but not committed" % f)
    return errs


# --------------------------------------------------------------------------
# #39  Alloy drops Docker log lines Loki would reject
# --------------------------------------------------------------------------
LOKI_REJECT_OLD_HOURS = 168  # Loki's default reject_old_samples_max_age; monitoring/loki sets no override


def hours(s):
    m = re.fullmatch(r"(\d+)(h|m|d|w)", str(s))
    return int(m.group(1)) * {"m": 1 / 60, "h": 1, "d": 24, "w": 168}[m.group(2)] if m else None


def check_loki_age(files):
    errs = []
    if "reject_old_samples" in files["loki"]:
        errs.append("monitoring/loki now sets reject_old_samples*: update LOKI_REJECT_OLD_HOURS here")
    age = yaml.safe_load(files["alloy_defaults"])["alloy_loki_max_entry_age"]
    h = hours(age)
    if h is None or not 0 < h < LOKI_REJECT_OLD_HOURS:
        errs.append("alloy_loki_max_entry_age=%r is not inside Loki's %dh limit" % (age, LOKI_REJECT_OLD_HOURS))
    return errs


# --------------------------------------------------------------------------
# #10  registry config path follows the image major version
# --------------------------------------------------------------------------
def check_registry(files):
    errs = []
    image = yaml.safe_load(files["registry_defaults"])["image_registry_image"]
    cfg = yaml.safe_load(files["registry_vars"])["image_registry_container_config"]
    m = re.fullmatch(r"registry:(\d+)\.\d+\.\d+", image)
    if not m:
        return ["image_registry_image %r is not pinned to registry:<major>.<minor>.<patch>" % image]
    want = "/etc/distribution/config.yml" if int(m.group(1)) >= 3 else "/etc/docker/registry/config.yml"
    if cfg != want:
        errs.append("image %s reads %s, but the role mounts the config at %s" % (image, want, cfg))
    if not re.search(r'"127\.0\.0\.1:\{\{ image_registry_port \}\}:5000"', files["registry_compose"]):
        errs.append("the registry port is not bound to loopback")
    return errs


# --------------------------------------------------------------------------
# invariant: templates read only defined variables
# --------------------------------------------------------------------------
MAGIC = {"inventory_hostname", "hostvars", "groups", "group_names", "ansible_facts", "play_hosts", "playbook_dir",
         "role_path", "omit", "lookup", "query", "ansible_managed", "item", "loop", "lookup"}
# Reads that are guarded where they are used; each needs the reason it is safe.
UNDEFINED_OK = {
    ("alloy_collector", "gpu_exporter_available"): "set by the gpu_exporter role, which collectors.yml and onboard.yml run first; read with default(false)",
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
        d = yaml.safe_load(text)
        if isinstance(d, dict):
            inv_vars |= set(d.get("all", {}).get("vars", {})) if "all" in d else set(d)
    pb_names = set()
    for text in files["playbooks"].values():
        names_in_tasks(yaml.safe_load(text), pb_names)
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
            defined |= set(yaml.safe_load(text) or {})
        for text in parts["tasks"]:
            names_in_tasks(yaml.safe_load(text), defined)
        for rel, text in parts["templates"].items():
            try:
                tree = e.parse(text)
            except jinja2.TemplateSyntaxError as ex:
                errs.append("%s/%s does not parse: %s" % (role, rel, ex))
                continue
            for name in jinja2.meta.find_undeclared_variables(tree):
                if name in MAGIC or name.startswith("ansible_"):
                    continue
                if name in defined or name in inv_vars or name in pb_names:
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
        for play in yaml.safe_load(text):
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
        for play in yaml.safe_load(text):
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
        for k, v in (yaml.safe_load(text) or {}).items():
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
    central = yaml.safe_load(files["central_vars"])
    for k in ("prometheus_remote_write_url", "loki_write_url"):
        found["central.%s" % k] = int(re.search(r":(\d+)/", central[k]).group(1))
    found["central.alloy_syslog_listener_port"] = int(central["alloy_syslog_listener_port"])
    found["grafana_alerting.grafana_api_url"] = int(re.search(r":(\d+)$", yaml.safe_load(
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
    alerting = REPO / "monitoring" / "grafana" / "provisioning" / "alerting"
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
        "rules": {p.name: read(p) for p in sorted(alerting.glob("rules-*.yaml"))},
        "alerting_dir_names": [p.name for p in sorted(alerting.glob("*.yaml"))],
        "grafana_defaults": read(ANSIBLE / "roles/grafana_alerting/defaults/main.yml"),
        "alloy_defaults": read(ANSIBLE / "roles/alloy_collector/defaults/main.yml"),
        "loki": read(REPO / "monitoring/loki/loki-config.yml"),
        "registry_defaults": read(ANSIBLE / "roles/image_registry/defaults/main.yml"),
        "registry_vars": read(ANSIBLE / "roles/image_registry/vars/main.yml"),
        "registry_compose": read(ANSIBLE / "roles/image_registry/templates/compose.yml.j2"),
        "roles": roles,
        "role_text": role_text,
        "role_defaults": role_defaults,
        "central_vars": read(ANSIBLE / "inventory/group_vars/central/main.yml"),
    }


def main():
    f = collect()

    def run_pb(name, checker, pb, mutations):
        real = checker(f)
        for e in real:
            fail("%s: %s" % (name, e))
        if real:
            return
        for label, fn in mutations:
            m = dict(f)
            m["playbooks"] = dict(f["playbooks"])
            m["playbooks"][pb] = fn(f["playbooks"][pb])
            if m["playbooks"][pb] == f["playbooks"][pb]:
                fail("%s: mutation %r changed nothing" % (name, label))
            elif not checker(m):
                fail("%s: mutation %r was NOT caught" % (name, label))

    # #26
    run_pb("onboard ingest check uses the homelab CA", check_ingest_ca, "onboard.yml", [
        ("no ca_path", lambda t: re.sub(r"\n\s*ca_path: .*", "", t)),
        ("CA never staged", lambda t: drop_task(t, "Stage the private ingest CA for the reachability check")),
        ("staged CA never removed", lambda t: drop_task(t, "Remove the staged ingest CA")),
        ("staging reports changed", lambda t: t.replace("      changed_when: false\n      when: collector_ingest_ca_file | trim | length > 0\n\n    # THE check", "      when: collector_ingest_ca_file | trim | length > 0\n\n    # THE check", 1)),
        ("ca_path from the wrong variable", lambda t: t.replace("ca_path: \"{{ onboard_ingest_ca_tmp if collector_ingest_ca_file", "ca_path: \"{{ onboard_ingest_ca_tmp if monitoring_domain", 1)),
    ])
    for e in ingest_ca_matrix():
        fail("collector_ingest_ca_file matrix: " + e)

    # #46
    run("wazuh_rootcheck_enabled", check_rootcheck, f, [
        ("template inverts the flag", "ossec", lambda t: t.replace("'no' if", "'yes' if").replace("else 'yes'", "else 'no'")),
        ("string 'false' counts as true", "ossec", lambda t: t.replace("(wazuh_rootcheck_enabled | string | lower) == 'true'", "wazuh_rootcheck_enabled")),
        ("default ignores LXC", "wazuh_defaults", lambda t: t.replace("!= 'lxc'", "!= 'kvm'")),
        ("default breaks without the fact", "wazuh_defaults", lambda t: t.replace("(ansible_virtualization_type | default(''))", "ansible_virtualization_type")),
    ])
    run_pb("rootcheck default needs the virtualization fact", check_rootcheck_fact_gathered, "wazuh-agents.yml", [
        ("play is fact-free", lambda t: t.replace("  hosts: wazuh_agents\n", "  hosts: wazuh_agents\n  gather_facts: false\n", 1)),
    ])

    # #11
    run("upgrade-redis backs up with Redis stopped", check_redis, f, [
        ("no stop before the copy", "upgrade-redis", lambda t: drop_task(t, "Stop Redis so the AOF cannot be rewritten during the copy")),
        ("no partial-backup cleanup", "upgrade-redis", lambda t: drop_task(t, "Remove the partial backup")),
        ("no Redis restart on failure", "upgrade-redis", lambda t: drop_task(t, "Start Redis again after the failed backup")),
        ("failure does not fail the play", "upgrade-redis", lambda t: drop_task(t, "Stop before the image change")),
        ("copy not guarded by creates", "upgrade-redis", lambda t: t.replace("            creates: /root/redis-pre8-backup\n", "")),
        ("backup always re-run", "upgrade-redis", lambda t: t.replace("      when: not memory_redis_backup.stat.exists\n", "")),
    ])

    # #23
    inj = lambda t: t.replace('runbook: "docker stats --no-stream <name>; raise the limit or fix the leak"',
                              "runbook: \"docker inspect --format '{{.HostConfig.Memory}}' <name>\"")
    # annotations: mutate one rules file inside the dict
    base_rules = f["rules"]
    for e in check_annotations(f):
        fail("alert annotations are expandable Go templates: " + e)
    m = dict(f)
    m["rules"] = dict(base_rules)
    m["rules"]["rules-containers.yaml"] = inj(base_rules["rules-containers.yaml"])
    if m["rules"]["rules-containers.yaml"] == base_rules["rules-containers.yaml"]:
        fail("annotation mutation changed nothing")
    elif not check_annotations(m):
        fail("annotations: re-introducing {{.HostConfig.Memory}} was NOT caught")
    m["rules"]["rules-containers.yaml"] = base_rules["rules-containers.yaml"].replace(
        "{{json .State.Health}}", "docker inspect <name>")
    if not any("is fixed" in e for e in check_annotations(m)):
        fail("annotations: a fixed known violation is not reported as stale")
    run("every committed alerting file is installed", check_alerting_installed, dict(f, alerting_dir_names=f["alerting_dir_names"]), [
        ("rules-backup.yaml unlisted", "grafana_defaults", lambda t: t.replace("  - rules-backup.yaml\n", "")),
        ("a listed file is not committed", "grafana_defaults", lambda t: t + "  - rules-ghost.yaml\n"),
    ])

    # #39
    run("Alloy log age inside Loki's accepted age", check_loki_age, f, [
        ("age beyond Loki's limit", "alloy_defaults", lambda t: t.replace("alloy_loki_max_entry_age: 160h", "alloy_loki_max_entry_age: 200h")),
        ("age at exactly the limit", "alloy_defaults", lambda t: t.replace("alloy_loki_max_entry_age: 160h", "alloy_loki_max_entry_age: 168h")),
        ("Loki grows an override", "loki", lambda t: t + "\nlimits_config:\n  reject_old_samples_max_age: 24h\n"),
    ])

    # #10
    run("registry config path matches the image major", check_registry, f, [
        ("2.x path with a 3.x image", "registry_vars", lambda t: t.replace("/etc/distribution/config.yml", "/etc/docker/registry/config.yml")),
        ("image back to 2.x only", "registry_defaults", lambda t: t.replace("registry:3.1.2", "registry:2.8.3")),
        ("registry published on all interfaces", "registry_compose", lambda t: t.replace('"127.0.0.1:{{ image_registry_port }}:5000"', '"{{ image_registry_port }}:5000"')),
    ])

    # inventory invariants
    run("example inventory groups", check_inventory, f, [
        ("router in tailscale_nodes", "inventory", lambda t: t.replace("tailscale_nodes:\n      hosts: {}", "tailscale_nodes:\n      hosts:\n        tailscale-router: {}")),
        ("host in autoupdate and no_autoupdate", "inventory", lambda t: t.replace("no_autoupdate:\n      hosts: {}", "no_autoupdate:\n      hosts:\n        pi-01: {}")),
        ("desk appliance also auto-patched", "inventory", lambda t: t.replace("      hosts: {}\n\n    autoupdate:", "      hosts:\n        server-01: {}\n\n    autoupdate:")),
        ("unmonitored host in wazuh_agents", "inventory", lambda t: t.replace("        server-01: {}\n        workstation-01: {}\n\n    desk", "        server-01: {}\n        workstation-01: {}\n        ghost-01: {}\n\n    desk")),
        ("two central hosts", "inventory", lambda t: t.replace("            monitor-lxc: {}\n\n    # The PostgreSQL", "            monitor-lxc: {}\n            pi-01: {}\n\n    # The PostgreSQL")),
        ("host without monitor_role", "inventory", lambda t: t.replace("                  monitor_role: server\n", "", 1)),
    ])
    run("playbook host patterns", check_playbook_hosts, f, [
        ("a group that does not exist", "inventory", lambda t: t.replace("    wazuh_agents:\n", "    wazuh_agentz:\n", 1)),
    ])
    run("rules-availability names every monitored host", check_availability, f, [
        ("loop over the wrong group", "availability", lambda t: t.replace("(groups['monitored'] | sort)", "(groups['monitored'] | sort)[:-1]")),
        ("two hosts, one label", "availability", lambda t: t.replace("hostvars[h].monitor_hostname | default(h)", "'same'")),
    ])
    run("templates read only defined variables", check_template_vars, f, [
        ("an undefined read", "roles", lambda r: {**r, "wazuh_agent": {**r["wazuh_agent"], "templates": {
            **r["wazuh_agent"]["templates"], "ossec.conf.j2": r["wazuh_agent"]["templates"]["ossec.conf.j2"] + "{{ wazuh_nonexistent_var }}"}}}),
    ])
    run("fact readers in fact-free plays run setup", check_fact_free, f, [
        ("gpu_exporter stops running setup", "role_text", lambda r: {**r, "gpu_exporter": r["gpu_exporter"].replace("ansible.builtin.setup", "ansible.builtin.ping")}),
        ("a fact-free play's role starts reading a fact", "role_text", lambda r: {**r, "update_metrics": r["update_metrics"] + "\n{{ ansible_distribution }}"}),
    ])
    run("no two listeners share a port", check_ports, f, [
        ("alloy collides with snmp_exporter", "role_defaults", lambda d: {**d, "alloy_collector": d["alloy_collector"].replace("alloy_listen_addr: 127.0.0.1:12345", "alloy_listen_addr: 127.0.0.1:9116")}),
        ("registry on Prometheus' port", "role_defaults", lambda d: {**d, "image_registry": d["image_registry"].replace("image_registry_port: 5000", "image_registry_port: 9091")}),
    ])

    if errors:
        print("FAIL")
        for e in errors:
            print(" -", e)
        sys.exit(1)
    print("ok: fixed-bugs-properties-test")


main()
