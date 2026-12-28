#!/usr/bin/env python3
"""Property tests for the monitoring module's alert rules, routing, dashboards
and Compose files. Every check is exhaustive over a finite set (every rule,
every dashboard, every Compose service), so a pass is a proof for the files in
the tree, not a sample.

Run from anywhere:

    python3 -I monitoring/tests/alert-rules-test.py

Needs PyYAML and Jinja2. When either is missing the script re-runs itself in a python:3.12-slim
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
                (the companion views in COMPANION_DASHBOARDS show exactly their listed hosts)
  perf #40      no dashboard refreshes faster than 30s (read from the JSON, any indent)

KNOWN_VIOLATIONS lists real defects in the shipped files that this test found and does
not fix. Each entry names the file, what is wrong and why it matters; the check prints it,
and fails with "no longer a violation: remove it" once the file is fixed, or when the same
setting changes to another bad value. The Loki reject window, annotation template and
rule-file checks live here and nowhere else in the repository (ansible/tests has none).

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
    import jinja2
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
        f"pip install -q --disable-pip-version-check --target /tmp/pylib pyyaml jinja2 && PYTHONPATH=/tmp/pylib python3 -B {here}",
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
#
# check = the check id passed to known_split(); file and what together identify the
# violation, so a violation that changes (a retention of 365d instead of 30d) is a new
# one and fails; why says what is wrong.
KNOWN_VIOLATIONS = [
    dict(check="annotations", file="monitoring/grafana/provisioning/alerting/rules-containers.yaml",
         what="fleet-container-unhealthy.runbook",
         why="docker inspect --format '{{json .State.Health}}': Go templates have no `json` "
             "function, so Grafana cannot expand it (same class as the docker inspect fix in 96b638e)"),
    dict(check="retention", file="monitoring/docker-compose.yml",
         what="PROMETHEUS_RETENTION default is 30d",
         why=".env.example and scripts/lxc-install.sh default to 7d, and the docs say 7d, so a Compose "
             "install that sets nothing keeps four times the data the disk was sized for"),
] + [
    dict(check="compose_limits", file=f"monitoring/{f}", what=f"service {svc} has no {what}",
         why="a runaway or hung service is neither bounded nor restarted on health")
    for f, svc in (("docker-compose.yml", "prometheus"), ("docker-compose.yml", "loki"),
                   ("docker-compose.yml", "grafana"), ("docker-compose.yml", "collector"),
                   ("docker-compose.collector.yml", "collector"))
    for what in ("memory limit", "healthcheck")
] + [
    dict(check="compose_privilege", file=f"monitoring/{f}", what=f"service collector {what}",
         why="the collector reads the host's /proc, /sys and Docker state; privileged and the host PID "
             "namespace give a compromised Alloy full control of the host")
    for f in ("docker-compose.yml", "docker-compose.collector.yml")
    for what in ("runs privileged", "shares the host PID namespace")
]

fails = []
checks = 0
known_lines = []


def known_split(check_id, found):
    """found maps (repo-relative file, what) to a detail string. Returns the violations to
    fail on: everything found that is not listed in KNOWN_VIOLATIONS for this check, and every
    listed entry that is no longer found. Listed entries still found are reported, not failed."""
    listed = {(k["file"], k["what"]): k for k in KNOWN_VIOLATIONS if k["check"] == check_id}
    v = []
    for key, detail in sorted(found.items()):
        if key in listed:
            known_lines.append(f"known {key[0]}: {key[1]} ({listed[key]['why']})")
        else:
            v.append(f"{key[0]}: {key[1]}" + (f": {detail}" if detail else ""))
    for key in sorted(set(listed) - set(found)):
        v.append(f"{key[0]}: {key[1]} is listed in KNOWN_VIOLATIONS but is no longer a violation: remove it")
    return v


def need(violations, what, n, minimum):
    """A check that matched nothing proves nothing: fail when its population is too small."""
    if n < minimum:
        violations.append(f"{what}: found {n}, expected at least {minimum}; the check matched nothing")


def check(name, fn):
    global checks
    checks += 1
    del known_lines[:]
    try:
        violations = fn()
    except KeyError as e:
        violations = [f"rule {e} does not exist"]
    except FileNotFoundError as e:
        violations = [f"missing file {e.filename}"]
    except Exception as e:  # one broken file must not hide the other checks
        violations = [f"check crashed: {type(e).__name__}: {e}"]
    if violations:
        print(f"FAIL {name}")
        for v in violations[:12]:
            print(f"       {v}")
        if len(violations) > 12:
            print(f"       ... and {len(violations) - 12} more")
        fails.append(name)
    else:
        print(f"ok   {name}")
    for line in known_lines:
        print(f"       {line}")


# ---------------------------------------------------------------- loading
def render_availability():
    """rules-availability.yaml is not committed: the grafana_alerting role renders it from the
    inventory. Render it for two made-up hosts so its rules get the same checks as the others."""
    src = (REPO / "ansible/roles/grafana_alerting/templates/rules-availability.yaml.j2").read_text()
    hosts = ["host-a", "host-b"]
    env = jinja2.Environment(undefined=jinja2.StrictUndefined, keep_trailing_newline=True)
    return env.from_string(src).render(groups={"monitored": hosts},
                                       hostvars={h: {"monitor_hostname": h} for h in hosts},
                                       central_host_label="central")


def load_rules():
    rules = []
    for f in sorted(ALERTING.glob("rules-*.y*ml")):
        doc = yaml.safe_load(f.read_text())
        for g in doc["groups"]:
            for r in g["rules"]:
                rules.append((f.name, g, r))
    for g in yaml.safe_load(render_availability())["groups"]:
        for r in g["rules"]:
            rules.append(("rules-availability.yaml.j2", g, r))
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


def norm(text):
    """Whitespace-normalised text, with no space inside parentheses."""
    t = re.sub(r"\s+", " ", text).strip()
    return re.sub(r"\( ", "(", re.sub(r" \)", ")", t))


def dashboard_docs():
    """{relative path: (text, parsed JSON or None, error or None)} for every dashboard, nested
    folders included (Grafana's provider walks them)."""
    out = {}
    for f in sorted((MON / "grafana/dashboards").rglob("*.json")):
        text = f.read_text()
        try:
            out[str(f.relative_to(MON / "grafana/dashboards"))] = (text, json.loads(text), None)
        except ValueError as e:
            out[str(f.relative_to(MON / "grafana/dashboards"))] = (text, None, str(e))
    return out


def dashboard_exprs():
    """(relative path, expr) for every target expression of every dashboard."""
    out = []
    for rel, (_, d, _) in dashboard_docs().items():
        stack = [d]
        while stack:
            o = stack.pop()
            if isinstance(o, dict):
                if isinstance(o.get("expr"), str):
                    out.append((rel, o["expr"]))
                stack.extend(o.values())
            elif isinstance(o, list):
                stack.extend(o)
    return out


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
ANNOT_FUNCS = {"printf", "print", "println", "if", "else", "end", "eq", "ne", "gt", "lt", "ge", "le", "with",
               "range", "index", "len", "and", "or", "not", "urlquery", "html", "js", "slice",
               "humanize", "humanize1024", "humanizeDuration", "humanizePercentage", "humanizeTimestamp",
               "args", "externalURL", "graphLink", "tableLink", "pathPrefix", "match", "reReplaceAll",
               "title", "toUpper", "toLower", "stripPort", "stripDomain", "safeHtml"}
LABEL_FUNCS = {"if", "else", "end", "eq", "ne", "and", "or", "not"}


def action_violations(body, funcs, allowed_ref):
    body = re.sub(r'"(?:[^"\\]|\\.)*"', '""', body)
    body = re.sub(r"(?<![\w.$])\d+(?:\.\d+)?(?!\w)", " ", body)  # numeric literals are not names
    bad = []
    for tok in re.findall(r"\$?\.?[A-Za-z_][\w.]*|\.[\w.]+", body):
        if tok in funcs or re.fullmatch(allowed_ref, tok):
            continue
        bad.append(tok)
    return bad


def go_actions(text):
    """Split a template string into its `{{ }}` action bodies. Returns (bodies, problems); an
    opening `{{` with no closing `}}` before the next `{{`, or a `}}` with no opening, is a
    problem (Go's parser rejects both, and so does Grafana at every evaluation)."""
    bodies, problems, i = [], [], 0
    while True:
        o, c = text.find("{{", i), text.find("}}", i)
        if o == -1 and c == -1:
            return bodies, problems
        if c != -1 and (o == -1 or c < o):
            problems.append(f"stray '}}}}' near {text[max(0, c - 20):c + 2]!r}")
            i = c + 2
            continue
        end, nxt = text.find("}}", o + 2), text.find("{{", o + 2)
        if end == -1 or (nxt != -1 and nxt < end):
            problems.append(f"unclosed '{{{{' near {text[o:o + 30]!r}")
            i = o + 2
            continue
        bodies.append(text[o + 2:end])
        i = end + 2


ANNOT_ALLOWED = r"\$labels\.\w+|\$values\.\w+(\.(Value|Labels))?|\$value"


def annotation_problems(text):
    """Every reason Grafana cannot expand this annotation, as a list of strings."""
    bodies, problems = go_actions(text)
    for body in bodies:
        bad = action_violations(body.strip().strip("-").strip(), ANNOT_FUNCS, ANNOT_ALLOWED)
        if bad:
            problems.append(f"{{{{{body.strip()}}}}} uses {bad}")
    return problems


def annotation_templates():
    """Grafana expands annotations as Go templates with $labels, $values and $value.
    Anything else in {{ }} (a bare .Field, an undefined function, an unclosed action) fails on
    every evaluation, as the docker inspect runbook did before 96b638e. Covers the committed
    rule files and the availability rules the grafana_alerting role renders."""
    found, n = {}, 0
    for fname, _, r in RULES:
        rel = ("ansible/roles/grafana_alerting/templates/" + fname if fname.endswith(".j2")
               else f"monitoring/grafana/provisioning/alerting/{fname}")
        for k, a in r.get("annotations", {}).items():
            n += 1
            for p in annotation_problems(str(a)):
                found[(rel, f"{r['uid']}.{k}")] = p
    v = known_split("annotations", found)
    need(v, "annotations scanned", n, 100)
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
            bodies, problems = go_actions(s)
            v += [f"{r['uid']}.labels.{k}: {p}" for p in problems]
            for body in bodies:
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
    """2872e25: the LXC guests push copies of the host's hwmon sensors, so EVERY selector of
    EVERY query in rules-hardware.yaml is scoped to the hypervisor, and no metric is read
    without a selector (a bare `node_hwmon_temp_celsius` has no scope at all)."""
    v, n = [], 0
    for fname, _, r in RULES:
        if fname != "rules-hardware.yaml":
            continue
        for e in exprs(r):
            for metric, braces in metric_uses(e):
                if not braces:
                    v.append(f"{r['uid']}: {metric} is read with no selector, so it is not scoped to role=\"hypervisor\"")
            for metric, lbl in selectors(e):
                n += 1
                if not re.search(r'(?:^|,)\s*role\s*=\s*"hypervisor"\s*(?:,|$)', lbl):
                    v.append(f"{r['uid']}: {metric}{{{lbl.strip()}}} is not scoped to role=\"hypervisor\"")
    need(v, "selectors in rules-hardware.yaml", n, 10)
    return v


SENSORS_MISSING = norm("""
    count by (host) (node_uname_info{role="hypervisor"})
    unless on (host) (
      count by (host) (node_hwmon_temp_celsius{role="hypervisor", chip=~"platform_coretemp_.*"})
      and on (host)
      (time() - max by (host) (fleet_dell_fan_collection_timestamp_seconds{role="hypervisor"}) < 300)
      and on (host)
      (max by (host) (fleet_dell_fans_total{role="hypervisor"}) > 0)
      and on (host)
      (max by (host) (fleet_dell_fan_read_errors{role="hypervisor"}) == 0)
    )
""")
FRESH = re.compile(r"(fleet_dell_fan_collection_timestamp_seconds\{[^}]*\}\) < )(\d+(?:\.\d+)?)(\))")


def sensors_missing_problems(expr):
    """2872e25: 'the hypervisor reports but its sensors do not' is the hypervisor's
    liveness series `unless` all four conditions hold with `and on (host)` between them. The
    whole expression is compared (whitespace aside) with the canonical one, so an operator turned
    into `or` is caught; only the freshness threshold may differ, up to 300s."""
    n = norm(expr)
    m = FRESH.search(n)
    if not m:
        return ["the collection-timestamp freshness term `time() - max by (host) (...) < N` is missing"]
    v = []
    if float(m.group(2)) > 300:
        v.append(f"the collection timestamp may be {m.group(2)}s old, at most 300s is allowed")
    if n[:m.start(2)] + "300" + n[m.end(2):] != SENSORS_MISSING:
        v.append("the expression is not the canonical `liveness unless on (host) (coretemp and on (host) "
                 "fresh and on (host) fans > 0 and on (host) read errors == 0)`:\n         " + n)
    return v


def sensors_missing_terms():
    return sensors_missing_problems(" ".join(exprs(rule("fleet-hw-sensors-missing"))))


# fleet_dell_fan_rpm selectors that legitimately carry no fan!~ exclusion, keyed by the rule uid
# or dashboard path and the whole whitespace-normalised expression (so a sibling panel that
# loses its exclusion is not excused by it). An entry that is not used, or
# whose selector gained the exclusion, fails: remove it.
FAN_UNFILTERED_OK = {
    ("fleet-hw-fans-high", 'max by (host, fan, zone) (fleet_dell_fan_rpm{role="hypervisor", zone=~"cpu|front|rear"})'):
        "selects the fans by zone, which is how the high-RPM rule is meant to read them",
    ("servers/t7920.json", 'fleet_dell_fan_rpm{host="t7920"}'):
        "the fan table lists every SMBIOS position, fanless ones included, on purpose",
}


def fan_exclusion():
    """96b638e: FB2 to FB4 have no fan fitted. One regex excludes the same names
    everywhere a minimum or a stall is computed, in rules and dashboards; a selector with no
    exclusion at all fails unless it is in FAN_UNFILTERED_OK."""
    v, used = [], set()
    texts = [(r["uid"], e) for _, _, r in RULES for e in exprs(r)] + dashboard_exprs()
    n = 0
    for where, e in texts:
        for metric, lbl in selectors(e):
            if metric != "fleet_dell_fan_rpm":
                continue
            n += 1
            m = re.search(r'fan\s*!~\s*"([^"]*)"', lbl)
            key = (where, norm(e))
            if not m:
                if key in FAN_UNFILTERED_OK:
                    used.add(key)
                else:
                    v.append(f"{where}: fleet_dell_fan_rpm{{{lbl.strip()}}} has no fan!~ exclusion for the fanless positions")
                continue
            rx = m.group(1)
            if rx != CANON_FAN_EXCLUDE:
                v.append(f"{where}: fan!~\"{rx}\" differs from \"{CANON_FAN_EXCLUDE}\"")
            for fan in FANS_WITHOUT_TACHO:
                if not re.fullmatch(rx, fan):
                    v.append(f"{where}: fan!~\"{rx}\" does not exclude {fan}")
    for key in sorted(set(FAN_UNFILTERED_OK) - used):
        v.append(f"{key} is in FAN_UNFILTERED_OK but is no longer an unfiltered fleet_dell_fan_rpm selector: remove it")
    need(v, "fleet_dell_fan_rpm selectors", n, 8)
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
    ev = c["model"]["conditions"][0]["evaluator"]
    if ev["type"] not in ("gt", "gte"):
        v.append(f"fleet-net-interface-drops fires when drops are `{ev['type']}` the threshold, not above it")
    th = ev["params"][0]
    if th < 5:
        v.append(f"fleet-net-interface-drops threshold is {th}/s; the switch's RRCP broadcast alone drops about 1/s")
    if f"more than {th} packets/s" not in r["annotations"]["summary"]:
        v.append(f"fleet-net-interface-drops fires above {th}/s, but its summary says: {r['annotations']['summary']}")
    for e in exprs(rule("fleet-net-link-lost")):
        if not re.search(r'role\s*!~?\s*"[^"]*workstation', e) and not re.search(r'role\s*!=\s*"workstation"', e):
            v.append("fleet-net-link-lost does not exclude role=workstation")
    return v


def sid_2003068():
    """#37: sid 2003068 (outbound SSH scan) is raised daily by git over SSH. The per-flow rules
    skip it; only the volume rule pages on it. The operator is checked, not just the digits: an
    exclusion that became a selection would still contain the sid."""
    v = []
    es = exprs(rule("security-suricata-alert"))
    for e in es:
        ms = re.findall(r'alert_signature_id\s*!~\s*"([^"]*)"', e)
        if not any("2003068" in m.split("|") for m in ms):
            v.append("security-suricata-alert does not exclude sid 2003068 with alert_signature_id!~")
    es = exprs(rule("tenant-work-suricata-alerts"))
    for e in es:
        if not re.search(r'!=\s*"\\"signature_id\\":2003068,"', e):
            v.append("tenant-work-suricata-alerts does not drop sid 2003068 with a != line filter")
    es = exprs(rule("security-suricata-ssh-scan"))
    for e in es:
        if not re.search(r'alert_signature_id\s*=\s*"2003068"', e):
            v.append("security-suricata-ssh-scan does not select sid 2003068 with alert_signature_id=")
    need(v, "Suricata queries", len(es), 1)
    return v


# ---------------------------------------------------------------- routing
def policies_and_contacts():
    pol = yaml.safe_load((ALERTING / "policies.yaml").read_text())["policies"][0]
    cps = yaml.safe_load((ALERTING / "contactpoints.yaml").read_text())["contactPoints"]
    mutes = yaml.safe_load((ALERTING / "mute-timings.yaml").read_text())["muteTimes"]
    tpl = yaml.safe_load((ALERTING / "templates.yaml").read_text())["templates"]
    names = {c["name"] for c in cps}
    mute_names = {m["name"] for m in mutes}
    # A contact point refers to a `{{ define "name" }}` block, which is not the provisioning
    # entry's own name: renaming the block alone leaves every notification undefined.
    defined = {d for t in tpl for d in re.findall(r'\{\{-?\s*define\s+"([^"]+)"', t["template"])}
    v = []
    need(v, "template definitions", len(defined), 2)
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
                    v.append(f"{c['name']} uses template {t} that no {{{{ define }}}} block in templates.yaml defines")
    for m in mutes:
        for ti in m["time_intervals"]:
            for t in ti.get("times", []):
                s, e = t["start_time"], t["end_time"]
                if not (re.fullmatch(r"\d\d:\d\d", s) and re.fullmatch(r"\d\d:\d\d", e) and s < e):
                    v.append(f"mute window {s} to {e}: start must be before end (a midnight crossing aborts all alerting provisioning)")
    routes = pol["routes"]
    if (routes[0].get("receiver") != "matrix-security" or routes[0].get("continue")
            or routes[0].get("object_matchers") != [["route", "=", "security"]]):
        v.append("the security route must come first, match route=security and have continue: false, "
                 "or critical Suricata alerts reach the fleet room")
    # info is batched and muted overnight; security, critical and warning are never muted
    muted = {tuple(map(str, r["object_matchers"][0])): r.get("mute_time_intervals", []) for r in routes}
    want = {("route", "=", "security"): [], ("severity", "=", "critical"): [], ("severity", "=", "info"): ["overnight"]}
    for key, w in want.items():
        if key not in muted:
            v.append(f"no route matches {key}")
        elif muted[key] != w:
            v.append(f"route {key} has mute_time_intervals {muted[key]}, expected {w}")
    for key in muted:
        if key not in want:
            v.append(f"route {key} is not covered by the mute policy check: add it to `want`")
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
    role. Every file in alerting/ (Grafana provisions .yaml and .yml) is in
    grafana_alerting_static_files and the reverse."""
    d = yaml.safe_load((REPO / "ansible/roles/grafana_alerting/defaults/main.yml").read_text())
    listed = set(d["grafana_alerting_static_files"])
    present = {p.name for p in ALERTING.glob("*.y*ml")}
    v = [f"{n} is in alerting/ but not in grafana_alerting_static_files" for n in sorted(present - listed)]
    v += [f"{n} is listed in grafana_alerting_static_files but does not exist" for n in sorted(listed - present)]
    need(v, "alerting files", len(present), 8)
    return v


def no_data_policy():
    """rules-backup.yaml and rules-storage.yaml state that every rule uses
    noDataState: OK (only some hosts export those series). The one rule that does
    not are the dead-man's switches on the pf stats line and the lease traffic log."""
    v = []
    for fname, _, r in RULES:
        if fname in ("rules-backup.yaml", "rules-storage.yaml") and r["noDataState"] != "OK":
            v.append(f"{r['uid']}: noDataState {r['noDataState']}")
    non_ok = {r["uid"] for _, _, r in RULES if r["noDataState"] != "OK"}
    if non_ok != {"tenant-pf-stats-stopped", "tenant-lease-traffic-log-stopped"}:
        v.append(f"rules that do not use noDataState OK: {sorted(non_ok)}")
    return v


# ---------------------------------------------------------------- metrics
KW = {"by", "without", "on", "ignoring", "group_left", "group_right", "and", "or", "unless", "offset", "bool"}
STANDARD = ("node_", "container_", "nvidia_smi_")

# cAdvisor metric group a container_* family belongs to (what `disabled_metrics` switches off).
CADVISOR_GROUPS = [(r"container_cpu_load_average", "cpuLoad"), (r"container_tasks_state", "cpuLoad"),
                   (r"container_memory_", "memory"), (r"container_oom_events_total", "oom_event"),
                   (r"container_fs_", "disk"), (r"container_blkio_", "diskIO"),
                   (r"container_network_", "network"), (r"container_cpu_", "cpu")]


def cadvisor_problem(metric, drop_regex, disabled):
    """Why Alloy would not deliver this container_* metric, or None."""
    if drop_regex and re.fullmatch(drop_regex, metric):
        return "matches alloy_cadvisor_drop_metrics_regex, so Alloy drops it"
    for pat, group in CADVISOR_GROUPS:
        if re.match(pat, metric) and group in disabled:
            return f"belongs to the cAdvisor group {group!r}, which alloy_cadvisor_disabled_metrics switches off"
    return None


def metric_uses(expr):
    """[(name, followed by a selector)] for every metric-like name in a PromQL string."""
    e = re.sub(r'"(?:[^"\\]|\\.)*"', '""', expr)
    e = re.sub(r"\{[^}]*\}", "{}", e)
    e = re.sub(r"\b(by|without|on|ignoring|group_left|group_right)\s*\([^)]*\)", " ", e)
    out = []
    for m in re.finditer(r"[A-Za-z_:][A-Za-z0-9_:]*", e):
        t, after = m.group(0), e[m.end():].lstrip()[:1]
        if after == "(" or t in KW:
            continue
        if "_" in t or after == "{":
            out.append((t, after == "{"))
    return out


def metric_names(expr):
    return {n for n, _ in metric_uses(expr)}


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


# Written by a program that lives outside this repository (the GPU lease portal). Exact names,
# and metrics.md must describe each one, since nothing here shows what they mean.
OUTSIDE_PRODUCERS = {
    "gpu_lease_agent_last_seen_timestamp_seconds", "gpu_lease_last_tick_timestamp_seconds",
    "gpu_lease_late_seconds", "gpu_lease_people_waiting", "gpu_lease_start_waiting_seconds",
}


def metric_producers():
    """Every Prometheus metric an alert reads that is not from the stock node, cAdvisor
    or nvidia exporters is written by something in this repository outside monitoring/.
    Every container_* metric an alert or a dashboard reads is delivered by Alloy: not matched by
    its cAdvisor drop regex and not in a cAdvisor group it disables."""
    used = {}
    for _, _, r in RULES:
        for q in queries(r):
            if q["datasourceUid"] == "prometheus":
                for m in metric_names(q["model"]["expr"]):
                    used.setdefault(m, set()).add(r["uid"])
    for rel, e in dashboard_exprs():
        for m in metric_names(e):
            if m.startswith("container_"):
                used.setdefault(m, set()).add(rel)
    tokens = set()
    for f in repo_files():
        p = REPO / f
        if f.parts[0] == "monitoring" or p.suffix not in TEXT_SUFFIXES and p.name not in TEXT_NAMES:
            continue
        tokens.update(re.findall(r"[A-Za-z0-9_:]+", p.read_text(errors="ignore")))
    v = [f"{m} is in OUTSIDE_PRODUCERS but no rule reads it" for m in sorted(OUTSIDE_PRODUCERS - set(used))]
    documented = (REPO / "monitoring/docs/reference/metrics.md").read_text()
    alloy = yaml.safe_load((REPO / "ansible/roles/alloy_collector/defaults/main.yml").read_text())
    drop = str(alloy.get("alloy_cadvisor_drop_metrics_regex") or "").strip()
    disabled = set(alloy.get("alloy_cadvisor_disabled_metrics") or [])
    n_container = 0
    for m, users in sorted(used.items()):
        if m == "up" or m.startswith(("node_", "nvidia_smi_")):
            continue
        if m.startswith("container_"):
            n_container += 1
            why = cadvisor_problem(m, drop, disabled)
            if why:
                v.append(f"{m} (read by {sorted(users)}) {why}")
        elif m in OUTSIDE_PRODUCERS:
            if f"| `{m}` |" not in documented:
                v.append(f"{m} (rules {sorted(users)}) comes from outside and is not in metrics.md")
        elif m not in tokens:
            v.append(f"{m} (rules {sorted(users)}) has no producer outside monitoring/")
    need(v, "metrics extracted", len(used), 40)
    need(v, "container_* metrics read", n_container, 4)
    return v


# ---------------------------------------------------------------- dashboards
HOST_MATCH = re.compile(r'host\s*(=~?)\s*\\*"([^"\\]+)\\*"')


def host_literals(text):
    """[(operator, value)] for every host="x" or host=~"x" matcher in a dashboard's text."""
    return HOST_MATCH.findall(text)


# Host dashboards that are a second view of a machine and deliberately read more than one
# host: path -> (exactly the hosts it shows, why). They do not count as any host's own
# dashboard. An entry whose file is gone or whose hosts differ fails.
COMPANION_DASHBOARDS = {
    "servers/t7920-power.json": (
        {"t7920", "ubuntu-ai"},
        "t7920 power draw: its GPU is passed through to the ubuntu-ai guest, which exports the GPU watts"),
}


def dashboards():
    v, uids, hosts = [], {}, {}
    ds_ok = {"prometheus", "loki", "net-history", "lease-history", "${ds}", "-- Grafana --"}
    docs = dashboard_docs()
    need(v, "dashboards", len(docs), 10)
    for rel, (text, d, err) in docs.items():
        if d is None:
            v.append(f"{rel}: invalid JSON: {err}")
            continue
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
        if rel.startswith("servers/"):
            stem = pathlib.PurePosixPath(rel).stem
            if u != f"host-{stem}":
                v.append(f"{rel}: uid {u!r}, expected host-{stem}")
            pairs = host_literals(text)
            for op, val in pairs:
                if op == "=~" and re.search(r"[|.*+?()\[\]]", val):
                    v.append(f"{rel}: host matcher =~\"{val}\" selects more than one host")
            lits = {val for _, val in pairs}
            if rel in COMPANION_DASHBOARDS:
                want = COMPANION_DASHBOARDS[rel][0]
                if lits != want:
                    v.append(f"{rel}: filters on hosts {sorted(lits)}, COMPANION_DASHBOARDS says {sorted(want)}")
                continue
            if len(lits) != 1:
                v.append(f"{rel}: filters on hosts {sorted(lits)}, expected exactly one")
            for h in lits:
                if h in hosts:
                    v.append(f"{rel} and {hosts[h]} both show host {h}")
                hosts[h] = rel
    for rel in sorted(set(COMPANION_DASHBOARDS) - set(docs)):
        v.append(f"{rel} is in COMPANION_DASHBOARDS but does not exist: remove it")
    return v


def dashboard_hosts_known():
    """425e324: skullsiants was a misspelling baked into a dashboard. A host dashboard's
    host name must also appear somewhere outside the dashboards, the alert rules and
    the module's own docs, i.e. in the inventory or another module."""
    v, n = [], 0
    corpus = ""
    for f in repo_files({"ansible", "security", "s3-backup", "media", "ingress", "memory"}):
        if (REPO / f).suffix in TEXT_SUFFIXES:
            corpus += (REPO / f).read_text(errors="ignore") + "\n"
    for rel, (text, d, _) in dashboard_docs().items():
        if not rel.startswith("servers/"):
            continue
        for h in {val for _, val in host_literals(text)}:
            n += 1
            if not re.search(r"(?<![\w-])" + re.escape(h) + r"(?![\w-])", corpus):
                v.append(f"{rel}: host {h!r} is named nowhere in the inventory, roles or other modules")
    need(v, "host dashboard names", n, 3)
    return v


def suricata_job_selector():
    """#36: Suricata streams are selected by job="suricata", not host="opnsense" (or a host=~ regex)."""
    v, n = [], 0
    for _, _, r in RULES:
        for q in queries(r):
            e = q["model"].get("expr", "")
            if "suricata" in r["uid"] and q["datasourceUid"] == "loki":
                n += 1
                if 'job="suricata"' not in e:
                    v.append(f'{r["uid"]}: Suricata query without job="suricata"')
                if re.search(r'host\s*=~?\s*"opnsense', e):
                    v.append(f"{r['uid']}: Suricata query selects the opnsense host")
    need(v, "Suricata queries", n, 3)
    text = json.dumps(dashboard_docs()["fleet/suricata-alerts.json"][1])
    if re.search(r'host\s*=~?\s*\\*"opnsense', text):
        v.append("suricata-alerts.json selects host=\"opnsense\"")
    return v


# ---------------------------------------------------------------- compose
def compose_files():
    out = {}
    for n in ("docker-compose.yml", "docker-compose.collector.yml"):
        out[n] = yaml.safe_load((MON / n).read_text())
    return out


def compose_ports():
    v, seen, n = [], {}, 0
    for fname, c in compose_files().items():
        for svc, s in c["services"].items():
            if s.get("network_mode") == "host" and any("0.0.0.0" in str(x) for x in (s.get("command") or [])):
                v.append(f"{fname} {svc}: network_mode host with a 0.0.0.0 listener is reachable on every interface")
            for p in s.get("ports", []):
                n += 1
                p = str(p)
                m = re.fullmatch(r"(?:(\S+?):)?(\d+):(\d+)", p)
                if not m:
                    v.append(f"{fname} {svc}: cannot parse port {p}")
                    continue
                bind, host_port = m.group(1) or "", m.group(2)
                if not (bind.startswith("127.0.0.1") or re.fullmatch(r"\$\{\w+:-127\.0\.0\.1\}", bind)):
                    v.append(f"{fname} {svc}: port {p} does not bind to loopback by default")
                if fname == "docker-compose.yml":
                    if host_port in seen:
                        v.append(f"{fname}: host port {host_port} used by {seen[host_port]} and {svc}")
                    seen[host_port] = svc
    for line in (MON / ".env.example").read_text().splitlines():
        m = re.fullmatch(r"([A-Z][A-Z0-9_]*(?:_BIND|LISTEN_ADDRESS))=(.*)", line.strip())
        if m and not m.group(2).startswith(("127.0.0.1", "localhost", "::1")):
            v.append(f".env.example: {m.group(1)}={m.group(2)} does not default to loopback")
    need(v, "published Compose ports", n, 3)
    return v


MUTABLE_TAGS = {"latest", "main", "master", "edge", "nightly", "dev", "develop", "stable", "rolling", "canary"}


def compose_images_pinned():
    v, n = [], 0
    for fname, c in compose_files().items():
        for svc, s in c["services"].items():
            n += 1
            img = s.get("image", "")
            img = re.sub(r"\$\{\w+:?-([^}]*)\}", r"\1", img)  # ${VAR:-image:tag} is its default
            tag = img.rsplit("/", 1)[-1].partition(":")[2]
            if not tag or tag in MUTABLE_TAGS or "$" in img:
                v.append(f"{fname} {svc}: image {s.get('image', '')!r} is not pinned to a version")
    need(v, "Compose services", n, 5)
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


UNIT_HOURS = {"ms": 1 / 3.6e6, "s": 1 / 3600, "m": 1 / 60, "h": 1, "d": 24, "w": 168, "y": 8760}
GO_UNITS = {"ms", "s", "m", "h"}  # time.ParseDuration, which Alloy uses; Loki also takes d, w and y


def duration_hours(text, units=None):
    """Hours in a duration like 168h, 7d or 1h30m, or None when it is not one (or uses a unit
    outside `units`)."""
    t = str(text).strip()
    parts = re.findall(r"(\d+(?:\.\d+)?)(ms|s|m|h|d|w|y)", t)
    if not t or "".join(a + b for a, b in parts) != t or (units and any(b not in units for _, b in parts)):
        return None
    return sum(float(a) * UNIT_HOURS[b] for a, b in parts)


def find_key(obj, key):
    """Every value of `key` anywhere in a parsed YAML document."""
    out = []
    if isinstance(obj, dict):
        for k, val in obj.items():
            if k == key:
                out.append(val)
            out += find_key(val, key)
    elif isinstance(obj, list):
        for val in obj:
            out += find_key(val, key)
    return out


def loki_windows():
    """{where: reject_old_samples_max_age text} for every Loki config the module ships: the
    Compose one and the one the LXC installer writes (the deployed path). Loki defaults to 168h."""
    cfg = yaml.safe_load((MON / "loki/loki-config.yml").read_text())
    out = {"loki/loki-config.yml": cfg.get("limits_config", {}).get("reject_old_samples_max_age", "168h")}
    inst = (MON / "scripts/lxc-install.sh").read_text()
    m = re.search(r"/etc/loki/loki-config\.yml <<EOF\n(.*?)\nEOF\n", inst, re.S)
    if not m:
        raise KeyError("the Loki heredoc in lxc-install.sh")
    body = re.sub(r"\$\{\w+:-([^}]*)\}", r"\1", m.group(1))  # ${VAR:-default} is its default
    body = re.sub(r"\$\{\w+\}", "x", body)
    out["scripts/lxc-install.sh"] = yaml.safe_load(body).get("limits_config", {}).get("reject_old_samples_max_age", "168h")
    return out


def alloy_age_problems(ages, windows):
    """ages {where: text}, windows {where: text}: every Alloy age is a Go duration below every window."""
    v = []
    hw = {}
    for where, w in windows.items():
        h = duration_hours(w)
        if h is None:
            v.append(f"{where}: reject_old_samples_max_age {w!r} is not a duration")
        else:
            hw[where] = h
    for where, age in ages.items():
        if age in (None, ""):
            continue
        h = duration_hours(age, GO_UNITS)
        if h is None:
            v.append(f"{where}: alloy_loki_max_entry_age {age!r} is not a Go duration (h, m, s: Alloy's older_than has no d or w)")
            continue
        for wh, w in hw.items():
            if h >= w:
                v.append(f"{where}: alloy_loki_max_entry_age {age} is not below Loki's {windows[wh]} ({wh})")
    return v


def alloy_age_under_loki_window():
    """perf #39: Alloy drops Docker log lines older than alloy_loki_max_entry_age so Loki does
    not reject the whole batch. The cap is below reject_old_samples_max_age of BOTH Loki configs
    (Compose and the LXC installer, which is what runs), for the role default and for every
    override in the committed inventory. This is the only copy of the check: ansible/tests does
    not repeat it."""
    d = yaml.safe_load((REPO / "ansible/roles/alloy_collector/defaults/main.yml").read_text())
    ages = {"alloy_collector defaults": d["alloy_loki_max_entry_age"]}
    n = 0
    for f in sorted((REPO / "ansible/inventory").rglob("*.y*ml")):
        if f.name.startswith("vault"):
            continue  # encrypted secrets: no age lives there
        for val in find_key(yaml.safe_load(f.read_text()), "alloy_loki_max_entry_age"):
            ages[str(f.relative_to(REPO))] = val
    windows = loki_windows()
    v = alloy_age_problems(ages, windows)
    if not str(ages["alloy_collector defaults"]).strip():
        v.append("the role default alloy_loki_max_entry_age is empty, which disables the drop stage")
    need(v, "Loki configs", len(windows), 2)
    return v


def prometheus_retention():
    """The Prometheus retention default is one value in the Compose file, .env.example and the
    LXC installer. .env.example is the reference; a file that differs is a violation."""
    comp = (MON / "docker-compose.yml").read_text()
    inst = (MON / "scripts/lxc-install.sh").read_text()
    env = (MON / ".env.example").read_text()
    got = {
        "monitoring/docker-compose.yml": re.search(r"storage\.tsdb\.retention\.time=\$\{PROMETHEUS_RETENTION:-([^}]+)\}", comp),
        "monitoring/scripts/lxc-install.sh": re.search(r'local retention="\$\{PROMETHEUS_RETENTION:-([^}]+)\}"', inst),
        "monitoring/.env.example": re.search(r"^PROMETHEUS_RETENTION=(\S+)", env, re.M),
    }
    missing = [k for k, m in got.items() if not m]
    if missing:
        return [f"{k}: no PROMETHEUS_RETENTION default found" for k in missing]
    ref = got["monitoring/.env.example"].group(1)
    found = {(k, f"PROMETHEUS_RETENTION default is {m.group(1)}"): f".env.example says {ref}"
             for k, m in got.items() if m.group(1) != ref}
    return known_split("retention", found)


def compose_limits():
    """Every Compose service has a memory limit (mem_limit or deploy.resources.limits.memory)
    and a healthcheck that is not disabled."""
    found, n = {}, 0
    for fname, c in compose_files().items():
        for svc, s in c["services"].items():
            n += 1
            lim = s.get("mem_limit") or ((s.get("deploy") or {}).get("resources") or {}).get("limits", {}).get("memory")
            hc = s.get("healthcheck")
            if not lim:
                found[(f"monitoring/{fname}", f"service {svc} has no memory limit")] = ""
            if not hc or hc.get("disable"):
                found[(f"monitoring/{fname}", f"service {svc} has no healthcheck")] = ""
    v = known_split("compose_limits", found)
    need(v, "Compose services", n, 5)
    return v


def compose_privilege():
    """No Compose service runs privileged or in the host PID namespace except the ones listed in
    KNOWN_VIOLATIONS."""
    found = {}
    for fname, c in compose_files().items():
        for svc, s in c["services"].items():
            if s.get("privileged") in (True, "true"):
                found[(f"monitoring/{fname}", f"service {svc} runs privileged")] = ""
            if s.get("pid") == "host":
                found[(f"monitoring/{fname}", f"service {svc} shares the host PID namespace")] = ""
    return known_split("compose_privilege", found)


def availability_rendered():
    """The availability rules are rendered by the role; they must render and hold rules, so the
    annotation, label, routing and structure checks above cover them too."""
    n = sum(1 for fname, _, _ in RULES if fname == "rules-availability.yaml.j2")
    v = []
    need(v, "rendered availability rules", n, 1)
    return v


def checker_selftest():
    """The helpers above on inputs written to exercise every branch, so a helper that stops
    rejecting what it must reject fails here instead of silently passing every rule."""
    v = []
    bad = {  # annotation text -> why it must be rejected
        "{{.State.Status}": "unclosed action",
        "ssh {{ $labels.host }": "unclosed action after text",
        "{{ $labels.host }}}} tail": "stray close",
        "{{ $labels.host } {{ $labels.x }}": "action closed by nothing before the next one",
        "{{json .State.Health}}": "json is not a Grafana template function",
        "{{.HostConfig.Memory}}": "bare field",
        "{{ $labels.host | nope }}": "unknown function",
    }
    good = [
        "{{ if $labels.host }}ssh {{ $labels.host }}{{ end }}",
        '{{ printf "%.1f" $values.B.Value }}',
        "{{ $labels.phase | toUpper }}",
        '{{ printf "%.2f" 1.5 }} {{ $value | humanize }}',
        "plain text, no actions and {single braces}",
    ]
    for text, why in bad.items():
        if not annotation_problems(text):
            v.append(f"annotation_problems accepts {text!r} ({why})")
    for text in good:
        if annotation_problems(text):
            v.append(f"annotation_problems rejects the valid {text!r}: {annotation_problems(text)}")
    cases = {"168h": 168, "7d": 168, "1w": 168, "90m": 1.5, "1h30m": 1.5, "30s": 1 / 120}
    for t, h in cases.items():
        if duration_hours(t) is None or abs(duration_hours(t) - h) > 1e-9:
            v.append(f"duration_hours({t!r}) = {duration_hours(t)}, want {h}")
    for t in ("", "h", "168", "7 days", "1h 30m", "-1h", "1x"):
        if duration_hours(t) is not None:
            v.append(f"duration_hours({t!r}) accepted garbage")
    if duration_hours("7d", GO_UNITS) is not None:
        v.append("duration_hours accepts 7d as a Go duration")
    if not alloy_age_problems({"a": "7d"}, {"w": "168h"}):
        v.append("alloy_age_problems accepts a day-unit Alloy age")
    if not alloy_age_problems({"a": "24h"}, {"w": "24h"}):
        v.append("alloy_age_problems accepts an age equal to the window")
    if not alloy_age_problems({"a": "160h"}, {"w": "24h"}):
        v.append("alloy_age_problems accepts an age above the window")
    if alloy_age_problems({"a": "160h", "b": ""}, {"w": "168h"}):
        v.append("alloy_age_problems rejects a valid age")
    uses = dict(metric_uses('count by (host) (node_uname_info) + node_hwmon_temp_celsius{role="x"}'))
    if uses != {"node_uname_info": False, "node_hwmon_temp_celsius": True}:
        v.append(f"metric_uses is wrong: {uses}")
    if not sensors_missing_problems(SENSORS_MISSING.replace("and on (host) (time()", "or on (host) (time()")):
        v.append("sensors_missing_problems accepts an `or` in place of an `and`")
    if not sensors_missing_problems(SENSORS_MISSING.replace("< 300", "< 900")):
        v.append("sensors_missing_problems accepts a 900s freshness window")
    if sensors_missing_problems(SENSORS_MISSING.replace("< 300", "< 120")):
        v.append("sensors_missing_problems rejects a stricter freshness window")
    if cadvisor_problem("container_last_seen", "container_last_seen|x", set()) is None:
        v.append("cadvisor_problem ignores the drop regex")
    if cadvisor_problem("container_memory_working_set_bytes", "", {"memory"}) is None:
        v.append("cadvisor_problem ignores a disabled group")
    if cadvisor_problem("container_memory_working_set_bytes", "x_.+", {"disk"}) is not None:
        v.append("cadvisor_problem rejects a delivered metric")
    return v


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
    check("the checkers reject what they must and accept what they must (self-test)", checker_selftest)
    check("availability rules render and are checked like the committed ones", availability_rendered)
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
    check("Alloy's log age cap is below the reject window of both Loki configs (#39)", alloy_age_under_loki_window)
    check("Prometheus retention default agrees in Compose, .env.example and the installer", prometheus_retention)
    check("every Compose service has a memory limit and a healthcheck", compose_limits)
    check("no Compose service is privileged or shares the host PID namespace", compose_privilege)
    check("installer and Compose Prometheus configs scrape the same jobs", prometheus_jobs_match_installer)
    if fails:
        print(f"{len(fails)} of {checks} check(s) failed")
        return 1
    print(f"all {checks} checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
