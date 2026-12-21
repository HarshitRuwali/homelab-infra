#!/usr/bin/env python3
"""Fail when the bastion docs, roles, playbooks and inventory drift apart.

Standard library only; run from anywhere:

    python3 -I ansible/tests/bastion-docs-test.py

Checks, for the roles bastion, admin_keys and sshd_hardening:
  * every variable in defaults/main.yml has a row in the role README, and every
    row names a variable the defaults define
  * the tags in the bastion README match tasks/main.yml, and every `--tags` token
    shown in a doc is a tag some role of the bastion playbook defines
  * every `ansible-playbook playbooks/<x>.yml` shown in a doc exists, every flag
    shown with it is accepted by ansible-playbook (when it is installed), and
    every `-e name=value` names a variable a role defines
  * the playbooks target the groups the docs say and run the roles, and none is
    in site.yml
  * the example inventory defines the groups, their key-group children, the
    bastion host and the tailnet address variable
  * relative links and #anchors in bastion.md and the role READMEs resolve
  * the mkdocs nav, the fleet index, the playbooks and variables references and
    the module README name the new pieces
  * no em dash (U+2014) in anything the change added
"""
import pathlib
import re
import shutil
import subprocess
import sys

ANSIBLE = pathlib.Path(__file__).resolve().parent.parent
ROLES = ANSIBLE / "roles"
DOC = ANSIBLE / "docs" / "fleet" / "bastion.md"
PLAYBOOKS = {"bastion": "bastions", "ssh-hardening": "ssh_hardened", "admin-keys": "admin_keys_targets"}
ROLE_PREFIX = {"bastion": "bastion_", "admin_keys": "admin_keys_", "sshd_hardening": "sshd_hardening_"}
errors = []


def fail(msg):
    errors.append(msg)


def read(path):
    return pathlib.Path(path).read_text()


def slug(heading):
    """mkdocs toc slug: lowercase, drop punctuation, spaces to hyphens."""
    text = re.sub(r"[`*_]", "", heading.strip().lower())
    text = re.sub(r"[^\w\s-]", "", text)
    return re.sub(r"[\s]+", "-", text).strip("-")


def anchors(path):
    return {slug(m.group(1)) for m in re.finditer(r"^#{1,6} (.+)$", read(path), re.M)}


doc = read(DOC)
readmes = {r: read(ROLES / r / "README.md") for r in ROLE_PREFIX}

# --- variables ------------------------------------------------------------------------
role_vars = {}
for role, prefix in ROLE_PREFIX.items():
    defaults = read(ROLES / role / "defaults" / "main.yml")
    defined = set(re.findall(rf"^({prefix}[a-z0-9_]+):", defaults, re.M))
    role_vars[role] = defined
    rows = set(re.findall(rf"^\| `({prefix}[a-z0-9_]+)` \|", readmes[role], re.M))
    for var in sorted(defined - rows):
        fail(f"roles/{role}/README.md has no table row for {var}")
    for var in sorted(rows - defined):
        fail(f"roles/{role}/README.md documents {var}, which defaults/main.yml does not define")
all_vars = set().union(*role_vars.values())
# Variables read from the inventory rather than defined as defaults.
inventory_vars = {"admin_keys_bastion_tailnet_address", "admin_keys_from", "admin_keys_targets", "bastion_ssh_address"}
for role in ROLE_PREFIX:
    for var in sorted(set(re.findall(rf"`({ROLE_PREFIX[role]}[a-z0-9_]+)`", readmes[role]))):
        if var not in all_vars | inventory_vars and var not in re.findall(
            rf"^({ROLE_PREFIX[role]}[a-z0-9_]+):", read(ROLES / role / "vars" / "main.yml"), re.M
        ):
            fail(f"roles/{role}/README.md names {var}, which nothing defines")

# --- no site addresses in role defaults ---------------------------------------------------------
for role in ROLE_PREFIX:
    for n, line in enumerate(read(ROLES / role / "defaults" / "main.yml").splitlines(), 1):
        if not line.lstrip().startswith("#") and re.search(r"\b\d{1,3}(\.\d{1,3}){3}\b", line):
            fail(f"roles/{role}/defaults/main.yml:{n} has an address ({line.strip()}); site values belong in the inventory")

# --- tags -------------------------------------------------------------------------------
main_tasks = read(ROLES / "bastion" / "tasks" / "main.yml")
code_tags = set(re.findall(r"tags: \[([a-z_]+)\]", main_tasks)) - {"always"}
bastion_readme_tags = set(re.findall(r"^\| `([a-z_]+)` \|", readmes["bastion"].split("## What it does")[1].split("\n## ")[0], re.M))
if code_tags != bastion_readme_tags:
    fail(f"bastion README tags {sorted(bastion_readme_tags)} differ from tasks/main.yml {sorted(code_tags)}")
tailscale_tags = set(re.findall(r"tags: \[([a-z_]+)\]", read(ROLES / "tailscale_node" / "tasks" / "main.yml"))) - {"always"}
header = re.search(r"# Tags, one per concern: (.*?), and\s+# for the second play (.*?) \(", read(ANSIBLE / "playbooks" / "bastion.yml"), re.S)
if not header or set(re.findall(r"[a-z_]+", header.group(1))) != code_tags:
    fail("playbooks/bastion.yml tag comment differs from roles/bastion/tasks/main.yml")
elif not set(re.findall(r"[a-z_]+", header.group(2))) <= tailscale_tags:
    fail("playbooks/bastion.yml names a Tailscale tag the tailscale_node role does not define")

texts = {str(DOC.relative_to(ANSIBLE)): doc}
texts.update({f"roles/{r}/README.md": t for r, t in readmes.items()})
for pb in PLAYBOOKS:
    texts[f"playbooks/{pb}.yml"] = read(ANSIBLE / "playbooks" / f"{pb}.yml")

# The Tailscale join is documented with both of its tags, wherever it is shown.
for rel in ("playbooks/bastion.yml", "inventory/group_vars/bastions/main.yml", "docs/fleet/bastion.md"):
    text = read(ANSIBLE / rel) if rel != "docs/fleet/bastion.md" else doc
    for arg in re.findall(r"--tags[ =]([A-Za-z0-9_,-]+)", text):
        if "join" in arg.split(",") and "install" not in arg.split(","):
            fail(f"{rel} shows --tags {arg}: joining needs install,join (the first run installs Tailscale)")
# A Proxmox CLI line (qm, pct, pvesh) uses --tags for guest tags, not Ansible tags.
PROXMOX_CLI = re.compile(r"^\s*(qm|pct|pvesh)\s")
for rel, text in texts.items():
    ansible_text = "\n".join(ln for ln in text.splitlines() if not PROXMOX_CLI.match(ln))
    for arg in re.findall(r"--tags[ =]([A-Za-z0-9_,-]+)", ansible_text):
        for tag in arg.split(","):
            if tag not in code_tags | tailscale_tags | {"always"}:
                fail(f"{rel} shows --tags {tag}, which no role of bastion.yml defines")

# --- commands shown in the docs -------------------------------------------------------------
ap = shutil.which("ansible-playbook")
accepted = None
if ap:
    help_text = subprocess.run([ap, "--help"], capture_output=True, text=True).stdout
    accepted = set(re.findall(r"(--[a-z][a-z-]+)", help_text)) | set(re.findall(r"(?<![\w-])(-e)\b", help_text))
for rel, text in texts.items():
    for cmd in re.findall(r"ansible-playbook ([^\n]+)", text):
        m = re.match(r"playbooks/([a-z-]+\.yml)", cmd)
        if not m:
            continue
        if not (ANSIBLE / "playbooks" / m.group(1)).is_file():
            fail(f"{rel} shows playbooks/{m.group(1)}, which does not exist")
        if accepted is not None:
            for flag in re.findall(r"(?<![\w-])(--[a-z][a-z-]+)", cmd):
                if flag not in accepted:
                    fail(f"{rel} shows {flag}, which ansible-playbook does not accept")
        for name in re.findall(r"-e ([a-z_]+)=", cmd):
            if name not in all_vars and name != "lan_use_jump_host":
                fail(f"{rel} passes -e {name}=..., which no bastion role defines")
        if "--limit" in cmd:
            for host in re.findall(r"--limit '?([A-Za-z0-9_,:!-]+)", cmd):
                for part in re.split(r"[,:]", host):
                    if part and part not in ("bastion",) and not part.startswith("admin_keys_"):
                        fail(f"{rel} limits to {part}, which is not a bastion host or key group")

# --- playbooks ---------------------------------------------------------------------------------
site = read(ANSIBLE / "playbooks" / "site.yml")
for pb, group in PLAYBOOKS.items():
    text = texts[f"playbooks/{pb}.yml"]
    if not re.search(rf"hosts: {group}\b", text):
        fail(f"playbooks/{pb}.yml does not target {group}")
    if f"{pb}.yml" in site:
        fail(f"site.yml must not include {pb}.yml: it is opt-in")
for pb, role in (("bastion", "bastion"), ("bastion", "tailscale_node"), ("ssh-hardening", "sshd_hardening")):
    if not re.search(rf"^\s+- {role}$", texts[f"playbooks/{pb}.yml"], re.M):
        fail(f"playbooks/{pb}.yml does not run the {role} role")
if "tasks_from: generate" not in texts["playbooks/admin-keys.yml"] or "tasks_from: authorize" not in texts["playbooks/admin-keys.yml"]:
    fail("playbooks/admin-keys.yml must run the generate and authorize parts of admin_keys")
for part in ("generate", "authorize"):
    if not (ROLES / "admin_keys" / "tasks" / f"{part}.yml").is_file():
        fail(f"roles/admin_keys/tasks/{part}.yml is missing")
for role, rdir in ROLE_PREFIX.items():
    for name in re.findall(r"^\s+src: ([A-Za-z0-9_.-]+)", "".join(p.read_text() for p in (ROLES / role / "tasks").glob("*.yml")), re.M):
        if not (ROLES / role / "templates" / name).is_file():
            fail(f"roles/{role} names template {name}, which templates/ does not have")
for name in re.findall(r"import_tasks: ([a-z_.]+)", main_tasks):
    if not (ROLES / "bastion" / "tasks" / name).is_file():
        fail(f"roles/bastion/tasks/main.yml imports missing file {name}")

# --- running from the bastion ------------------------------------------------------------------
extra = read(ANSIBLE / "extra-vars" / "from-bastion.yml")
for needle in ("lan_use_jump_host: false", 'ansible_ssh_private_key_file: ""'):
    if not re.search(rf"^{re.escape(needle)}$", extra, re.M):
        fail(f"extra-vars/from-bastion.yml no longer sets {needle}")
if "-e @extra-vars/from-bastion.yml" not in doc:
    fail("bastion.md must show -e @extra-vars/from-bastion.yml")
for group_file in ("lan_guests", "central"):
    if "lan_use_jump_host" not in read(ANSIBLE / "inventory" / "group_vars" / group_file / "main.yml"):
        fail(f"group_vars/{group_file} no longer reads lan_use_jump_host, so from-bastion.yml does not switch its jump off")
for rel in re.findall(r"-e @([\w./-]+)", doc):
    if not (ANSIBLE / rel).is_file():
        fail(f"bastion.md passes -e @{rel}, which does not exist")

# --- example inventory -----------------------------------------------------------------------------
inv = read(ANSIBLE / "inventory" / "hosts.example.yml")
for group in ("opnsense", "work_vms"):
    if not re.search(rf"^\s+{group}:$", inv, re.M):
        fail(f"hosts.example.yml does not define the excluded group {group}")
if not re.search(r"^\s+bastion_ssh_address: \d", inv, re.M):
    fail("hosts.example.yml does not set bastion_ssh_address on a host")
for group in ("bastions", "ssh_hardened", "admin_keys_targets", "admin_keys_hypervisor", "admin_keys_home_lan",
              "admin_keys_inside", "admin_keys_personal"):
    if not re.search(rf"^\s+{group}:$", inv, re.M):
        fail(f"hosts.example.yml does not define the group {group}")
    if group.startswith("admin_keys_") and group != "admin_keys_targets" and f"`{group}`" not in doc:
        fail(f"bastion.md does not name the key group {group}")
if not re.search(r"^\s+bastion:\n(\s+.+\n)*?\s+pve_vmid: 106", inv, re.M):
    fail("hosts.example.yml has no bastion host with pve_vmid 106")
if "admin_keys_bastion_tailnet_address" not in inv:
    fail("hosts.example.yml does not show admin_keys_bastion_tailnet_address")
group_vars = read(ANSIBLE / "inventory" / "group_vars" / "bastions" / "main.yml")
if "tag:bastion" not in group_vars or "BASTION_TS_AUTHKEY" not in group_vars:
    fail("group_vars/bastions/main.yml must set the tag:bastion tag and read BASTION_TS_AUTHKEY")
if "BASTION_TS_AUTHKEY" not in doc:
    fail("bastion.md must show how the auth key is supplied (BASTION_TS_AUTHKEY)")
if not (ANSIBLE / "inventory" / "group_vars" / "all" / "fleet-access.yml").is_file():
    fail("inventory/group_vars/all/fleet-access.yml is missing")
requirements = read(ANSIBLE / "requirements.yml")
if "ansible.posix" not in requirements:
    fail("requirements.yml must list ansible.posix (the ansible.cfg callback and authorized_key)")

# --- links and anchors --------------------------------------------------------------------------------
for rel, text in texts.items():
    if not rel.endswith(".md"):
        continue
    base = (ANSIBLE / rel).parent
    for target in re.findall(r"\]\(([^)\s]+)\)", text):
        if target.startswith(("http://", "https://", "mailto:")):
            continue
        path, _, frag = target.partition("#")
        dest = (base / path).resolve() if path else (ANSIBLE / rel)
        if not dest.exists():
            fail(f"{rel} links to {target}, which does not exist")
        elif frag and dest.suffix == ".md" and frag not in anchors(dest):
            fail(f"{rel} links to #{frag}, which {dest.name} has no heading for")
    for url in re.findall(r"\]\(https://github\.com/HarshitRuwali/homelab-infra/blob/master/([^)#\s]+)", text):
        if not (ANSIBLE.parent / url).exists():
            fail(f"{rel} links to repository path {url}, which does not exist")

# The step headings the READMEs and playbooks name.
for step in ("step-6-ssh-hardening", "step-7-per-group-keys", "dhcp-reservation", "opnsense-wan-rule", "tailscale-policy", "status"):
    if step not in anchors(DOC):
        fail(f"bastion.md has no heading for #{step}")

# --- the other surfaces ----------------------------------------------------------------------------------
surfaces = {
    "mkdocs.yml": ["fleet/bastion.md"],
    "README.md": ["bastion.yml", "ssh-hardening.yml", "admin-keys.yml", "`bastion`", "`admin_keys`", "`sshd_hardening`", "docs/fleet/bastion.md", "requirements.yml"],
    "docs/fleet/index.md": ["`bastions`", "`ssh_hardened`", "`admin_keys_targets`", "bastion.md"],
    "docs/reference/playbooks.md": ["bastion.yml", "ssh-hardening.yml", "admin-keys.yml", "roles/bastion/README.md",
                                    "roles/admin_keys/README.md", "roles/sshd_hardening/README.md", "BASTION_TS_AUTHKEY"],
    "docs/reference/variables.md": ["roles/bastion/README.md", "roles/admin_keys/README.md", "roles/sshd_hardening/README.md",
                                    "BASTION_TS_AUTHKEY"],
}
for rel, needles in surfaces.items():
    text = read(ANSIBLE / rel)
    for needle in needles:
        if needle not in text:
            fail(f"ansible/{rel} no longer mentions {needle}")
root = read(ANSIBLE.parent / "README.md")
# (the repository README lists modules, not roles: nothing to add there)

# --- no em dash anywhere the change wrote ----------------------------------------------------------------------
paths = [DOC, ANSIBLE / "requirements.yml", ANSIBLE / "inventory" / "hosts.example.yml",
         ANSIBLE / "inventory" / "group_vars" / "all" / "fleet-access.yml", ANSIBLE / "inventory" / "group_vars" / "bastions" / "main.yml",
         ANSIBLE / "tests" / "bastion-test.py", ANSIBLE / "tests" / "bastion-docs-test.py"]
for role in ROLE_PREFIX:
    paths += [p for p in (ROLES / role).rglob("*") if p.is_file()]
paths += [ANSIBLE / "playbooks" / f"{pb}.yml" for pb in PLAYBOOKS]
paths += [ANSIBLE / rel for rel in surfaces]
for p in paths:
    if chr(0x2014) in p.read_text():
        fail(f"{p.relative_to(ANSIBLE)} contains an em dash")

if errors:
    print("FAILED (%d):" % len(errors))
    for e in errors:
        print(" - " + e)
    sys.exit(1)
print("ok: bastion docs, roles, playbooks and inventory agree" + ("" if accepted is not None else " (ansible-playbook flags unchecked: not installed)"))
