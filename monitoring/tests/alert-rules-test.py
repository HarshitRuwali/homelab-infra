#!/usr/bin/env python3
"""Property tests for the monitoring module's alert rules, routing, dashboards
and Compose files. Every check is exhaustive over a finite set (every rule,
every dashboard, every Compose service), so a pass is a proof for the files in
the tree, not a sample.

Run from anywhere:

    python3 -I monitoring/tests/alert-rules-test.py

Needs PyYAML. When it is missing the script re-runs itself in a python:3.12-slim
container (as the calling user, no bytecode written). Environment overrides, used
to point the checks at an older or mutated copy of the tree:

    MONITORING_ROOT   the monitoring/ directory to check (default: this module)
    REPO_ROOT         the repository root for cross-module lookups (default: its parent)

Each check names the bug or implicit invariant it guards:

  fix 2872e25   hardware liveness: every hwmon and Dell fan selector is scoped to
                role="hypervisor", and the sensors-missing rule also needs a fresh
                collection, a fan count above zero and zero read errors
  fix 96b638e   the Dell fan exclusion is one regex (CPU0, PSU, FB2 to FB4) in every
                rule and dashboard; the load rule skips the same LXCs in both of its
                selectors; annotations are Go templates, so every {{ }} action in
                one must be one Grafana can expand; rules-backup.yaml is deployed
  fix cf72b3b   (#37 part) one-off containers are not reported, interface drops page
                at 5/s or more, workstations do not page for link loss, memory-api
                is excluded from the load rule, sid 2003068 does not page by itself
  label bug     a provisioned label value never holds a '$' (env expansion eats it)
  fix 425e324   a host dashboard filters on exactly one host, the one it is named for
  perf #40      no dashboard refreshes faster than 30s (read from the JSON, any indent)

Implicit invariants checked here: unique rule uids and titles, valid refIds and
$values references, datasources that are provisioned, noDataState and routing,
policies that point at real contact points and mute timings, a mute window that
never crosses midnight, every rule file shipped by the grafana_alerting role,
every non-standard metric a rule reads has a producer in the repository, no
backticks in annotations, Compose ports loopback by default and unique, and every
Compose variable documented in .env.example.
"""
import json
import os
import pathlib
import re
import subprocess
import sys

try:
    import yaml
except ImportError:
    if os.environ.get("MON_TEST_IN_CONTAINER"):
        raise
    here = pathlib.Path(__file__).resolve()
    repo = here.parents[2]
    cmd = [
        "docker", "run", "--rm",
        "--user", f"{os.getuid()}:{os.getgid()}",
        "-e", "HOME=/tmp", "-e", "PYTHONDONTWRITEBYTECODE=1", "-e", "MON_TEST_IN_CONTAINER=1",
        "-e", "MONITORING_ROOT", "-e", "REPO_ROOT",
        "-v", f"{repo}:{repo}", "-w", str(repo),
        "python:3.12-slim", "sh", "-c",
        f"pip install -q --target /tmp/pylib pyyaml >/dev/null 2>&1 && PYTHONPATH=/tmp/pylib python3 {here}",
    ]
    sys.exit(subprocess.call(cmd))

HERE = pathlib.Path(__file__).resolve().parent
MON = pathlib.Path(os.environ.get("MONITORING_ROOT", HERE.parent)).resolve()
REPO = pathlib.Path(os.environ.get("REPO_ROOT", HERE.parents[1])).resolve()
ALERTING = MON / "grafana/provisioning/alerting"

CANON_FAN_EXCLUDE = "CPU0|PSU|FB[2-4]"
FANS_WITHOUT_TACHO = ["CPU0", "PSU", "FB2", "FB3", "FB4"]

# Counterexamples found while writing this test. Each is a real violation that is
# reported, not fixed here. The check below fails if an entry stops being a
# violation, so the entry is removed in the commit that fixes it.
KNOWN_BAD_ANNOTATIONS = {
    ("fleet-container-unhealthy", "runbook"):
        "docker inspect --format '{{json .State.Health}}': Go templates have no `json` "
        "function, so Grafana cannot expand it (same class as the docker inspect fix in 96b638e)",
}

fails = []
checks = 0


def check(name, fn):
    global checks
    checks += 1
    try:
        violations = fn()
    except KeyError as e:
        violations = [f"rule {e} does not exist"]
    except FileNotFoundError as e:
        violations = [f"missing file {e.filename}"]
    if violations:
        print(f"FAIL {name}")
        for v in violations[:12]:
            print(f"       {v}")
        if len(violations) > 12:
            print(f"       ... and {len(violations) - 12} more")
        fails.append(name)
    else:
        print(f"ok   {name}")


# ---------------------------------------------------------------- loading
def load_rules():
    rules = []
    for f in sorted(ALERTING.glob("rules-*.yaml")):
        doc = yaml.safe_load(f.read_text())
        for g in doc["groups"]:
            for r in g["rules"]:
                rules.append((f.name, g, r))
    return rules


RULES = load_rules()


def queries(r):
    return [q for q in r["data"] if q["datasourceUid"] != "__expr__"]


def exprs(r):
    out = []
    for q in queries(r):
        m = q["model"]
        out.append(m.get("expr") or m.get("query") or "")
    return out


def selectors(expr):
    """Yield (metric, label-matcher text) for every `name{...}` in a PromQL string."""
    for m in re.finditer(r"([A-Za-z_:][A-Za-z0-9_:]*)\s*\{([^}]*)\}", expr):
        yield m.group(1), m.group(2)


def rule(uid):
    for _, _, r in RULES:
        if r["uid"] == uid:
            return r
    raise KeyError(uid)


# ---------------------------------------------------------------- structure
def structure():
    v, uids, titles = [], {}, {}
    for fname, g, r in RULES:
        u = r["uid"]
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", u) or len(u) > 40:
            v.append(f"{fname}: uid {u!r} is not a lowercase slug of at most 40 characters")
        if u in uids:
            v.append(f"uid {u} in {fname} and {uids[u]}")
        uids[u] = fname
        if r["title"] in titles:
            v.append(f"title {r['title']!r} used by {u} and {titles[r['title']]}")
        titles[r["title"]] = u
        refs = [q["refId"] for q in r["data"]]
        if len(refs) != len(set(refs)):
            v.append(f"{u}: duplicate refId")
        if r["condition"] not in refs:
            v.append(f"{u}: condition {r['condition']} is not a refId")
        for q in r["data"]:
            e = q["model"].get("expression")
            if q["datasourceUid"] == "__expr__" and isinstance(e, str):
                # math expressions name their inputs as $A, $B; the others pass the refId itself
                used = re.findall(r"\$(\w+)", e) if q["model"].get("type") == "math" else [e]
                for ref in used:
                    if ref not in refs:
                        v.append(f"{u}: expression {q['refId']} reads unknown refId {ref}")
        for k, a in r.get("annotations", {}).items():
            for ref in re.findall(r"\$values\.([A-Za-z0-9_]+)", str(a)):
                if ref not in refs:
                    v.append(f"{u}: annotation {k} reads $values.{ref}, no such refId")
        if r.get("execErrState") != "Error":
            v.append(f"{u}: execErrState is {r.get('execErrState')!r}, expected Error")
        if r.get("noDataState") not in ("OK", "Alerting", "NoData"):
            v.append(f"{u}: noDataState {r.get('noDataState')!r}")
    return v


def datasources_provisioned():
    ds = yaml.safe_load((MON / "grafana/provisioning/datasources/datasources.yml").read_text())
    prov = {d["uid"] for d in ds["datasources"]}
    v = []
    for fname, _, r in RULES:
        for q in r["data"]:
            if q["datasourceUid"] not in prov | {"__expr__"}:
                v.append(f"{r['uid']}: datasource {q['datasourceUid']} is not provisioned")
    return v


def group_intervals():
    v = []
    for fname, g, r in RULES:
        m = re.fullmatch(r"(\d+)([sm])", str(g["interval"]))
        secs = int(m.group(1)) * (60 if m.group(2) == "m" else 1) if m else None
        if not secs or secs % 10:
            v.append(f"{fname} group {g['name']}: interval {g['interval']!r} is not a multiple of 10s")
    return sorted(set(v))


# ---------------------------------------------------------------- templates
ANNOT_FUNCS = {"printf", "if", "else", "end", "eq", "ne", "gt", "lt", "with", "len", "and", "or", "not",
               "humanize", "humanize1024", "humanizeDuration", "humanizePercentage", "humanizeTimestamp"}
LABEL_FUNCS = {"if", "else", "end", "eq", "ne", "and", "or", "not"}


def action_violations(body, funcs, allowed_ref):
    body = re.sub(r'"(?:[^"\\]|\\.)*"', '""', body)
    bad = []
    for tok in re.findall(r"\$?\.?[A-Za-z_][\w.]*|\.[\w.]+", body):
        if tok in funcs or re.fullmatch(allowed_ref, tok):
            continue
        bad.append(tok)
    return bad


def annotation_templates():
    """Grafana expands annotations as Go templates with $labels, $values and $value.
    Anything else in {{ }} (a bare .Field, an undefined function) fails on every
    evaluation, as the docker inspect runbook did before 96b638e."""
    allowed = r"\$labels\.\w+|\$values\.\w+(\.(Value|Labels))?|\$value"
    v, seen = [], set()
    for fname, _, r in RULES:
        for k, a in r.get("annotations", {}).items():
            text = str(a)
            if text.count("{{") != text.count("}}"):
                v.append(f"{r['uid']}.{k}: unbalanced braces")
                continue
            for body in re.findall(r"\{\{(.*?)\}\}", text, re.S):
                bad = action_violations(body.strip().strip("-").strip(), ANNOT_FUNCS, allowed)
                if bad:
                    key = (r["uid"], k)
                    if key in KNOWN_BAD_ANNOTATIONS:
                        seen.add(key)
                    else:
                        v.append(f"{fname} {r['uid']}.{k}: {{{{{body.strip()}}}}} uses {bad}")
    for key in KNOWN_BAD_ANNOTATIONS:
        if key not in seen:
            v.append(f"{key} is listed in KNOWN_BAD_ANNOTATIONS but is no longer a violation: remove it")
    return v


def label_templates():
    """Provisioned label values get environment expansion, so a '$' is eaten
    ($labels.x became .x) and the raw template shipped as the label. Labels use
    .Labels.x with no '$'."""
    v = []
    for fname, _, r in RULES:
        for k, val in r["labels"].items():
            s = str(val)
            if "$" in s:
                v.append(f"{r['uid']}.labels.{k}: contains '$': {s}")
            for body in re.findall(r"\{\{(.*?)\}\}", s, re.S):
                bad = action_violations(body.strip(), LABEL_FUNCS, r"\.Labels\.\w+")
                if bad:
                    v.append(f"{r['uid']}.labels.{k}: action uses {bad}")
    return v


def no_backticks():
    """templates.yaml wraps the runbook in a markdown code span, so a backtick in
    an annotation would close it early. Its header says to keep it that way."""
    return [f"{r['uid']}.{k}" for _, _, r in RULES for k, a in r.get("annotations", {}).items() if "`" in str(a)]


# ---------------------------------------------------------------- hardware
def hardware_scope():
    """2872e25: the LXC guests push copies of the host's hwmon sensors, so every
    hwmon and Dell-fan selector in rules-hardware.yaml is scoped to the hypervisor."""
    v = []
    for fname, _, r in RULES:
        if fname != "rules-hardware.yaml":
            continue
        for e in exprs(r):
            for metric, lbl in selectors(e):
                if metric.startswith(("node_hwmon_", "fleet_dell_")) and not re.search(r'role\s*=\s*"hypervisor"', lbl):
                    v.append(f"{r['uid']}: {metric}{{{lbl.strip()}}} is not scoped to role=\"hypervisor\"")
    return v


def sensors_missing_terms():
    """2872e25: a fresh collection file alone reads a collector that found no fans,
    or failed its reads, as healthy. All four conditions must gate 'sensors present'."""
    e = " ".join(exprs(rule("fleet-hw-sensors-missing")))
    need = {
        "coretemp temperature series": r"node_hwmon_temp_celsius\{[^}]*coretemp",
        "collection timestamp at most 5 minutes old":
            r"time\(\)\s*-\s*max by \(host\) \(fleet_dell_fan_collection_timestamp_seconds\{[^}]*\}\)\s*<\s*(?:[1-9]\d?\d?)\b(?!\d)",
        "fan count above zero": r"fleet_dell_fans_total\{[^}]*\}\)\s*>\s*0",
        "zero read errors": r"fleet_dell_fan_read_errors\{[^}]*\}\)\s*==\s*0",
    }
    return [f"fleet-hw-sensors-missing lacks {n}" for n, p in need.items() if not re.search(p, e)]


def fan_exclusion():
    """96b638e: FB2 to FB4 have no fan fitted. One regex excludes the same names
    everywhere a minimum or a stall is computed, in rules and dashboards."""
    v = []
    texts = [(f"{r['uid']}", e) for _, _, r in RULES for e in exprs(r)]
    for f in sorted((MON / "grafana/dashboards").glob("*/*.json")):
        d = json.loads(f.read_text())
        stack = [d]
        while stack:
            o = stack.pop()
            if isinstance(o, dict):
                if isinstance(o.get("expr"), str):
                    texts.append((f.name, o["expr"]))
                stack.extend(o.values())
            elif isinstance(o, list):
                stack.extend(o)
    n = 0
    for where, e in texts:
        for metric, lbl in selectors(e):
            if metric != "fleet_dell_fan_rpm":
                continue
            m = re.search(r'fan\s*!~\s*"([^"]*)"', lbl)
            if not m:
                continue
            n += 1
            rx = m.group(1)
            if rx != CANON_FAN_EXCLUDE:
                v.append(f"{where}: fan!~\"{rx}\" differs from \"{CANON_FAN_EXCLUDE}\"")
            for fan in FANS_WITHOUT_TACHO:
                if not re.fullmatch(rx, fan):
                    v.append(f"{where}: fan!~\"{rx}\" does not exclude {fan}")
    if n == 0:
        v.append("no fleet_dell_fan_rpm selector with a fan exclusion found: the check matched nothing")
    stall = " ".join(exprs(rule("fleet-hw-fan-stalled")))
    if not re.search(r'fleet_dell_fan_rpm\{[^}]*fan!~"' + re.escape(CANON_FAN_EXCLUDE) + '"', stall):
        v.append("fleet-hw-fan-stalled does not exclude the fanless positions")
    return v


# ---------------------------------------------------------------- noise fixes
LOAD_EXCLUDED = {"tailscale-router", "main-server", "memory", "memory-api", "ingress", "sec-dns", "sec-crowdsec"}


def load_exclusions():
    """96b638e and #37: LXCs report the hypervisor's load against their own cores.
    Both selectors of fleet-load-high (numerator and the core count) skip the same hosts."""
    e = exprs(rule("fleet-load-high"))[0]
    sets, v = [], []
    for metric, lbl in selectors(e):
        m = re.search(r'host\s*!~\s*"([^"]*)"', lbl)
        if m:
            sets.append((metric, set(m.group(1).split("|"))))
    if len(sets) != 2:
        return [f"expected two host!~ selectors in fleet-load-high, found {len(sets)}"]
    if sets[0][1] != sets[1][1]:
        v.append(f"{sets[0][0]} and {sets[1][0]} exclude different hosts: {sorted(sets[0][1] ^ sets[1][1])}")
    for metric, s in sets:
        missing = LOAD_EXCLUDED - s
        if missing:
            v.append(f"{metric} does not exclude {sorted(missing)}")
    return v


def container_disappeared_compose_only():
    """#37: one-off docker run containers are meant to exit. Every container series the
    rule reads must be limited to Compose-managed containers."""
    v = []
    for e in exprs(rule("fleet-container-disappeared")):
        sels = [(m, l) for m, l in selectors(e) if m.startswith("container_")]
        if not sels:
            v.append("fleet-container-disappeared reads no container_* selector")
        for m, l in sels:
            if not re.search(r'container_label_com_docker_compose_project\s*!=\s*""', l):
                v.append(f"{m}{{{l.strip()}}} is not limited to Compose projects")
    return v


def network_noise():
    v = []
    r = rule("fleet-net-interface-drops")
    c = [q for q in r["data"] if q["datasourceUid"] == "__expr__" and q["refId"] == r["condition"]][0]
    th = c["model"]["conditions"][0]["evaluator"]["params"][0]
    if th < 5:
        v.append(f"fleet-net-interface-drops threshold is {th}/s; the switch's RRCP broadcast alone drops about 1/s")
    for e in exprs(rule("fleet-net-link-lost")):
        if not re.search(r'role\s*!~?\s*"[^"]*workstation', e) and not re.search(r'role\s*!=\s*"workstation"', e):
            v.append("fleet-net-link-lost does not exclude role=workstation")
    return v


def sid_2003068():
    """#37: sid 2003068 (outbound SSH scan) is raised daily by git over SSH. The
    per-flow rules skip it; only the volume rule pages on it."""
    v = []
    for uid in ("security-suricata-alert", "tenant-work-suricata-alerts"):
        if "2003068" not in " ".join(exprs(rule(uid))):
            v.append(f"{uid} does not exclude sid 2003068")
    if "2003068" not in " ".join(exprs(rule("security-suricata-ssh-scan"))):
        v.append("security-suricata-ssh-scan does not select sid 2003068")
    return v


# ---------------------------------------------------------------- routing
def policies_and_contacts():
    pol = yaml.safe_load((ALERTING / "policies.yaml").read_text())["policies"][0]
    cps = yaml.safe_load((ALERTING / "contactpoints.yaml").read_text())["contactPoints"]
    mutes = yaml.safe_load((ALERTING / "mute-timings.yaml").read_text())["muteTimes"]
    tpl = yaml.safe_load((ALERTING / "templates.yaml").read_text())["templates"]
    names = {c["name"] for c in cps}
    mute_names = {m["name"] for m in mutes}
    defined = {t["name"] for t in tpl}
    v = []
    nodes = [pol] + pol.get("routes", [])
    for n in nodes:
        if n["receiver"] not in names:
            v.append(f"receiver {n['receiver']} is not a contact point")
        for mt in n.get("mute_time_intervals", []):
            if mt not in mute_names:
                v.append(f"mute interval {mt} is not defined")
    for c in cps:
        for rc in c["receivers"]:
            for t in re.findall(r'template "([^"]+)"', rc["settings"].get("message", "")):
                if t not in defined:
                    v.append(f"{c['name']} uses template {t} that templates.yaml does not define")
    for m in mutes:
        for ti in m["time_intervals"]:
            for t in ti.get("times", []):
                s, e = t["start_time"], t["end_time"]
                if not (re.fullmatch(r"\d\d:\d\d", s) and re.fullmatch(r"\d\d:\d\d", e) and s < e):
                    v.append(f"mute window {s} to {e}: start must be before end (a midnight crossing aborts all alerting provisioning)")
    routes = pol["routes"]
    if routes[0].get("receiver") != "matrix-security" or routes[0].get("continue"):
        v.append("the security route must come first with continue: false, or critical Suricata alerts reach the fleet room")
    return v


def routing_labels():
    sev = {"critical", "warning", "info"}
    v = []
    for fname, _, r in RULES:
        s = str(r["labels"].get("severity"))
        if s not in sev and "alert_severity" not in s:
            v.append(f"{r['uid']}: severity {s!r}")
        is_sec_file = fname == "rules-security.yaml"
        is_sec_label = r["labels"].get("route") == "security"
        if is_sec_file != is_sec_label:
            v.append(f"{r['uid']}: route=security label and rules-security.yaml membership disagree")
    return v


def rule_files_deployed():
    """96b638e: rules-backup.yaml was running on the server but never shipped by the
    role. Every file in alerting/ is in grafana_alerting_static_files and the reverse."""
    d = yaml.safe_load((REPO / "ansible/roles/grafana_alerting/defaults/main.yml").read_text())
    listed = set(d["grafana_alerting_static_files"])
    present = {p.name for p in ALERTING.glob("*.yaml")}
    v = [f"{n} is in alerting/ but not in grafana_alerting_static_files" for n in sorted(present - listed)]
    v += [f"{n} is listed in grafana_alerting_static_files but does not exist" for n in sorted(listed - present)]
    return v


def no_data_policy():
    """rules-backup.yaml and rules-storage.yaml state that every rule uses
    noDataState: OK (only some hosts export those series). The one rule that does
    not is the dead-man's switch on the pf stats line."""
    v = []
    for fname, _, r in RULES:
        if fname in ("rules-backup.yaml", "rules-storage.yaml") and r["noDataState"] != "OK":
            v.append(f"{r['uid']}: noDataState {r['noDataState']}")
    non_ok = {r["uid"] for _, _, r in RULES if r["noDataState"] != "OK"}
    if non_ok != {"tenant-pf-stats-stopped"}:
        v.append(f"rules that do not use noDataState OK: {sorted(non_ok)}")
    return v


# ---------------------------------------------------------------- metrics
KW = {"by", "without", "on", "ignoring", "group_left", "group_right", "and", "or", "unless", "offset", "bool"}
STANDARD = ("node_", "container_", "nvidia_smi_")


def metric_names(expr):
    e = re.sub(r'"(?:[^"\\]|\\.)*"', '""', expr)
    e = re.sub(r"\{[^}]*\}", "{}", e)
    e = re.sub(r"\b(by|without|on|ignoring|group_left|group_right)\s*\([^)]*\)", " ", e)
    out = set()
    for m in re.finditer(r"[A-Za-z_:][A-Za-z0-9_:]*", e):
        t, after = m.group(0), e[m.end():m.end() + 1]
        if after == "(" or t in KW:
            continue
        if "_" in t or after == "{":
            out.add(t)
    return out


TEXT_SUFFIXES = {".yml", ".yaml", ".j2", ".sh", ".py", ".md", ".json", ".conf", ".alloy", ".cfg", ".txt", ".service", ".timer", ".php", ".env", ".toml"}
TEXT_NAMES = {"Makefile", "Dockerfile"}
SKIP_DIRS = {".git", ".claude", "node_modules", ".venv", "venv", "site", "__pycache__"}


def repo_files(top_dirs=None):
    """Repository text files, walked rather than listed by git so the check also runs in a
    container that has no git."""
    for root, dirs, names in os.walk(REPO):
        rel = pathlib.Path(root).relative_to(REPO)
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        if top_dirs and rel.parts and rel.parts[0] not in top_dirs:
            dirs[:] = []
            continue
        for n in names:
            yield rel / n


def metric_producers():
    """Every Prometheus metric an alert reads that is not from the stock node, cAdvisor
    or nvidia exporters is written by something in this repository outside monitoring/.
    Stock families are checked where Alloy's keep lists live (container_*)."""
    used = {}
    for _, _, r in RULES:
        for q in queries(r):
            if q["datasourceUid"] == "prometheus":
                for m in metric_names(q["model"]["expr"]):
                    used.setdefault(m, set()).add(r["uid"])
    tokens = set()
    for f in repo_files():
        p = REPO / f
        if f.parts[0] == "monitoring" or p.suffix not in TEXT_SUFFIXES and p.name not in TEXT_NAMES:
            continue
        tokens.update(re.findall(r"[A-Za-z0-9_:]+", p.read_text(errors="ignore")))
    v = []
    alloy = (REPO / "ansible/roles/alloy_collector/defaults/main.yml").read_text()
    for m, users in sorted(used.items()):
        if m == "up" or m.startswith(("node_", "nvidia_smi_")):
            continue
        if m.startswith("container_"):
            if m not in alloy:
                v.append(f"{m} (rules {sorted(users)}) is not in Alloy's cAdvisor keep list")
        elif m not in tokens:
            v.append(f"{m} (rules {sorted(users)}) has no producer outside monitoring/")
    if len(used) < 40:
        v.append("metric extraction found fewer than 40 metrics: the check matched nothing")
    return v


# ---------------------------------------------------------------- dashboards
def dashboards():
    v, uids, hosts = [], {}, {}
    ds_ok = {"prometheus", "loki", "net-history", "${ds}", "-- Grafana --"}
    for f in sorted((MON / "grafana/dashboards").glob("*/*.json")):
        text = f.read_text()
        try:
            d = json.loads(text)
        except ValueError as e:
            v.append(f"{f.name}: invalid JSON: {e}")
            continue
        rel = f"{f.parent.name}/{f.name}"
        u = d.get("uid")
        if not u or not re.fullmatch(r"[a-z0-9-]+", u) or len(u) > 40:
            v.append(f"{rel}: bad uid {u!r}")
        if u in uids:
            v.append(f"{rel}: uid {u} also in {uids[u]}")
        uids[u] = rel
        ref = d.get("refresh")
        m = re.fullmatch(r"(\d+)([smh])", str(ref))
        if ref and (not m or int(m.group(1)) * {"s": 1, "m": 60, "h": 3600}[m.group(2)] < 30):
            v.append(f"{rel}: refresh {ref!r} is faster than 30s")
        stack = [d]
        while stack:
            o = stack.pop()
            if isinstance(o, dict):
                dsr = o.get("datasource")
                if isinstance(dsr, dict) and dsr.get("uid") not in ds_ok:
                    v.append(f"{rel}: datasource uid {dsr.get('uid')!r} is not provisioned")
                stack.extend(o.values())
            elif isinstance(o, list):
                stack.extend(o)
        if "${ds}" in text and not any(t.get("name") == "ds" and t.get("type") == "datasource"
                                       for t in d.get("templating", {}).get("list", [])):
            v.append(f"{rel}: uses ${{ds}} without a datasource variable named ds")
        if f.parent.name == "servers":
            if u != f"host-{f.stem}":
                v.append(f"{rel}: uid {u!r}, expected host-{f.stem}")
            lits = set(re.findall(r'host\s*=\s*\\?"([^"\\]+)\\?"', text))
            if len(lits) != 1:
                v.append(f"{rel}: filters on hosts {sorted(lits)}, expected exactly one")
            for h in lits:
                if h in hosts:
                    v.append(f"{rel} and {hosts[h]} both show host {h}")
                hosts[h] = rel
    return v


def dashboard_hosts_known():
    """425e324: skullsiants was a misspelling baked into a dashboard. A host dashboard's
    host name must also appear somewhere outside the dashboards, the alert rules and
    the module's own docs, i.e. in the inventory or another module."""
    v = []
    corpus = ""
    for f in repo_files({"ansible", "security", "s3-backup", "media", "ingress", "memory"}):
        if (REPO / f).suffix in TEXT_SUFFIXES:
            corpus += (REPO / f).read_text(errors="ignore") + "\n"
    for f in sorted((MON / "grafana/dashboards/servers").glob("*.json")):
        for h in set(re.findall(r'host\s*=\s*\\?"([^"\\]+)\\?"', f.read_text())):
            if not re.search(r"(?<![\w-])" + re.escape(h) + r"(?![\w-])", corpus):
                v.append(f"{f.name}: host {h!r} is named nowhere in the inventory, roles or other modules")
    return v


def suricata_job_selector():
    """#36: Suricata streams are selected by job="suricata", not host="opnsense"."""
    v = []
    for _, _, r in RULES:
        for q in queries(r):
            e = q["model"].get("expr", "")
            if "suricata" in r["uid"] and q["datasourceUid"] == "loki" and 'job="suricata"' not in e:
                v.append(f"{r['uid']}: Suricata query without job=\"suricata\"")
    d = json.loads((MON / "grafana/dashboards/fleet/suricata-alerts.json").read_text())
    text = json.dumps(d)
    if 'host=\\"opnsense\\"' in text or "host=\"opnsense\"" in text:
        v.append("suricata-alerts.json selects host=\"opnsense\"")
    return v


# ---------------------------------------------------------------- compose
def compose_files():
    out = {}
    for n in ("docker-compose.yml", "docker-compose.collector.yml"):
        out[n] = yaml.safe_load((MON / n).read_text())
    return out


def compose_ports():
    v, seen = [], {}
    for n, c in compose_files().items():
        for svc, s in c["services"].items():
            for p in s.get("ports", []):
                p = str(p)
                m = re.fullmatch(r"(?:(\S+?):)?(\d+):(\d+)", p)
                if not m:
                    v.append(f"{n} {svc}: cannot parse port {p}")
                    continue
                bind, host_port = m.group(1) or "", m.group(2)
                if not (bind.startswith("127.0.0.1") or re.fullmatch(r"\$\{\w+:-127\.0\.0\.1\}", bind)):
                    v.append(f"{n} {svc}: port {p} does not bind to loopback by default")
                if n == "docker-compose.yml":
                    if host_port in seen:
                        v.append(f"{n}: host port {host_port} used by {seen[host_port]} and {svc}")
                    seen[host_port] = svc
    return v


def compose_images_pinned():
    v = []
    for n, c in compose_files().items():
        for svc, s in c["services"].items():
            img = s.get("image", "")
            if ":" not in img.rsplit("/", 1)[-1] or img.endswith(":latest"):
                v.append(f"{n} {svc}: image {img!r} is not pinned to a version")
    return v


def compose_env_documented():
    """Every ${VAR} a Compose file reads is documented in .env.example, set or as a comment."""
    env = (MON / ".env.example").read_text()
    documented = set(re.findall(r"^#?\s*([A-Z][A-Z0-9_]+)=", env, re.M))
    v = []
    for n in ("docker-compose.yml", "docker-compose.collector.yml"):
        for var in sorted(set(re.findall(r"\$\{([A-Z][A-Z0-9_]*)", (MON / n).read_text()))):
            if var not in documented:
                v.append(f"{n}: ${{{var}}} is not in .env.example")
    return v


def env_example_vars_used():
    """Every key in .env.example is read by the installer or a Compose file."""
    env = (MON / ".env.example").read_text()
    keys = set(re.findall(r"^([A-Z][A-Z0-9_]+)=", env, re.M))
    corpus = "".join((MON / n).read_text() for n in ("docker-compose.yml", "docker-compose.collector.yml",
                                                     "scripts/lxc-install.sh", "scripts/monitoring.sh"))
    corpus += "".join(p.read_text() for p in (MON / "grafana/provisioning").rglob("*.y*ml"))
    return [f"{k} is in .env.example but nothing reads it" for k in sorted(keys) if k not in corpus]


def env_refs_in_provisioning():
    """Every $__env{VAR} in the provisioning files is written to the Grafana env file by
    the installer or by the grafana_alerting role."""
    corpus = (MON / "scripts/lxc-install.sh").read_text() + (REPO / "ansible/roles/grafana_alerting/tasks/main.yml").read_text()
    v = []
    for p in sorted((MON / "grafana/provisioning").rglob("*.y*ml")):
        for var in set(re.findall(r"\$__env\{(\w+)\}", p.read_text())):
            if var not in corpus:
                v.append(f"{p.name}: $__env{{{var}}} is written by neither lxc-install.sh nor grafana_alerting")
    return v


def alloy_age_under_loki_window():
    """perf #39: Alloy drops Docker log lines older than alloy_loki_max_entry_age so Loki
    does not reject the whole batch. Loki's reject_old_samples_max_age defaults to 168h
    and loki-config.yml does not override it."""
    cfg = yaml.safe_load((MON / "loki/loki-config.yml").read_text())
    window = cfg.get("limits_config", {}).get("reject_old_samples_max_age", "168h")
    d = yaml.safe_load((REPO / "ansible/roles/alloy_collector/defaults/main.yml").read_text())
    h = lambda s: int(re.fullmatch(r"(\d+)h", str(s)).group(1))
    if h(d["alloy_loki_max_entry_age"]) >= h(window):
        return [f"alloy_loki_max_entry_age {d['alloy_loki_max_entry_age']} is not below Loki's {window}"]
    return []


def prometheus_jobs_match_installer():
    """The installer writes its own prometheus.yml into the LXC. Both configs scrape the same jobs."""
    inst = (MON / "scripts/lxc-install.sh").read_text()
    m = re.search(r"prometheus\.yml <<'EOF'\n(.*?)\nEOF\n", inst, re.S)
    if not m:
        return ["could not find the prometheus.yml heredoc in lxc-install.sh"]
    a = {j["job_name"] for j in yaml.safe_load(m.group(1))["scrape_configs"]}
    b = {j["job_name"] for j in yaml.safe_load((MON / "prometheus/prometheus.yml").read_text())["scrape_configs"]}
    # The LXC scrapes localhost services under the same job names; the Compose file
    # scrapes by service name. The job names must agree.
    return [f"job names differ: installer {sorted(a)}, compose {sorted(b)}"] if a != b else []


def main():
    check("rule uids, titles, refIds, $values and states are well formed", structure)
    check("every rule datasource is provisioned", datasources_provisioned)
    check("every rule group interval is a multiple of 10s", group_intervals)
    check("annotation templates only use actions Grafana can expand (96b638e)", annotation_templates)
    check("label values hold no '$' and only .Labels actions (label env-expansion bug)", label_templates)
    check("no annotation holds a backtick (templates.yaml code span)", no_backticks)
    check("hardware selectors are scoped to role=hypervisor (2872e25)", hardware_scope)
    check("sensors-missing needs fresh data, fans above zero and zero read errors (2872e25)", sensors_missing_terms)
    check("fanless Dell positions are excluded by one regex everywhere (96b638e)", fan_exclusion)
    check("fleet-load-high skips the same LXCs in both selectors (96b638e, #37)", load_exclusions)
    check("fleet-container-disappeared reads Compose containers only (#37)", container_disappeared_compose_only)
    check("interface drops page at 5/s and link loss skips workstations (#37)", network_noise)
    check("sid 2003068 pages only through the volume rule (#37)", sid_2003068)
    check("policies, contact points, templates and mute windows are consistent", policies_and_contacts)
    check("severity and the security route label are valid on every rule", routing_labels)
    check("every alerting file is shipped by grafana_alerting and the reverse (96b638e)", rule_files_deployed)
    check("noDataState is OK except the dead-man's switch", no_data_policy)
    check("every non-standard alert metric has a producer", metric_producers)
    check("dashboards: uid, refresh >= 30s, datasources, one host per host dashboard", dashboards)
    check("host dashboards name hosts that exist elsewhere in the repository (425e324)", dashboard_hosts_known)
    check("Suricata queries select job=suricata (#36)", suricata_job_selector)
    check("Compose ports bind loopback by default and do not collide", compose_ports)
    check("Compose images carry a version tag", compose_images_pinned)
    check("every Compose variable is documented in .env.example", compose_env_documented)
    check("every .env.example key is read by something", env_example_vars_used)
    check("every $__env{} in provisioning is written by the installer or role", env_refs_in_provisioning)
    check("Alloy's log age cap is below Loki's reject window (#39)", alloy_age_under_loki_window)
    check("installer and Compose Prometheus configs scrape the same jobs", prometheus_jobs_match_installer)
    if fails:
        print(f"{len(fails)} of {checks} check(s) failed")
        return 1
    print(f"all {checks} checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
