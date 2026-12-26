#!/usr/bin/env python3
"""Regression checks for bugs that no other ansible test covers.

Needs python3 with jinja2 and pyyaml; run from anywhere:

    python3 -I ansible/tests/regressions-test.py

  * preflight.yml and force-updates.yml reported "0 pending" when apt-get itself
    failed: the counting commands are run, as written, against a fake apt-get.
  * docker_updates kept a skipped minor release after a run that died between
    its pull and its check, or whose pull failed half way: the rendered script
    is run against a fake docker with images, tags and one container.
  * a role that enables or starts a unit it installs itself fails under --check
    on a host that does not have the unit yet: every such task in every role is
    guarded.
  * alloy_collector gave /var/lib/alloy to the alloy user when Alloy became
    root, not when it stopped being root.
  * tplink_router_poll left its last metrics behind when it was turned off.
  * two guests of the example inventory shared one pve_vmid.
"""
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile

import jinja2
import yaml

ANSIBLE = pathlib.Path(__file__).resolve().parent.parent
errors = []


def check(cond, msg):
    if not cond:
        errors.append(msg)


class Loader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    """Knows no tag, so an encrypted value reads as None."""


Loader.add_multi_constructor("!", lambda loader, suffix, node: None)


def load(path):
    return yaml.load((ANSIBLE / path).read_text(), Loader=Loader)


def flat(tasks, outer=""):
    """(task, every `when` that applies to it) for each task, blocks included."""
    for t in tasks or []:
        when = t.get("when", "")
        when = outer + " | " + (" | ".join(map(str, when)) if isinstance(when, list) else str(when))
        yield t, when
        for k in ("block", "rescue", "always"):
            yield from flat(t.get(k), when)


def executable(path, text):
    path.write_text(text)
    path.chmod(0o755)


# --- pending update counts -------------------------------------------------
def count_commands():
    for book in ("preflight.yml", "force-updates.yml"):
        for play in load("playbooks/" + book):
            for t, _ in flat(play.get("tasks")):
                sh = t.get("ansible.builtin.shell")
                cmd = sh.get("cmd") if isinstance(sh, dict) else sh
                if cmd and "^Inst " in cmd:
                    yield book + ": " + t["name"], cmd


def run_count(cmd, apt):
    with tempfile.TemporaryDirectory() as tmp:
        executable(pathlib.Path(tmp) / "apt-get", "#!/bin/sh\n" + apt)
        return subprocess.run(["/bin/bash", "-c", cmd], env={"PATH": tmp + ":/usr/bin:/bin"},
                              capture_output=True, text=True)


commands = list(count_commands())
check(len(commands) == 3, "expected three counting commands: %r" % [n for n, _ in commands])
for name, cmd in commands:
    for apt, want in (("echo 'Inst a [1] (2)'; echo 'Conf a'; echo 'Inst b [1] (2)'", "2"), ("echo 'Reading...'", "0")):
        r = run_count(cmd, apt)
        check(r.returncode == 0 and r.stdout.strip() == want, "%s: expected %s, got rc=%s %r" % (name, want, r.returncode, r.stdout))
    check(run_count(cmd, "exit 100").returncode != 0, name + ": a failing apt-get still counts as success")

# --- docker_updates: minor-step images ---------------------------------------
# State: {"tags": {image: id}, "versions": {id: version}, "running": id}. `pull`
# moves the tag to $PULL_ID (and then fails with $PULL_FAIL), `up` starts what
# the tag points at. The project has a second container, "web", that always runs.
FAKE_DOCKER = r'''#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
p = os.environ["STATE"]
s = json.load(open(p))
img = "qdrant/qdrant:latest"
last = " ".join(a)
def save(): json.dump(s, open(p, "w"))
if a[0] == "ps":
    if "health=" not in last and "status=" not in last:
        print("web")
        if "-a" in a or not s["stopped"]: print("cid")
elif a[0] == "inspect":
    if "Config.Labels \"com.docker" in last or "com.docker.compose" in last: print("vec|" + os.environ["DIR"] + "|" + os.environ["DIR"] + "/compose.yaml")
    elif "web" in a: print("web:1")
    elif ".Config.Image" in last: print(img)
    elif "image.version" in last: print(s["versions"][s["running"]])
    elif ".Image" in last: print(s["running"])
    else: sys.exit("fake docker: unexpected: " + last)
elif a[0] == "image" and a[1] == "inspect":
    tag = s["tags"][img]
    if "RepoDigests" in last: print(1)
    elif "image.version" in last: print(s["versions"][tag])
    elif ".Id" in last: print(tag)
    else: sys.exit("fake docker: unexpected: " + last)
elif a[0] == "tag":
    s["tags"][a[2]] = a[1]; save()
elif a[0] == "compose":
    if "config" in a: print(json.dumps({"services": {"vec": {"image": img}}}))
    elif "up" in a: s["running"] = s["tags"][img]; save()
    elif "pull" in a:
        s["tags"][img] = os.environ["PULL_ID"]; save()
        sys.exit(1 if os.environ.get("PULL_FAIL") else 0)
'''


def docker_update(tag, pull, pull_fail=False, stopped=False):
    role = ANSIBLE / "roles" / "docker_updates"
    env = jinja2.Environment(undefined=jinja2.StrictUndefined, keep_trailing_newline=True)
    env.filters["ternary"] = lambda c, a, b=None: a if c else b
    with tempfile.TemporaryDirectory() as tmp:
        tmp = pathlib.Path(tmp)
        (tmp / "bin").mkdir()
        (tmp / "compose.yaml").write_text("services: {}")
        executable(tmp / "bin" / "docker", FAKE_DOCKER)
        state = tmp / "state.json"
        state.write_text(json.dumps({"tags": {"qdrant/qdrant:latest": tag}, "running": "id10", "stopped": stopped,
                                     "versions": {"id10": "v1.10.0", "id11": "v1.11.0", "id13": "v1.13.0"}}))
        values = yaml.safe_load((role / "defaults" / "main.yml").read_text())
        values.update(inventory_hostname="h", update_metrics_dir=str(tmp), docker_update_metrics_file="m.prom",
                      docker_update_skip_projects=[], docker_update_prune=False, docker_update_health_wait_seconds=0,
                      docker_update_pull_retry_delay_seconds=0,
                      docker_update_minor_step_images=["qdrant/qdrant:latest"])
        script = env.from_string((role / "templates" / "fleet-docker-update.sh.j2").read_text()).render(**values)
        e = dict(os.environ, PATH=str(tmp / "bin") + ":" + os.environ["PATH"], STATE=str(state), DIR=str(tmp), PULL_ID=pull)
        if pull_fail:
            e["PULL_FAIL"] = "1"
        r = subprocess.run(["bash"], input=script, env=e, capture_output=True, text=True, timeout=60)
        s = json.loads(state.read_text())
        return r.returncode, s["tags"]["qdrant/qdrant:latest"], s["running"], r.stdout + r.stderr


for label, args, want in (
        ("one minor release is applied", ("id10", "id11"), (0, "id11", "id11")),
        ("two minor releases are undone", ("id10", "id13"), (1, "id10", "id10")),
        ("a jump left behind by an interrupted run is undone", ("id13", "id13"), (1, "id10", "id10")),
        ("the same with the container stopped", ("id13", "id13", False, True), (1, "id10", "id10")),
        ("a jump pulled before the pull failed is undone", ("id10", "id13", True), (1, "id10", "id10"))):
    got = docker_update(*args)
    check(got[:3] == want, "docker_updates: %s: expected (rc, tag, running) %r, got %r\n%s" % (label, want, got[:3], got[3]))


# --- check mode --------------------------------------------------------------
def unguarded_units(role_tasks, role_handlers):
    """Names of tasks that enable or start a unit this role installs, with no check-mode guard."""
    tasks = list(flat(role_tasks))
    installs = " ".join(str(t.get(m, "")) + str(t.get("loop", ""))
                        for t, _ in tasks for m in ("ansible.builtin.template", "ansible.builtin.copy") if m in t)
    for t, when in tasks + list(flat(role_handlers)):
        s = t.get("ansible.builtin.systemd") or t.get("ansible.builtin.systemd_service") or t.get("ansible.builtin.service")
        if not isinstance(s, dict) or not s.get("name"):
            continue
        name = str(s["name"])
        unit = name if "." in name else name + ".service"
        if not (s.get("enabled") is True or s.get("state") in ("started", "restarted")):
            continue
        # A package's own unit is there before the role runs.
        if not re.search(r"/etc/systemd/system/(\{\{ item.*)?" + re.escape(unit) + r"(?!\.d)", installs):
            continue
        if "ansible_check_mode" not in when + str(t.get("failed_when", "")):
            yield t["name"]


seen = 0
for role in sorted((ANSIBLE / "roles").iterdir()):
    parts = {k: [t for f in sorted((role / k).glob("*.yml")) for t in (yaml.load(f.read_text(), Loader=Loader) or [])]
             for k in ("tasks", "handlers")}
    bad = list(unguarded_units(parts["tasks"], parts["handlers"]))
    check(not bad, "%s: fails under --check on a new host, needs `when: not ansible_check_mode`: %s" % (role.name, bad))
    if role.name in ("update_metrics", "smart_metrics", "docker_updates", "matrix_webhook"):
        # Without its guards the same role must be reported, or the check above proves nothing.
        stripped = json.loads(json.dumps(parts, default=str).replace("ansible_check_mode", "x"))
        found = list(unguarded_units(stripped["tasks"], stripped["handlers"]))
        check(found, role.name + ": the check-mode scan does not see this role's units")
        seen += len(found)
check(seen >= 8, "the check-mode scan sees only %d unit tasks in the four roles" % seen)

# --- alloy_collector: the storage path goes back when root goes away -----------
tasks = list(flat(load("roles/alloy_collector/tasks/main.yml")))
names = [t.get("name") for t, _ in tasks]
order = ["Remove the cAdvisor root drop-in on non-Docker hosts", "Stop the Alloy that still runs as root",
         "Reclaim the Alloy storage path for the alloy user", "Start Alloy as the alloy user"]
check([n for n in names if n in order] == order, "alloy_collector: expected these tasks in this order: %r" % order)
by = {t.get("name"): (t, w) for t, w in tasks}
missing = ({}, "")
removed = by.get(order[0], missing)[0].get("register")
check(removed and all(removed + " is changed" in by.get(n, missing)[1] for n in order[1:]),
      "alloy_collector: the storage path must be reclaimed when the root drop-in was removed")
stop = by.get(order[1], missing)[0].get("ansible.builtin.systemd", {})
check(stop.get("state") == "stopped" and stop.get("daemon_reload") is True, "alloy_collector: stop with daemon_reload, or the start still runs as root")

# --- tplink_router_poll: nothing left when it is off -----------------------------
# Run for real: the router's name is gone from the inventory, as is the unit.
removal = [t for t in load("roles/tplink_router_poll/tasks/main.yml") if t["name"].startswith("Remove the TP-Link")][0]
check("not" in removal["when"], "tplink_router_poll: the removal must run only where the poller is off")
with tempfile.TemporaryDirectory() as tmp:
    tmp = pathlib.Path(tmp)
    for name in ("tplink-router-blr.prom", "smart.prom"):
        (tmp / name).write_text("x 1\n")
    tasks = [t for t in removal["block"] if "metrics" in t["name"]]
    (tmp / "play.yml").write_text(yaml.safe_dump([{
        "hosts": "localhost", "connection": "local", "gather_facts": False,
        "vars": {"tplink_router_poll_name": "", "alloy_textfile_dir": str(tmp),
                 "tplink_router_poll_textfile": load("roles/tplink_router_poll/defaults/main.yml")["tplink_router_poll_textfile"]},
        "tasks": tasks}]))
    (tmp / "ansible.cfg").write_text("")
    r = subprocess.run(["ansible-playbook", "-i", "localhost,", str(tmp / "play.yml")], capture_output=True, text=True,
                       timeout=120, env=dict(os.environ, ANSIBLE_CONFIG=str(tmp / "ansible.cfg")))
    left = sorted(p.name for p in tmp.glob("*.prom"))
    check(tasks and r.returncode == 0 and left == ["smart.prom"],
          "tplink_router_poll: turning it off must remove its metrics file and no other, left: %s\n%s" % (left, r.stdout + r.stderr))

# --- example inventory: one id, one guest ------------------------------------------
vmids = {}


def collect(group):
    for host, v in ((group or {}).get("hosts") or {}).items():
        if isinstance(v, dict) and "pve_vmid" in v:
            vmids.setdefault(v["pve_vmid"], set()).add(host)
    for child in ((group or {}).get("children") or {}).values():
        collect(child)


collect(load("inventory/hosts.example.yml")["all"])
check(len(vmids) >= 5, "too few pve_vmid values found: %r" % vmids)
check(all(len(h) == 1 for h in vmids.values()), "guests share a pve_vmid: %r" % {k: sorted(v) for k, v in vmids.items() if len(v) > 1})

if errors:
    print("FAIL")
    for e in errors:
        print("  -", e)
    sys.exit(1)
print("ok: ansible regressions")
