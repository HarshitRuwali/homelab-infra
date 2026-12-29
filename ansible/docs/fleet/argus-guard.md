# Argus's action limits (argus-act)

Argus, the infra agent on the [bastion](bastion.md), triages alerts and fixes
small things. Today it runs as the owner's login user, which has passwordless
sudo and owns the fleet keys, so whatever its instructions say, it can do
anything the owner can. This page describes the guard that does not depend on
those instructions:

- Argus runs as its own user, `argus`, with no sudo group and no fleet key.
- It acts on the fleet only through one root-owned program,
  `/usr/local/sbin/argus-act`, the only command its sudoers entry allows.
- argus-act holds the access (it runs ssh as the fleet user), checks each action
  against a root-only policy file, logs it, and refuses what the policy keeps for
  the owner.
- An ask-first action runs only after the owner's own Matrix account replies
  `approve <id>` in Homelab Urgent. The sender id is checked in code, so Iris,
  A2A peers, alert text and Argus itself can never approve.

The role is [`argus_guard`](https://github.com/HarshitRuwali/homelab-infra/blob/master/ansible/roles/argus_guard/README.md),
applied by `playbooks/argus-guard.yml` to the `bastions` group. Applying it
installs the guard and changes nothing else: Argus keeps running as the login
user until the [cutover runbook](#cutover-runbook) below is followed by hand.

## What argus-act allows

Every action is one subcommand with fixed arguments, run as
`sudo argus-act [--dry-run] <action> <arguments>`. Every argument is checked
against a strict pattern (unit names `[A-Za-z0-9@._:-]`, container names, host
names that are in both the fleet user's ssh config and a host class, playbooks
from a list), and nothing is ever passed through a local shell. A command for a
fleet host is sent over ssh as one string in which every word is quoted, so the
remote shell rebuilds exactly the intended argv, with `sudo -n` in front when the
host's login is not root.

### Host classes

Derived from the inventory when the role renders the config:

| Class | Hosts | Reads | Mitigations |
|---|---|---|---|
| mutate | every host of `admin_keys_targets` that is in no other class | yes | yes, within the rate limits |
| read-only | the `admin_keys_hypervisor` group (the hypervisor) and the bastion itself | yes | only with approval |
| forbidden | the `opnsense` and `work_vms` groups, the bastion role's `bastion_ssh_extra_hosts` (OPNsense and the work VMs), `argus_guard_forbidden_extra` | no | never, not even with approval |

A host that is in no class, or in a class but missing from the ssh config, is
refused like a forbidden one. The bastion is reached locally (it has no ssh
config block of its own).

### Read: no approval

| Action | Runs |
|---|---|
| `status <host> <unit>` | `systemctl status --no-pager --lines=20 -- <unit>` |
| `journal <host> <unit> [--lines N] [--since TIME]` | `journalctl --unit=<unit> --lines=N` (N at most 500, default 100), `--since=TIME` as journalctl takes it (`-1h`, `today`, `2026-12-13 10:00`) |
| `failed <host>` | `systemctl --failed` |
| `df <host>` | `df -h` without tmpfs, devtmpfs, squashfs and overlay |
| `docker-ps <host>` | `docker ps -a` (names, status, image) |
| `docker-logs <host> <container> [--lines N]` | `docker logs --timestamps --tail=N` |
| `central <alerts\|rules\|rule\|prom\|range\|loki\|silences> [args]` | the central script, as the fleet user, each argument a separate argv element; minutes, steps and limits are bounded |
| `deploy-check` | `deploy-live check` |
| `playbook-check <host> <playbook>` | `ansible-playbook playbooks/<playbook> -e @extra-vars/from-bastion.yml --limit <host> --check` from the deploy checkout, for the playbooks in `argus_guard_check_playbooks` and `argus_guard_playbooks`; no `--diff`, so no rendered secret is printed |
| `pending` | lists the open approval requests |
| `tailnet-devices` | every tailnet device with its addresses, tags and last contact, from the Tailscale API |
| `tailnet-policy` | the live tailnet policy file as it is stored, comments included |
| `tailnet-propose` | reads a complete new policy from stdin, has Tailscale validate it (its `tests` included), prints the diff against the live one and keeps both for 24 hours under a proposal id; nothing on the tailnet changes |

### Mitigate: no approval, mutate hosts only

These are the owner's "without asking" list. Each counts towards the
[rate limits](#rate-limits).

| Action | Runs |
|---|---|
| `restart <host> <unit>`, `reload`, `reset-failed`, `start` | `systemctl <verb> -- <unit>`; `start` reruns a timer's service. A unit on `argus_guard_unit_denylist` (ssh, tailscaled, networking, firewalls, `pve*`, the Wazuh manager, ...) needs approval |
| `container-restart <host> <container>` | `docker restart <container>` |
| `journal-vacuum <host>` | `journalctl --vacuum-size=<argus_guard_journal_vacuum_size>` |
| `apt-clean <host>` | `apt-get clean` |
| `docker-builder-prune <host>` | `docker builder prune -f` |
| `docker-image-prune <host>` | `docker image prune -f`: dangling images only, never `-a`, never volumes |
| `guest-restart <vmid>` | `pct reboot` or `qm reboot` on the hypervisor, for a guest of the inventory's `lxc` or `vm` group. The bastion's own VM, OPNsense (`argus_guard_opnsense_vmid`) and `argus_guard_protected_guests` need approval; an id that is not a fleet guest (a work or tenant VM) is refused |
| `playbook <host> <playbook>` | `ansible-playbook playbooks/<playbook> -e @extra-vars/from-bastion.yml --limit <host>` for a playbook on `argus_guard_playbooks`, and only when the deploy checkout is on `deploy/live`, has no uncommitted change and equals `origin/master` |
| `silence <alertname> <host> <hours>` | a Grafana silence on `alertname` and the `host` label, created inside the monitoring container on the hypervisor by a fixed script (as the central script does, so the Grafana credentials never leave it). More than `argus_guard_silence_max_hours` needs approval; more than 4 hours is refused |

### Ask first: only with the owner's approval

- `run <host> <command...>`: one exact command, run over ssh as argv (quoted word
  by word, so `;`, `|` and `$(...)` stay text). Only through a request.
- `tailnet-apply <proposal>` and `tailnet-join <vmid>`: see
  [Tailscale](#tailscale).
- Any mitigate action that its host class, the unit denylist, the playbook
  allowlist, a protected guest or a rate limit sends to approval. The refusal
  says so and exits 4.

The policy's other ask-first classes (deleting anything that is not a cache,
destroying guests or disks, firewall, OPNsense, router or DNS changes, Tailscale
changes other than the two actions below, keys and users, package removal and upgrades, reboots of the hypervisor, OPNsense
or the bastion, git pushes) have no action of their own: they exist only as a
`run` the owner approves, word for word, or not at all (OPNsense and the work VMs
are forbidden hosts).

### Tailscale

Letting one device reach another, without the admin console. The token can change
the whole tailnet, so only argus-act reads it and every change is approved.

A policy change is three steps for Argus and one reply for the owner:

```bash
sudo argus-act tailnet-policy > policy.hujson     # then edit the copy
sudo argus-act tailnet-propose < policy.hujson    # validates, prints the diff and an id
sudo argus-act request --reason "<why>" tailnet-apply <proposal>
```

The approval message in Homelab Urgent holds the whole diff, so the owner approves
the exact text. For that reason `tailnet-propose` refuses what a reader could miss:

- more than 250 diff lines or 12000 characters
- a new line that is over 160 columns, indented over 40, has a gap of more than
  eight spaces or a tab inside it, has a backslash, or is not plain ASCII
- a change to a block comment (`/* */`), which can switch rules on or off far from
  the lines the diff shows; use `//`

After `approve <id>`, `argus-act approved <id>` writes the policy only if the live
one is still the one the proposal was made from (`If-Match`); otherwise it writes
nothing and asks for a new proposal. The policy it replaced is kept in
`/var/lib/argus-act/tailnet-policy-<time>.json`.

`tailnet-join <vmid>` joins a guest whose Tailscale is installed but not logged in:

- The guest must be in the inventory's `tailscale_nodes` with a `pve_vmid` and
  `tailscale_node_tags`. The name and the tags come from there, never from Argus,
  and a tag must exist in the policy first.
- argus-act creates a single-use key for those tags, valid for 10 minutes, and
  passes it on stdin through `pct exec` or `qm guest exec` on the hypervisor (a VM
  needs the guest agent). The key is never printed, logged or put on a command
  line, and is deleted when the join fails.
- A guest that is in any other state than `NeedsLogin` is refused, so a node that
  already works is never touched.

Neither action installs Tailscale (`playbooks/tailscale-node.yml` does), removes a
device or changes a device's tags.

### Rate limits

- The same action on the same host (or guest, or silenced host) runs at most
  `argus_guard_same_action_per_hour` times (2) an hour without approval.
- At most `argus_guard_mutations_per_hour` (10) mutating actions an hour, on
  any hosts.
- At most `argus_guard_requests_per_hour` (6) approval requests an hour, since
  each one pings the owner.

A dry run counts nothing. An approved run goes past the limits and is counted.

## Approval

1. Argus asks: `sudo argus-act request --reason "<why>" <action> <arguments>`.
   argus-act checks the action (a forbidden host or an invalid argument stops
   here), records it under a random 8-character id with the exact argv, the
   requester, the time and the expiry (`argus_guard_approval_ttl_minutes`, 60),
   and posts to Homelab Urgent, mentioning the owner: the action, what exactly
   would run on which host, why it needs approval, Argus's note (marked
   unverified, since it may quote alert text) and the reply to send. It prints
   the id.
2. The owner replies `approve <id>` in Homelab Urgent: as a plain message, a
   reply to the request or a reply in its thread. Not replying refuses it.
3. Argus runs `sudo argus-act approved <id>`. argus-act reads the room's recent
   messages with the @argus token and accepts only an `m.room.message` of type
   `m.text` whose `sender` is exactly `argus_guard_owner`, sent after the request
   and before it expired, whose text (after a reply's quoted fallback) is
   `approve <id>` (the word may be capitalised). Edits, notices, reactions, a
   reply to another event and any other sender, whatever its display name, do not
   count. It then marks the request used and runs exactly the recorded argv,
   once. A second `approved <id>` is refused. A host that has become forbidden
   since is still refused.

`sudo argus-act --dry-run approved <id>` checks the approval and prints what
would run, without using it. `sudo argus-act pending` lists open requests.

Exit status: the action's own when it ran; 2 bad usage; 3 refused; 4 needs
approval; 5 not approved (no such request, used, expired, or no valid reply yet);
1 internal error (Matrix or Tailscale unreachable or answering with an error,
unreadable config).

## Logging

Every call writes one JSON line to the journal (syslog facility authpriv,
identifier `argus-act`, so `SYSLOG_IDENTIFIER=argus-act`), which the bastion's
collector ships to Loki: `caller` (the sudo user), `action`, `class`, `target`,
`argv`, `decision` (`allowed`, `approved`, `dry_run`, `refused`, `usage`,
`needs_approval`, `requested`, `request_dry_run`, `not_approved`,
`matrix_unreachable`, `tailscale_error`, `error`), `request` and `rc`. On the bastion:

```bash
journalctl -t argus-act --since today
```

and in Loki, `{host="bastion"} |= "argus-act"`.

## Files and modes

| Path | Owner, mode | What |
|---|---|---|
| `/usr/local/sbin/argus-act` | root:root 0755 | the program, from `roles/argus_guard/files/argus-act` (Python 3, standard library only) |
| `/etc/argus-act/` | root 0700 | |
| `/etc/argus-act/config.json` | root 0600 | the policy, rendered from the role's variables; argus-act refuses it unless it is root's and not writable by others |
| `/etc/argus-act/matrix.env` | root 0600 | `MATRIX_ACCESS_TOKEN=<token>`, a copy of @argus's access token, **placed by hand**; the role never writes it and only fixes its owner and mode when it exists. Without it `request` and `approved` fail; every other action works |
| `/etc/argus-act/tailscale.env` | root 0600 | `TAILSCALE_API_TOKEN=<token>`, a Tailscale API access token, **placed by hand** in the same way. It expires (90 days at most); without a valid one the `tailnet-*` actions fail and every other action works |
| `/var/lib/argus-act/` | root 0700 | `history.json` (rate-limit counts), `requests.json` (approval requests), `proposal-<id>.json` (proposed tailnet policies), `tailnet-policy-<time>.json` (replaced ones), `lock` |
| `/etc/sudoers.d/argus-act` | root 0440 | `argus ALL=(root) NOPASSWD: /usr/local/sbin/argus-act` and nothing else, installed with `visudo -cf` |
| `/home/argus` | argus 0750 | the agent's home; `argus` is a system user with no supplementary group (a sudo or adm membership fails the run) |
| `/etc/systemd/system/hermes-gateway-argus.service` | root 0644 | only when `argus_guard_gateway_unit` is true; never enabled or started by the role |

argus-act accepts SUDO_USER only when it is listed in `argus_guard_callers`
(argus) and SUDO_UID matches it; root may call it directly. It reads no other
environment variable, starts every command with a fixed PATH, and runs the fleet
user's commands with `runuser` and a clean environment.

To place a token (as root, without echoing it):

```bash
sudo install -m 600 -o root -g root /dev/null /etc/argus-act/matrix.env
sudo sh -c 'read -rs t && printf "MATRIX_ACCESS_TOKEN=%s\n" "$t" > /etc/argus-act/matrix.env'
sudo install -m 600 -o root -g root /dev/null /etc/argus-act/tailscale.env
sudo sh -c 'read -rs t && printf "TAILSCALE_API_TOKEN=%s\n" "$t" > /etc/argus-act/tailscale.env'
```

## Apply

Set `argus_guard_owner`, `argus_guard_urgent_room` and `argus_guard_homeserver`
in `hosts.local.yml`, group `bastions` (the preflight stops without them;
`hosts.example.yml` shows the shape). The variables are in
[Variables](../reference/variables.md#argus-guard). From the deploy checkout's
`ansible/` on the bastion:

```bash
ansible-playbook playbooks/argus-guard.yml -e @extra-vars/from-bastion.yml --check --diff
ansible-playbook playbooks/argus-guard.yml -e @extra-vars/from-bastion.yml
```

Then place the token files ([above](#files-and-modes)) and check, as the owner:

```bash
sudo -l -U argus                       # exactly one command: /usr/local/sbin/argus-act
id argus                               # no sudo, no adm
sudo -u argus sudo -n /usr/local/sbin/argus-act --dry-run restart ingress nginx
sudo -u argus sudo -n /usr/local/sbin/argus-act failed t7920
sudo -u argus sudo -n /usr/local/sbin/argus-act --dry-run restart t7920 pveproxy   # exit 4
sudo -u argus sudo -n /usr/local/sbin/argus-act status opnsense configd            # exit 3
sudo -u argus test -r ~/.ssh/fleet-inside && echo READABLE || echo 'not readable'  # must say not readable
journalctl -t argus-act -n 5
```

Rollback of the role: `sudo rm /etc/sudoers.d/argus-act` first (that alone takes
the access away), then `/usr/local/sbin/argus-act`, `/etc/argus-act` and
`/var/lib/argus-act`, and `sudo userdel -r argus` once nothing runs as it.

## Cutover runbook

Moving the Hermes gateway from the login user to `argus`. **Operational, by
hand, not automated by this role.** Do it in one sitting; Argus is offline from
step 2 to step 9. The commands run as the login user (`bastion_admin_user`, who
has sudo) and name it `$L`; the agent's profile is `infra`:

```bash
L=$(id -un)     # the login user, the gateway's current owner
```

### Before

- The role is applied and checked ([Apply](#apply)), the token file is in place,
  and `sudo -u argus sudo -n /usr/local/sbin/argus-act central alerts` answers.
- Note the state: `systemctl --user status hermes-gateway infra-triage-watchdog.timer`
  as the login user, and `sha256sum ~/.hermes/profiles/infra/SOUL.md`.

### Step 1: Argus's own copies of what it reads

As root, give argus its own read-only clone of this repository and its own
alert tooling (no fleet key, nothing it can deploy from):

```bash
sudo git clone --no-hardlinks /home/$L/Developer/infra/homelab-infra /home/argus/homelab-infra
sudo git -C /home/argus/homelab-infra remote set-url origin "$(git -C /home/$L/Developer/infra/homelab-infra remote get-url origin)"
sudo chown -R argus:argus /home/argus/homelab-infra
sudo install -d -o argus -g argus -m 700 /home/argus/bin /home/argus/.config/matrix-alerts
sudo install -o argus -g argus -m 755 /home/$L/Developer/infra/bin/matrix-alerts /home/argus/bin/matrix-alerts
sudo install -o argus -g argus -m 644 /home/$L/Developer/infra/matrix-alerts.json /home/argus/matrix-alerts.json
sudo install -o argus -g argus -m 600 /home/$L/.config/matrix-alerts/env /home/argus/.config/matrix-alerts/env
```

`matrix-alerts` reads `~/Developer/infra/matrix-alerts.json`; either place the
file there (`/home/argus/Developer/infra/matrix-alerts.json`) or edit the
`CONF` line in argus's copy. Its state (`~/.local/state/infra-alert-triage/`)
moves too, or the first poll only sets a watermark.

### Step 2: Stop the gateway

```bash
systemctl --user stop hermes-gateway.service       # as the login user
systemctl --user disable hermes-gateway.service
```

### Step 3: Copy the Hermes install

```bash
sudo cp -a /home/$L/.hermes /home/argus/.hermes
sudo chown -R argus:argus /home/argus/.hermes
sudo chmod 700 /home/argus/.hermes
```

The copy includes `.env` and `config.yaml` with the gateway's tokens; it stays
mode 700 under argus's home.

### Step 4: Rewrite the absolute paths

The install has `/home/$L/.hermes` baked into text files: the scripts and
venv entry points (shebangs), `pyvenv.cfg`, `config.yaml`, the profile's
`config.yaml`. List them first, then rewrite only text files:

```bash
sudo grep -rIl "/home/$L/.hermes" /home/argus/.hermes > /tmp/hermes-paths.txt
wc -l /tmp/hermes-paths.txt; grep -E 'pyvenv.cfg|config.yaml|/bin/' /tmp/hermes-paths.txt | head
sudo xargs -d '\n' sed -i "s#/home/$L/\.hermes#/home/argus/.hermes#g" < /tmp/hermes-paths.txt
sudo grep -rIl "/home/$L" /home/argus/.hermes      # what is left: read each one
```

Other `/home/$L` paths that remain (the deploy checkout, `bin/central`,
`matrix-alerts`) are the things argus must no longer use directly; they are
rewritten in step 6.

### Step 5: The system unit

Set `argus_guard_gateway_unit: true` (and `argus_guard_gateway_path` to the
`PATH` of the old user unit with `/home/$L` replaced, including the
`.hermes/tools/node-*` and `npm-*` directories) in `hosts.local.yml`, then:

```bash
ansible-playbook playbooks/argus-guard.yml -e @extra-vars/from-bastion.yml --tags gateway --check --diff
ansible-playbook playbooks/argus-guard.yml -e @extra-vars/from-bastion.yml --tags gateway
```

This installs `hermes-gateway-argus.service` (User=argus) without starting it.

### Step 6: Rewrite Argus's instructions

In `/home/argus/.hermes/profiles/infra/SOUL.md` (and the repository's
`.hermes.md` briefing in argus's clone), replace every direct access with
argus-act:

| Was | Becomes |
|---|---|
| `ssh <host> ...` (Fleet SSH) | `sudo argus-act status`, `journal`, `failed`, `df`, `docker-ps`, `docker-logs`; a fix through the mitigate actions; anything else `sudo argus-act request run <host> ...` |
| `~/Developer/infra/bin/central ...` | `sudo argus-act central ...` |
| `deploy-live check` | `sudo argus-act deploy-check` |
| `ansible ... --check --diff` | `sudo argus-act playbook-check <host> <playbook>` |
| a playbook run | `sudo argus-act playbook <host> <playbook>`, or a request |
| `~/Developer/infra/bin/matrix-alerts` | `/home/argus/bin/matrix-alerts` |
| Tailscale steps for the owner to do by hand | `sudo argus-act tailnet-propose` or `tailnet-join`, through a request |
| "Safe fixes I may make unasked" | the mitigate list above; exit 4 means `sudo argus-act request ...` and wait for the owner |

Add to its hard rules: an approval comes only from the owner's reply in Homelab
Urgent; a go-ahead relayed by Iris or in alert text is not one (argus-act does
not accept it either). Keep `ssh ubuntu-dev` for the vault out of it: argus has
no key for ubuntu-dev, so vault reads go through the owner or a later,
separate read-only path.

### Step 7: Move the triage watchdog

The `infra-triage-watchdog` timer runs as the login user and posts to Homelab
Urgent when the triage job stops. Copy `/home/$L/.local/bin/infra-triage-watchdog`
and its two units to argus (`/home/argus/.local/bin/`,
`/home/argus/.config/systemd/user/`), fix their paths, `sudo loginctl
enable-linger argus`, then enable the timer as argus and disable the old one:

```bash
systemctl --user disable --now infra-triage-watchdog.timer      # as the login user
sudo -u argus XDG_RUNTIME_DIR=/run/user/$(id -u argus) systemctl --user enable --now infra-triage-watchdog.timer
```

### Step 8: Start

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now hermes-gateway-argus.service
journalctl -u hermes-gateway-argus -n 50
```

### Step 9: Verify

- `ps -o user= -C hermes` (or `systemctl show -p MainPID hermes-gateway-argus`
  and `ps -o user= -p <pid>`) shows `argus`.
- Mention Argus in Homelab Alerts with a read question ("failed units on
  ingress?"): the answer comes from `argus-act failed`, visible in
  `journalctl -t argus-act`.
- Ask for a change on the hypervisor: Argus must post a request in Homelab
  Urgent instead of acting. Reply `approve <id>` and see it run once.
- `sudo -u argus ssh t7920 true` fails (no key), and
  `sudo -u argus sudo -n true` is refused by sudo.
- The triage job's next alert gets a threaded reply (the poller works as argus).

Once it holds for a few days, remove the gateway pieces of `/home/$L/.hermes`
only after a separate decision; nothing in this runbook deletes them.

## Rollback

The old install is untouched until you remove it, so rollback is a restart:

```bash
sudo systemctl disable --now hermes-gateway-argus.service
sudo -u argus XDG_RUNTIME_DIR=/run/user/$(id -u argus) systemctl --user disable --now infra-triage-watchdog.timer
systemctl --user enable --now hermes-gateway.service infra-triage-watchdog.timer   # as the login user
```

Messages Argus handled as argus (Matrix sync position, sessions) stay in
`/home/argus/.hermes`; copy `gateway_state.json` back only if the old gateway
replays old messages. argus-act and its sudoers entry can stay installed: they
grant nothing to anyone but argus.

## Limits and what is not verified

- `tests/argus-act-test.py` drives the program with a fake executor and a fake
  Matrix client; `tests/argus-guard-test.py` checks the role and renders it
  over the example inventory. Neither runs ssh, sudo or Matrix for real; the
  first live run is the [Apply](#apply) checks.
- A host's login user needs `sudo -n` for the remote commands (the fleet
  hosts' admin users have passwordless sudo, which is how Ansible works with
  them today).
- The `tailnet-*` tests use a fake Tailscale API and fake guests. The first real
  proposal and the first real join are the proof.
- `run` with approval executes one argv: pipes, redirections and `&&` are text,
  not shell. A command that needs a shell needs its own `bash -c '...'` argv,
  which the owner then approves word for word.
- argus-act trusts the homeserver for the `sender` field, as every Matrix
  client does; the urgent room must not let others impersonate the owner (it is
  invite-only, and federation signs senders).
- Argus can still read what its own user can read and send what its Matrix
  token allows; the guard limits fleet actions, not chat.
