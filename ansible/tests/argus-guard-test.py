#!/usr/bin/env python3
"""Test roles/argus_guard, playbooks/argus-guard.yml and their docs.

Standard library only; run from anywhere:

    python3 -I ansible/tests/argus-guard-test.py

Nothing here touches a host: no SSH, no playbook run, nothing installed. The
static checks read the role's YAML and templates as text. When ansible-core is
installed, the test also renders the role's templates over the example inventory
with Ansible's own templating (in a child process started with the interpreter
behind the `ansible` command, so this file itself needs no third-party module)
and loads the rendered config into argus-act; without ansible-core that part is
skipped and says so (it fails instead when CI is set).

Checks:
  * sudoers: the drop-in allows exactly `argus ALL=(root) NOPASSWD:
    /usr/local/sbin/argus-act` (no ALL command, no wildcard, no other user, no
    negation), is root-owned 0440, and is installed with `validate: visudo -cf %s`
  * argus-act is installed from files/argus-act as root:root 0755; the config
    is root 0600 and validated as JSON; the config and state directories are
    root 0700; the Matrix and Tailscale token files are never written, only
    kept root 0600 when they exist
  * the guests tailnet-join may join come from `tailscale_nodes`, with their
    type, name and tags
  * the argus user is a system user with its own home (0750), no supplementary
    group (groups "" and append false), and a privileged group fails the run
  * the gateway unit runs as argus, is installed only when
    argus_guard_gateway_unit is true (default false), and is never enabled or
    started by the role; it sets no namespace or NoNewPrivileges option that
    would break sudo
  * the approval watcher runs `argus-act watch`, only with a token file, and is
    the one unit the role starts
  * the playbook targets `bastions` with the role, its tag comment matches
    tasks/main.yml, and it is not in site.yml
  * every default has a row in docs/reference/variables.md and the reverse; no
    site address in the defaults
  * the guide names every argus-act action, the approval flow, the files and
    modes, the apply commands and the cutover with its rollback; it is in the
    mkdocs nav and linked from bastion.md; every playbook and flag it shows
    exists; its relative links and anchors resolve
  * rendered (when ansible-core is installed): the config over the example
    inventory has the right host classes, guests and protected ids, and
    argus-act loads it and decides as the policy says; the preflight passes
    with the Matrix settings and fails without them; sudoers and unit render
  * no em dash (U+2014) in anything the change added
"""
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

sys.dont_write_bytecode = True
ANSIBLE = pathlib.Path(__file__).resolve().parent.parent
ROLE = ANSIBLE / "roles" / "argus_guard"
PLAYBOOK = ANSIBLE / "playbooks" / "argus-guard.yml"
GUIDE = ANSIBLE / "docs" / "fleet" / "argus-guard.md"
PROGRAM = ROLE / "files" / "argus-act"
PREFIX = "argus_guard_"


# ==============================================================================================
# Render mode: run by the test itself under ansible-core's interpreter.
# ==============================================================================================
def render_mode(out_dir):
    import yaml
    from ansible.inventory.manager import InventoryManager
    from ansible.parsing.dataloader import DataLoader
    from ansible.template import Templar, trust_as_template
    from ansible.vars.manager import VariableManager

    out = pathlib.Path(out_dir)
    inv = out / "inventory"
    (inv / "group_vars").mkdir(parents=True)
    example = (ANSIBLE / "inventory" / "hosts.example.yml").read_text()
    nodes = "    tailscale_nodes:\n      hosts:"
    assert nodes + " {}\n" in example
    (inv / "hosts.yml").write_text(example.replace(
        nodes + " {}\n", nodes + "\n        monitor-lxc: {tailscale_node_tags: ['tag:app'], tailscale_node_hostname: monitor}\n"
        "        sec-dns: {}\n"))
    for group_dir in (ANSIBLE / "inventory" / "group_vars").iterdir():
        if group_dir.is_dir():
            (inv / "group_vars" / group_dir.name).mkdir()
            for f in group_dir.glob("*.yml"):
                if f.name != "vault.yml":
                    shutil.copy(f, inv / "group_vars" / group_dir.name / f.name)

    def trust_all(obj):
        if isinstance(obj, str):
            return trust_as_template(obj)
        if isinstance(obj, list):
            return [trust_all(o) for o in obj]
        if isinstance(obj, dict):
            return {k: trust_all(v) for k, v in obj.items()}
        return obj

    loader = DataLoader()
    inventory = InventoryManager(loader=loader, sources=[str(inv / "hosts.yml")])
    vm = VariableManager(loader=loader, inventory=inventory)
    hostvars = {n: vm.get_vars(host=inventory.hosts[n]) for n in inventory.hosts}

    def role_vars(role, kind):
        p = ANSIBLE / "roles" / role / kind / "main.yml"
        return (loader.load_from_file(str(p)) or {}) if p.exists() else {}

    def templar(host, **over):
        v = {}
        v.update(role_vars("bastion", "defaults"))
        v.update(role_vars("argus_guard", "defaults"))
        v.update(hostvars[host])
        v.update(role_vars("bastion", "vars"))
        v.update(role_vars("argus_guard", "vars"))
        v.update(over)
        v["hostvars"] = hostvars
        v["inventory_hostname"] = host
        return Templar(loader=loader, variables=trust_all(v))

    host = "bastion"
    t = templar(host)
    result = {"templates": {}, "values": {}, "preflight": {}}
    for name in ("config.json.j2", "sudoers.j2", "hermes-gateway-argus.service.j2", "argus-act-watch.service.j2"):
        result["templates"][name] = t.template(trust_as_template((ROLE / "templates" / name).read_text()))
    result["ssh_config"] = t.template(trust_as_template((ANSIBLE / "roles" / "bastion" / "templates" / "ssh_config.j2").read_text()))
    for var in ("argus_guard_mutate", "argus_guard_read_only", "argus_guard_forbidden", "argus_guard_guests",
                "argus_guard_protected", "argus_guard_tailnet_guests", "argus_guard_hypervisor", "argus_guard_monitor_ct", "argus_guard_fleet_user"):
        result["values"][var] = t.template(trust_as_template("{{ %s }}" % var))
    tasks = yaml.safe_load((ROLE / "tasks" / "preflight.yml").read_text())

    def holds(tpl):
        return all(bool(tpl.template(trust_as_template("{{ %s }}" % c))) for task in tasks
                   for c in task["ansible.builtin.assert"]["that"])

    result["preflight"]["example"] = holds(t)
    result["preflight"]["no_owner"] = holds(templar(host, argus_guard_owner=""))
    result["preflight"]["display_name_owner"] = holds(templar(host, argus_guard_owner="owner"))
    result["preflight"]["silence_5h"] = holds(templar(host, argus_guard_silence_max_hours=5))
    result["preflight"]["bad_tag"] = holds(templar(host, argus_guard_tailnet_guests={"103": {"hostname": "a", "tags": ["app"]}}))
    result["preflight"]["agent_is_fleet_user"] = holds(templar(host, argus_guard_user=hostvars[host].get("bastion_admin_user", "admin"),
                                                              argus_guard_fleet_user=hostvars[host].get("bastion_admin_user", "admin")))
    (out / "render.json").write_text(json.dumps(result, default=str))


if len(sys.argv) == 3 and sys.argv[1] == "--render":
    render_mode(sys.argv[2])
    sys.exit(0)


# ==============================================================================================
# The test.
# ==============================================================================================
errors = []
checks = 0


def check(cond, msg):
    global checks
    checks += 1
    if not cond:
        errors.append(msg)


def read(path):
    return pathlib.Path(path).read_text()


def slug(heading):
    text = re.sub(r"[`*_]", "", heading.strip().lower())
    text = re.sub(r"[^\w\s-]", "", text)
    return re.sub(r"[\s]+", "-", text).strip("-")


def anchors(path):
    return {slug(m.group(1)) for m in re.finditer(r"^#{1,6} (.+)$", read(path), re.M)}


def task_block(text, name):
    """The text of the task called `name` in a tasks file, up to the next task."""
    m = re.search(r"^- name: %s\n(.*?)(?=^- name: |\Z)" % re.escape(name), text, re.S | re.M)
    return m.group(1) if m else ""


loader = importlib.machinery.SourceFileLoader("argus_act", str(PROGRAM))
spec = importlib.util.spec_from_loader("argus_act", loader)
act = importlib.util.module_from_spec(spec)
loader.exec_module(act)

defaults_text = read(ROLE / "defaults" / "main.yml")
defaults = dict(re.findall(r"^(%s[a-z0-9_]+): ?(.*)$" % PREFIX, defaults_text, re.M))

# --- sudoers -----------------------------------------------------------------------------------
sudoers = read(ROLE / "templates" / "sudoers.j2")
rules = [ln for ln in sudoers.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
check(rules == ["{{ argus_guard_user }} ALL=(root) NOPASSWD: {{ argus_guard_program }}"],
      "the sudoers drop-in must hold exactly one rule for argus_guard_user and argus_guard_program: %r" % rules)
check(defaults.get("argus_guard_user") == "argus" and defaults.get("argus_guard_program") == "/usr/local/sbin/argus-act",
      "the sudoers rule must name argus and /usr/local/sbin/argus-act by default: %r" % defaults)
for rule in rules:
    command = rule.split("NOPASSWD:", 1)[-1]
    check("ALL" not in command and "*" not in command and "!" not in rule and "," not in command,
          "the sudoers command must be argus-act alone, no ALL, wildcard, list or negation: %r" % rule)
tasks_sudoers = read(ROLE / "tasks" / "sudoers.yml")
check(re.search(r"^\s+validate: visudo -cf %s$", tasks_sudoers, re.M) is not None, "the sudoers drop-in must be installed with validate: visudo -cf %s")
check(re.search(r'^\s+mode: "0440"$', tasks_sudoers, re.M) and re.search(r"^\s+owner: root$", tasks_sudoers, re.M),
      "the sudoers drop-in must be root 0440")
check("argus_guard_sudoers_file: /etc/sudoers.d/argus-act" in read(ROLE / "vars" / "main.yml"),
      "the drop-in goes to /etc/sudoers.d/argus-act")
check(not re.search(r"argus_guard_sudoers_file|/etc/sudoers", "".join(read(p) for p in (ROLE / "tasks").glob("*.yml") if p.name != "sudoers.yml")),
      "only tasks/sudoers.yml may write a sudoers file")

# --- program, config, state, token -----------------------------------------------------------------
program = read(ROLE / "tasks" / "program.yml")
install = task_block(program, "Install argus-act")
check(re.search(r"src: argus-act\n", install) and "dest: \"{{ argus_guard_program }}\"" in install
      and "owner: root" in install and "group: root" in install and 'mode: "0755"' in install,
      "argus-act must be installed from files/argus-act as root:root 0755:\n" + install)
check(os.access(PROGRAM, os.X_OK) and read(PROGRAM).startswith("#!/usr/bin/python3 -I\n"),
      "files/argus-act must be executable with an isolated python3 shebang")
config = task_block(program, "Write the configuration")
check("src: config.json.j2" in config and 'mode: "0600"' in config and "owner: root" in config
      and "validate: /usr/bin/python3 -I -m json.tool %s" in config, "the config must be root 0600 and validated:\n" + config)
dirs = task_block(program, "Create the configuration and state directories")
check('mode: "0700"' in dirs and "owner: root" in dirs and "argus_guard_config_dir" in dirs and "argus_guard_state_dir" in dirs,
      "the config and state directories must be root 0700")
token = task_block(program, "Keep the Matrix token file root-only")
check('mode: "0600"' in token and "owner: root" in token and "when: argus_guard_token.stat.exists" in token
      and "ansible.builtin.file:" in token, "the token file must only get root 0600, and only when it exists:\n" + token)
token = task_block(program, "Keep the Tailscale token file root-only")
check('mode: "0600"' in token and "owner: root" in token and "when: argus_guard_tailscale_token.stat.exists" in token
      and "ansible.builtin.file:" in token, "the Tailscale token file must only get root 0600, and only when it exists:\n" + token)
all_tasks = "".join(read(p) for p in (ROLE / "tasks").glob("*.yml"))
for m in re.finditer(r"(ansible\.builtin\.(?:copy|template|lineinfile|blockinfile)):\n(.*?)(?=^- name: |\Z)", all_tasks, re.S | re.M):
    check("argus_guard_token_file" not in m.group(2) and "argus_guard_tailscale_token_file" not in m.group(2),
          "no task may write a token file: %s" % m.group(2))
check(re.search(r"(?i)token|secret|password", read(ROLE / "templates" / "config.json.j2").replace("token_file", "")
                .replace("No secrets", "").replace("the Matrix token is in", "")) is None,
      "the config template must carry no secret")
check(act.CONFIG_PATH == "/etc/argus-act/config.json" and defaults.get("argus_guard_config_dir") == "/etc/argus-act",
      "argus-act reads the file the role writes")
keys = set(re.findall(r'^\s+"([a-z_]+)":', read(ROLE / "templates" / "config.json.j2"), re.M)) - {"mutate", "read_only", "forbidden",
                                                                                                   "same_action_per_hour", "mutations_per_hour", "requests_per_hour"}
check(set(act.CONFIG_KEYS) <= keys, "the config template lacks keys argus-act requires: %r" % (set(act.CONFIG_KEYS) - keys))

# --- the user ------------------------------------------------------------------------------------------
user = read(ROLE / "tasks" / "user.yml")
create = task_block(user, "Create the agent's user")
check('groups: ""' in create and "append: false" in create and "system: true" in create and "create_home: true" in create,
      "the argus user must be a system user with its own home and no supplementary group:\n" + create)
check(not re.search(r"\b(sudo|adm|wheel)\b", create), "the argus user must not be put in sudo, adm or wheel")
check('mode: "0750"' in task_block(user, "Keep the agent's home private"), "the argus home must be 0750")
guard = task_block(user, "Refuse a privileged group on the agent's user")
check("'sudo'" in guard and "'adm'" in guard and "argus_guard_groups.rc == 0" in guard,
      "a sudo or adm membership must fail the run")
check(defaults.get("argus_guard_home") == '"/home/{{ argus_guard_user }}"' and defaults.get("argus_guard_shell") == "/bin/bash",
      "home /home/argus and shell /bin/bash by default")

# --- the gateway unit ------------------------------------------------------------------------------------
unit = read(ROLE / "templates" / "hermes-gateway-argus.service.j2")
directives = [ln for ln in unit.splitlines() if ln and not ln.startswith("#")]
check("User={{ argus_guard_user }}" in directives and "Group={{ argus_guard_user }}" in directives, "the gateway unit runs as argus")
for opt in ("NoNewPrivileges", "ProtectSystem", "ProtectHome", "PrivateTmp", "PrivateUsers", "RestrictSUIDSGID", "CapabilityBoundingSet"):
    check(not any(d.startswith(opt + "=") for d in directives), "the gateway unit must not set %s (it would break sudo or argus-act)" % opt)
gateway = read(ROLE / "tasks" / "gateway.yml")
check("when: argus_guard_gateway_unit | bool" in gateway and defaults.get("argus_guard_gateway_unit") == "false",
      "the gateway unit is installed only when argus_guard_gateway_unit is true, false by default")
others = "".join(read(p) for p in (ROLE / "tasks").glob("*.yml") if p.name != "watch.yml")
check(not re.search(r"enabled:|state: started|state: restarted", others), "only tasks/watch.yml may enable or start a unit")

# --- the approval watcher ----------------------------------------------------------------------------------
watch_unit = read(ROLE / "templates" / "argus-act-watch.service.j2")
directives = [ln for ln in watch_unit.splitlines() if ln and not ln.startswith("#")]
check("ExecStart={{ argus_guard_program }} watch" in directives and "Restart=always" in directives
      and not any(d.startswith(("User=", "EnvironmentFile=")) for d in directives), "the watcher runs argus-act watch as root, and is kept running")
watch = read(ROLE / "tasks" / "watch.yml")
for name in ("Install the approval watcher", "Run the approval watcher"):
    block = task_block(watch, name)
    check("argus_guard_watch | bool" in block and "argus_guard_watch_token.stat.exists" in block, "%s only when it is on and the token file exists" % name)
check("not ansible_check_mode" in task_block(watch, "Run the approval watcher"), "check mode must not start a unit that is not installed")
check("gateway" not in watch, "tasks/watch.yml must leave the gateway alone")
check(defaults.get("argus_guard_watch") == "true", "the watcher is on by default")
check(program.count("notify: Restart the approval watcher") == 2, "a new program or configuration restarts the watcher")

# --- playbook --------------------------------------------------------------------------------------------
pb = read(PLAYBOOK)
check(re.search(r"^  hosts: bastions$", pb, re.M) and re.search(r"^    - argus_guard$", pb, re.M) and "become: true" in pb,
      "playbooks/argus-guard.yml must apply argus_guard to bastions with become")
check("argus-guard.yml" not in read(ANSIBLE / "playbooks" / "site.yml"), "site.yml must not include argus-guard.yml")
code_tags = set(re.findall(r"tags: \[([a-z_]+)\]", read(ROLE / "tasks" / "main.yml"))) - {"always"}
m = re.search(r"# Tags, one per concern: ([a-z_, ]+)\.", pb)
check(m and set(re.findall(r"[a-z_]+", m.group(1))) == code_tags, "the playbook's tag comment differs from tasks/main.yml %r" % code_tags)
for name in re.findall(r"import_tasks: ([a-z_.]+)", read(ROLE / "tasks" / "main.yml")):
    check((ROLE / "tasks" / name).is_file(), "tasks/main.yml imports missing %s" % name)
for name in re.findall(r"^\s+src: ([A-Za-z0-9_.-]+)$", all_tasks, re.M):
    check((ROLE / "templates" / name).is_file() or (ROLE / "files" / name).is_file(), "a task names %s, which the role lacks" % name)

# --- variables --------------------------------------------------------------------------------------------
variables = read(ANSIBLE / "docs" / "reference" / "variables.md")
rows = set(re.findall(r"^\| `(%s[a-z0-9_]+)` \|" % PREFIX, variables, re.M))
for var in sorted(set(defaults) - rows):
    check(False, "docs/reference/variables.md has no row for %s" % var)
for var in sorted(rows - set(defaults)):
    check(False, "docs/reference/variables.md documents %s, which defaults/main.yml does not define" % var)
for n, line in enumerate(defaults_text.splitlines(), 1):
    if not line.lstrip().startswith("#"):
        check(not re.search(r"\b\d{1,3}(\.\d{1,3}){3}\b", line), "defaults/main.yml:%d has an address; site values go in the inventory" % n)
example = read(ANSIBLE / "inventory" / "hosts.example.yml")
for var in ("argus_guard_owner", "argus_guard_urgent_room", "argus_guard_homeserver"):
    check(re.search(r"^\s+%s: " % var, example, re.M), "hosts.example.yml must show %s (required, no default)" % var)

# --- the guide ------------------------------------------------------------------------------------------------
guide = read(GUIDE)
for name in list(act.SPECS) + ["request", "approved", "wait", "pending", "watch"]:
    check(re.search(r"`(sudo argus-act |argus-act )?%s[ `]" % re.escape(name), guide), "the guide does not document the action %s" % name)
for needle in ("approve <id>", "/etc/sudoers.d/argus-act", "/etc/argus-act/config.json", "/etc/argus-act/matrix.env",
               "/etc/argus-act/tailscale.env", "TAILSCALE_API_TOKEN",
               "/var/lib/argus-act", "/usr/local/sbin/argus-act", "SYSLOG_IDENTIFIER=argus-act", "hermes-gateway-argus.service",
               "argus_guard_gateway_unit", "argus-act-watch.service", "argus_guard_watch", "SOUL.md", "matrix-alerts", "infra-triage-watchdog", "pyvenv.cfg", "--dry-run",
               "visudo -cf"):
    check(needle in guide, "the guide does not mention %s" % needle)
heads = anchors(GUIDE)
for head in ("cutover-runbook", "rollback", "approval", "what-argus-act-allows", "files-and-modes", "logging", "apply"):
    check(head in heads, "the guide has no heading for #%s (has %r)" % (head, sorted(heads)))
for cmd in ("ansible-playbook playbooks/argus-guard.yml -e @extra-vars/from-bastion.yml --check --diff",
            "ansible-playbook playbooks/argus-guard.yml -e @extra-vars/from-bastion.yml\n"):
    check(cmd in guide, "the guide must show: %s" % cmd.strip())
ap = shutil.which("ansible-playbook")
accepted = None
if ap:
    help_text = subprocess.run([ap, "--help"], capture_output=True, text=True).stdout
    accepted = set(re.findall(r"(--[a-z][a-z-]+)", help_text))
docs = {"docs/fleet/argus-guard.md": guide, "docs/fleet/bastion.md": read(ANSIBLE / "docs" / "fleet" / "bastion.md"),
        "playbooks/argus-guard.yml": pb, "roles/argus_guard/README.md": read(ROLE / "README.md")}
for rel, text in docs.items():
    for cmd in re.findall(r"ansible-playbook ([^\n]+)", text):
        m = re.match(r"playbooks/([a-z-]+\.yml)", cmd)
        if m:
            check((ANSIBLE / "playbooks" / m.group(1)).is_file(), "%s shows playbooks/%s, which does not exist" % (rel, m.group(1)))
            for flag in re.findall(r"(?<![\w-])(--[a-z][a-z-]+)", cmd) if accepted is not None else []:
                check(flag in accepted, "%s shows %s, which ansible-playbook does not accept" % (rel, flag))
    # A command line: `sudo argus-act ...`, `sudo /usr/local/sbin/argus-act ...` or `argus-act ...` in backticks.
    shown = r"(?:sudo (?:/usr/local/sbin/)?argus-act|`argus-act)"
    for flag in re.findall(shown + r" (--[a-z-]+)", text):
        check(flag in ("--dry-run", "--help"), "%s shows argus-act %s, which argus-act does not take" % (rel, flag))
    for action in re.findall(shown + r" (?:--dry-run )?([a-z][a-z-]*)", text):
        check(action in act.SPECS or action in ("request", "approved", "wait", "pending", "watch"), "%s shows argus-act %s, which is no action" % (rel, action))
    for rel_e in re.findall(r"-e @([\w./-]+)", text):
        check((ANSIBLE / rel_e).is_file(), "%s passes -e @%s, which does not exist" % (rel, rel_e))
    if rel.endswith(".md"):
        base = (ANSIBLE / rel).parent
        for target in re.findall(r"\]\(([^)\s]+)\)", text):
            if target.startswith(("http://", "https://", "mailto:")):
                continue
            path, _, frag = target.partition("#")
            dest = (base / path).resolve() if path else (ANSIBLE / rel)
            check(dest.exists(), "%s links to %s, which does not exist" % (rel, target))
            if dest.exists() and frag and dest.suffix == ".md":
                check(frag in anchors(dest), "%s links to #%s, which %s has no heading for" % (rel, frag, dest.name))
        for url in re.findall(r"\]\(https://github\.com/HarshitRuwali/homelab-infra/blob/master/([^)#\s]+)", text):
            check((ANSIBLE.parent / url).exists(), "%s links to repository path %s, which does not exist" % (rel, url))
check("argus-guard.md" in docs["docs/fleet/bastion.md"], "bastion.md must link the Argus guide")
check("fleet/argus-guard.md" in read(ANSIBLE / "mkdocs.yml"), "mkdocs.yml nav must list fleet/argus-guard.md")
for rel, needles in {"README.md": ["argus-guard.yml", "`argus_guard`"],
                     "docs/reference/playbooks.md": ["argus-guard.yml", "argus-guard.md"],
                     "docs/reference/variables.md": ["## Argus guard"]}.items():
    for needle in needles:
        check(needle in read(ANSIBLE / rel), "ansible/%s does not mention %s" % (rel, needle))

# --- rendered, through ansible-core --------------------------------------------------------------------------
rendered = False
exe = shutil.which("ansible")
interpreter = ""
if exe:
    shebang = pathlib.Path(exe).read_text().splitlines()[0]
    interpreter = shebang[2:].strip() if shebang.startswith("#!") else ""
if interpreter and os.path.exists(interpreter):
    with tempfile.TemporaryDirectory() as tmp:
        tmp = pathlib.Path(tmp)
        r = subprocess.run([interpreter, "-I", __file__, "--render", str(tmp)], capture_output=True, text=True)
        check(r.returncode == 0, "rendering with ansible-core failed:\n" + r.stdout[-2000:] + r.stderr[-3000:])
        if r.returncode == 0:
            rendered = True
            res = json.loads((tmp / "render.json").read_text())
            v = res["values"]
            check(v["argus_guard_hypervisor"] == "hypervisor-01", "the hypervisor is the admin_keys_hypervisor host: %r" % v["argus_guard_hypervisor"])
            check(v["argus_guard_read_only"] == ["bastion", "hypervisor-01"], "read-only: %r" % v["argus_guard_read_only"])
            check("hypervisor-01" not in v["argus_guard_mutate"] and "bastion" not in v["argus_guard_mutate"]
                  and "sec-dns" in v["argus_guard_mutate"] and "monitor-lxc" in v["argus_guard_mutate"], "mutate: %r" % v["argus_guard_mutate"])
            check(str(v["argus_guard_monitor_ct"]) == "103", "the monitoring container is CT 103: %r" % v["argus_guard_monitor_ct"])
            g = v["argus_guard_guests"]
            check(g.get("103", {}).get("type") == "lxc" and g.get("110", {}).get("type") == "qemu" and g.get("111", {}).get("type") == "lxc",
                  "guest types from the lxc and vm groups: %r" % g)
            check(v["argus_guard_protected"] == [106], "the bastion's VM id is protected: %r" % v["argus_guard_protected"])
            check(v["argus_guard_tailnet_guests"] == {"103": {"type": "lxc", "name": "monitor-lxc", "hostname": "monitor", "tags": ["tag:app"]}},
                  "tailnet guests are the tailscale_nodes with an id and tags: %r" % v["argus_guard_tailnet_guests"])
            p = res["preflight"]
            check(p["example"] is True, "the preflight must pass on the example inventory: %r" % p)
            check(not p["bad_tag"], "the preflight must stop a tag argus-act would refuse: %r" % p)
            check(not p["no_owner"] and not p["display_name_owner"] and not p["silence_5h"] and not p["agent_is_fleet_user"],
                  "the preflight must stop an empty or non-MXID owner, a 5 h silence and argus being the fleet user: %r" % p)
            sud = res["templates"]["sudoers.j2"]
            check([ln for ln in sud.splitlines() if ln and not ln.startswith("#")] == ["argus ALL=(root) NOPASSWD: /usr/local/sbin/argus-act"],
                  "rendered sudoers rule: %r" % sud)
            check("User=argus\n" in res["templates"]["hermes-gateway-argus.service.j2"], "the rendered unit runs as argus")
            check("ExecStart=/usr/local/sbin/argus-act watch\n" in res["templates"]["argus-act-watch.service.j2"], "the rendered watcher")
            # The rendered config, loaded and used by argus-act itself.
            cfg = json.loads(res["templates"]["config.json.j2"])
            (tmp / "state").mkdir()
            (tmp / "ssh_config").write_text(res["ssh_config"])
            cfg.update(state_dir=str(tmp / "state"), ssh_config=str(tmp / "ssh_config"))
            (tmp / "config.json").write_text(json.dumps(cfg))
            cfg = act.load_config(str(tmp / "config.json"), strict=False)
            check(cfg["local_host"] == "bastion" and cfg["fleet_user"] == "admin" and cfg["callers"] == ["argus"],
                  "rendered config basics: %r" % {k: cfg[k] for k in ("local_host", "fleet_user", "callers")})
            ran = []

            def fake(step):
                ran.append(step)
                return 0, ""

            def decide(*argv):
                rt = act.Runtime(cfg, "argus", execute=fake, matrix=object(), log=lambda line: None, now=lambda: 1.8e9,
                                 out=open(os.devnull, "w"), strict=False)
                with open(os.devnull, "w") as dn:
                    stderr, sys.stderr = sys.stderr, dn
                    try:
                        return act.guarded(rt, list(argv))
                    finally:
                        sys.stderr = stderr

            for argv, code in ((("restart", "sec-dns", "unbound"), 0), (("restart", "hypervisor-01", "pveproxy"), 4),
                               (("apt-clean", "bastion"), 4), (("status", "hypervisor-01", "pveproxy"), 0),
                               (("df", "bastion"), 0), (("guest-restart", "103"), 0), (("guest-restart", "106"), 4),
                               (("guest-restart", "999"), 3), (("restart", "router-01", "x"), 3),
                               (("playbook-check", "sec-dns", "update-metrics.yml"), 0)):
                got = decide("--dry-run", *argv)
                check(got == code, "rendered config: %s gave %s, expected %s" % (" ".join(argv), got, code))
            check(not ran, "dry runs ran something")
else:
    if os.environ.get("CI"):
        check(False, "rendering needs ansible-core (no `ansible` on PATH) and CI is set")
    print("SKIPPED render: no ansible-core interpreter (the `ansible` command) found")

# --- no em dash -------------------------------------------------------------------------------------------------
paths = [p for p in ROLE.rglob("*") if p.is_file()] + [PLAYBOOK, GUIDE, pathlib.Path(__file__), ANSIBLE / "tests" / "argus-act-test.py"]
paths += [ANSIBLE / rel for rel in ("docs/fleet/bastion.md", "docs/reference/variables.md", "docs/reference/playbooks.md",
                                    "README.md", "mkdocs.yml", "inventory/hosts.example.yml")]
for p in paths:
    check(chr(0x2014) not in p.read_text(), "%s contains an em dash" % p.relative_to(ANSIBLE))

if errors:
    print("FAILED (%d of %d checks):" % (len(errors), checks))
    for e in errors:
        print(" - " + e)
    sys.exit(1)
print("ok: argus_guard role, playbook and docs, %d checks%s" % (checks, "" if rendered else " (render skipped)"))
