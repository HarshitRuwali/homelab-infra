# The admin jump host (bastion)

A small Debian VM that is the one place fleet administration is meant to start
from, so the unencrypted keys that reach every host stop living on the
workstation that agents and browsers run on. It runs this repository's
playbooks, holds one key per host group, and logs every login.

Three roles and four playbooks build it. This page is the canonical place for
the order, the checks and the rollback of every step; the roles' READMEs
([`bastion`](https://github.com/HarshitRuwali/homelab-infra/blob/master/ansible/roles/bastion/README.md),
[`admin_keys`](https://github.com/HarshitRuwali/homelab-infra/blob/master/ansible/roles/admin_keys/README.md),
[`sshd_hardening`](https://github.com/HarshitRuwali/homelab-infra/blob/master/ansible/roles/sshd_hardening/README.md))
are the variable references.

## What it is

| | |
|---|---|
| Guest | Proxmox VM 106 `bastion` on the hypervisor, tag `infra`, boot order 9 (after the other infra guests) |
| OS | Debian 13 cloud image; cloud-init only for the first boot, then switched off by the role |
| Tailnet services | SSH, and 443 when `bastion_tailnet_tcp_ports` lists it: `tailscale serve` publishes a service that listens on loopback (T3 Code on the owner's bastion, `https://<name>.<tailnet>.ts.net`); the service itself never binds a network address |
| Login user | `bastion_admin_user` (the owner's name in the inventory), created by the role with passwordless sudo; the image's `admin` is removed once it works, see [The login user](#the-login-user) |
| Network | the **home LAN** bridge `vmbr0`, address by DHCP reservation |
| Tailnet | joined as `tag:bastion` |
| Login | the tailnet interface, plus named bootstrap sources until every controller uses the tailnet; keys only |
| Fleet access | tcp/22 only, to the hosts in the `admin_keys_*` inventory groups and the inside subnets |

### Why it is on the home LAN

The hypervisor and the home-LAN guests are on the home LAN, and the rest of the
fleet is reached over the tailnet. A host behind OPNsense would reach the home
LAN only through NAT, and the hypervisor drops that NATed address. The segments **behind** OPNsense (sandbox and DMZ)
are reached the other way: through OPNsense's home-LAN address, as a route, not
NAT. The target then sees the bastion's own LAN address, which is what
`from=` pins on those hosts. This needs the [OPNsense rule](#opnsense-wan-rule).

### Excluded for now

OPNsense (its keys live in its `config.xml`, not an `authorized_keys` file)
and the work VMs. Neither is in an `admin_keys_*` group.

## Status

| Phase | State |
|---|---|
| sshd hardening on the hypervisor (keys only, no passwords) | live; `sshd_hardening` renders the same file |
| VM built and running, bootstrap key from the controller | done |
| DHCP reservation for the VM | done (owner, on the router) |
| `bastion` role: packages, access, routes, ssh config, firewall | applied; a second run changes nothing |
| `sshd_hardening` on the bastion | applied |
| The login user under the owner's name | applied; the image's `admin` removed |
| OPNsense WAN rule for the inside segments | added |
| Tailscale policy for `tag:bastion`, the join | done |
| `admin_keys` (one key per group) | applied on every fleet host |
| Owner key | authorized; FIDO2 keys later |
| Remove the bootstrap key | done: the owner logs in with their own key |
| Stop trusting the bootstrap source (Step 9) | done: `bastion_ssh_sources: []`; SSH reaches the bastion only on its tailnet interface |
| Old fleet key on every host | removed; fleet access is from the bastion only |
| Vault password on the bastion | done; repository playbooks run **from** the bastion |
| Nightly OS patching (`autoupdate` group) | in the example inventory; apply it from the bastion, see [Keeping it patched](#keeping-it-patched) |

Playbooks run from the bastion as described [below](#running-playbooks-from-the-bastion).
The controller that applied the steps above (ubuntu-dev) no longer has a fleet key
or a route to the bastion's SSH port.

## Prerequisites outside this repository

Only the owner can do these. Each is described once, here.

### DHCP reservation

Reserve the VM's address on the home router, so the inventory, the firewall
allowlists and the `from=` pins stay true. The address in `hosts.local.yml`
(`ansible_host`) must be the reserved one.

### OPNsense WAN rule

The inside segments are reached from the home LAN through OPNsense's home-LAN
address. Add one pass rule on the **WAN** interface (the home-LAN side):

- source: the bastion's LAN address
- destination: the inside fleet hosts that the bastion reaches by their inside
  address (an alias of those addresses; a host it reaches by a home-LAN or
  tailnet address needs no entry)
- protocol and port: TCP, 22
- no other port, no other source
- advanced options: **Disable reply-to** checked. OPNsense adds `reply-to <WAN
  gateway>` to every pass rule on an interface that has a gateway, so without it
  the replies to the bastion are sent to the home router instead of straight
  back, and the router sees only half of each connection.

**Block private networks** must stay off on that interface, or it drops the
rule's traffic before it is evaluated (read from `config.xml` on 2026-12-08: off,
and **Block bogon networks** off too). The inside hosts reply through OPNsense,
their own gateway, so no NAT rule is needed or wanted: the `from=` pin depends on
the bastion's address arriving unchanged.

### Tailscale policy

In the tailnet policy file:

1. add `tag:bastion` to `tagOwners`, owned by whoever creates the auth key;
2. add a grant from `tag:bastion` to the tailnet fleet hosts on `tcp:22` only. The
   destinations are the tailnet addresses of the hosts in `admin_keys_targets`
   that are reached over the tailnet (their `ansible_host` in `hosts.local.yml`);
3. add a policy **test** that proves the grant is narrow:

```json
{
  "tagOwners": { "tag:bastion": ["autogroup:admin"] },
  "grants": [
    { "src": ["tag:bastion"], "dst": ["<tailnet address of each fleet host>"], "ip": ["tcp:22"] }
  ],
  "tests": [
    {
      "src": "tag:bastion",
      "accept": ["<a fleet host's tailnet address>:22"],
      "deny": ["<the same address>:8006", "<the same address>:443"]
    }
  ]
}
```

Grants only add access, so this does not narrow anything an existing wildcard
grant already allows. Replacing those is a separate change.

Then create an auth key that carries `tag:bastion` (single use, short expiry,
not ephemeral, pre-approved if device approval is on).

## How the VM was built

On the hypervisor, with the script in `proxmox/` (every command is a dry run until
`--apply`; see [Proxmox guests](https://github.com/HarshitRuwali/homelab-infra/blob/master/proxmox/README.md)):

```bash
# once: the Debian 13 template, from the cached cloud image
./pve-guest.sh template --image debian-13-genericcloud-amd64.qcow2 --vmid 9000 --apply

# the VM: cloud-init takes the user and key from SSH_PUBKEY (the bootstrap key)
export SSH_PUBKEY=/root/.ssh/bastion-bootstrap.pub
./pve-guest.sh vm --name bastion --vmid 106 --cores 2 --memory 2048 --disk 16 --bridge vmbr0 --template 9000
./pve-guest.sh vm --name bastion --vmid 106 --cores 2 --memory 2048 --disk 16 --bridge vmbr0 --template 9000 --apply

# the script sets no tag or boot order for a vm; the infra guests carry both
qm set 106 --tags infra --startup order=9,up=30
```

## The steps

Run from `ansible/` on the current controller. Every step has a dry run (`--check
--diff`), a way to see that it worked, and a way back.

### Step 1: The VM exists

Done. Check: `ssh -i ~/.ssh/bastion-bootstrap admin@<address> true` (the image's user, until [The login user](#the-login-user) replaces it).
Rollback: `qm stop 106 && qm destroy 106` on the hypervisor.

### Step 2: Reserve the address

See [DHCP reservation](#dhcp-reservation). Check: `ip -4 addr show eth0` on the
VM shows the reserved address after a renewal. Rollback: delete the reservation.

### Step 3: Describe it in the inventory

Copy the `bastions`, `ssh_hardened`, `opnsense`, `work_vms` and `admin_keys_*`
groups and the bastion's host entry from `inventory/hosts.example.yml` into
`inventory/hosts.local.yml` and fill them in with the real addresses. **The roles
carry no site addresses**, so the group `bastions` needs these set in
`hosts.local.yml`, or the run fails in its preflight: `bastion_dns_servers`
(the resolver and the firewall both use this one list; put a public resolver
second as a fallback while there is a single AdGuard), `bastion_inside_subnets`
and `bastion_inside_gateway` (OPNsense's home-LAN address), and
`bastion_ssh_sources` (the address OPNsense presents for a controller that is not on the tailnet yet; see [Step 9](#step-9-stop-trusting-the-bootstrap-source)).
Each fleet host goes in exactly one `admin_keys_<name>` child group:

| Group | Hosts |
|---|---|
| `admin_keys_hypervisor` | the hypervisor |
| `admin_keys_home_lan` | the home-LAN guests and the Raspberry Pis, and the tailnet router |
| `admin_keys_inside` | the guests behind OPNsense |
| `admin_keys_personal` | the personal VMs, the pentest box and the media VM |

The address the bastion uses for each host is its `ansible_host`, which must be
an IPv4 literal. A host the bastion reaches by another address than the
controller does (a guest on two networks, such as the central monitoring LXC, where
the route through OPNsense would be asymmetric) carries `bastion_ssh_address`:
the generated ssh config rewrites the connection onto it, the firewall allows
it, and its key is pinned for it. OPNsense and the work VMs go in `opnsense` and
`work_vms`, and the roles refuse a host that is in one of those and in a key group.

Site values go in the inventory file, never in `group_vars/bastions` (group
variables beat inventory variables and would override them silently). Put the
bootstrap key's public line in `bastion_bootstrap_key`.

Check: `ansible-inventory --graph admin_keys_targets` lists every host once. The
first task of every `bastion.yml` run is a preflight that fails, naming the
host, on a second bastion, an empty resolver list, a fleet address that is not
an IPv4 literal, a host in two key groups, or an excluded host in a key group.

### The login user

The cloud image's user is `admin`. To log in under another name, set
`bastion_admin_user` in the inventory; the `user` step creates it with the same
groups and passwordless sudo (the account has no password, keys only). The first
run that creates it has to connect as the image's user, so pass
`-e ansible_user=admin` **with `--tags user,packages,access` only**: an extra
variable applies to every host, and `ssh_config` would then write `User admin`
for every fleet host. Then set the bastion's `ansible_user` to the new name, run
`--tags ssh_config` (and the full Step 4 dry run, which should change nothing),
and log in as the new user. Only after that, remove the image's user and its sudo
rule:

```bash
ansible bastion -b -m command -a 'loginctl terminate-user admin'
ansible bastion -b -m ansible.builtin.user -a 'name=admin state=absent remove=true'
ansible bastion -b -m ansible.builtin.file -a 'path=/etc/sudoers.d/90-cloud-init-users state=absent'
```

Check: `ssh admin@<address>` is refused, `sudo -n true` works for the new user.
The role also writes `/etc/cloud/cloud-init.disabled`, so changing the VM's
cloud-init user in Proxmox (`qm set <vmid> --ciuser <name>`, kept for accuracy)
does not provision it again. Rollback: the image's user cannot come back by
itself once removed; create it again with the `user` step (`bastion_admin_user:
admin`) from a session that still works.

### Step 4: Baseline, routes and firewall

```bash
ansible-playbook playbooks/bastion.yml --limit bastion --tags user,packages,access,routes,ssh_config,firewall --check --diff
ansible-playbook playbooks/bastion.yml --limit bastion --tags user,packages,access,routes,ssh_config,firewall
```

The login user (created when it is not the image's own, with cloud-init switched off), packages and collections, login keys, the netplan drop-in (the resolvers, with the
DHCP-provided DNS switched off, and the routes), `~/.ssh/config`, and the
firewall last, because it is the step that can cut the host off. The firewall is
loaded with a **timed revert** (the role README, "The firewall and its timed
revert"): the previous table is restored after `bastion_firewall_revert_minutes`
unless a new SSH connection works. A run refuses to start while that timer is
active, so an unconfirmed table is never saved as the restore point. Keep a second
session open for this step.

The netplan step has no revert, deliberately: it adds routes to subnets the
bastion does not otherwise reach and sets the resolvers; it does not touch the
address, the default route or the DHCP lease, an open TCP session survives the
link being reconfigured, and `netplan generate` rejects an unparsable file
before `netplan apply` runs. A wrong resolver breaks DNS, not ssh by address.

Check:

```bash
ssh -i ~/.ssh/bastion-bootstrap <login user>@<address> 'sudo nft list chain inet bastion input; ip route; ls ~/.ansible/collections/ansible_collections/ansible'
ssh ... 'systemctl list-timers bastion-nft-revert.timer'     # empty once confirmed
```

Both chains show `policy drop`. The timer list is empty. From the bastion,
`nc -zv <an inside host> 22` connects once the OPNsense rule exists.

Rollback: the firewall undoes itself if it cannot confirm. To remove it by hand,
`sudo nft delete table inet bastion`, then delete the persisted ruleset
`/etc/nftables.conf` (or restore Debian's) and `systemctl disable nftables`.
Routes: delete `/etc/netplan/60-bastion-routes.yaml` and `netplan apply`.

### Step 5: Tailnet

After the [Tailscale policy](#tailscale-policy) and the auth key exist:

```bash
read -rs BASTION_TS_AUTHKEY && export BASTION_TS_AUTHKEY
ansible-playbook playbooks/bastion.yml --limit bastion --tags install,join
unset BASTION_TS_AUTHKEY
```

The key is read from the environment, is never stored or logged (the role writes
it to a `0600` file in `/run`, passes the file to `tailscale up` and removes it),
and is not on any command line. Then set the bastion's tailnet address
(`tailscale ip -4` on it) as `admin_keys_bastion_tailnet_address` in
`hosts.local.yml`.

Check: `tailscale status` on the bastion shows it with `tag:bastion`;
`ssh <login user>@<bastion tailnet address>` from an allowed source works; from the
bastion, `nc -zv <a tailnet fleet host> 22` works and `nc -zv <same> 8006` does
not.
Rollback: `tailscale down && tailscale logout` on the bastion, and delete the
machine in the admin console.

### Step 6: SSH hardening

`ssh_hardened` is not fleet-wide: a host is hardened because it is in the group.
The hypervisor already has this file; the bastion gets it here.

```bash
ansible-playbook playbooks/ssh-hardening.yml --limit bastion --check --diff
ansible-playbook playbooks/ssh-hardening.yml --limit bastion
```

Keep a second session open. Every host in `ssh_hardened` needs `ansible_user`
set (it decides `PermitRootLogin`). The role refuses a host whose `sshd_config`
would ignore the drop-in; renders the drop-in to a candidate and checks it with
`sshd -t -f` and `sshd -T -f` on a test config before it is installed; checks the
installed result the same way and puts the old file back if it is rejected; then
reloads sshd with a timer armed that would undo the change, opens a fresh login,
and only then cancels the timer. A reload that an interrupted run skipped
happens on the next run.

Check: `sudo sshd -T | grep -E 'permitrootlogin|passwordauthentication|loglevel'`,
and a password login is refused.
Rollback: `rm /etc/ssh/sshd_config.d/10-homelab-hardening.conf && systemctl reload ssh`.

### Step 7: Per-group keys

After the [OPNsense rule](#opnsense-wan-rule) and Step 5. From the current
controller (see the vault note under [Status](#status)); for the segment hosts
add `-e lan_use_jump_host=false` when the controller is on the same network, as in
[Controller setup](setup.md):

```bash
ansible-playbook playbooks/admin-keys.yml --check --diff
ansible-playbook playbooks/admin-keys.yml --limit 'bastion,admin_keys_hypervisor'     # the first, smallest group
ansible-playbook playbooks/admin-keys.yml
```

The first play generates `~/.ssh/fleet-<group>` on the bastion, **without a
passphrase** (they are for unattended runs from the bastion). The second play adds
each public key to its group's hosts, for each host's `ansible_user`, next to the
keys already there (and through the `authorized_keys` symlink on Proxmox), as
`from="<bastion address>",restrict,pty` (no forwarding; a terminal works). The address pinned follows **how the bastion
reaches that host**, not its group:

| Address the bastion uses for the host | The host sees the bastion as |
|---|---|
| in `100.64.0.0/10` (a tailnet address) | its tailnet address (`admin_keys_bastion_tailnet_address`) |
| anything else, including the segments behind OPNsense | its LAN address (the bastion's `ansible_host`) |

Inside hosts see the bastion's own LAN address because OPNsense routes to them
and does not NAT. A host that needs something else lists it with the hostvar
`admin_keys_from`. A wrong pin locks out only the new key, never an existing one.

Check, from the bastion (as the login user), one host per group:

```bash
ssh <host> true            # uses ~/.ssh/config, so the group's key
ssh -i ~/.ssh/fleet-inside <a hypervisor> true     # must be refused
```

and `grep bastion-fleet ~/.ssh/authorized_keys` on a target shows the `from=`
and `restrict` options.
Rollback, per run: `ansible-playbook playbooks/admin-keys.yml -e admin_keys_state=absent`
removes exactly the keys this role added. Then delete `~/.ssh/fleet-*` on the
bastion.

### Running playbooks from the bastion

Once the vault password is on the bastion, a fleet run from it needs one extra
file:

```bash
ansible-playbook playbooks/<x>.yml -e @extra-vars/from-bastion.yml
```

`extra-vars/from-bastion.yml` sets `lan_use_jump_host: false`, the one variable
that both `group_vars/lan_guests` and `group_vars/central` read to decide whether
to jump through `lan_jump_host` (ubuntu-dev). The jump is wrong from the bastion:
its firewall allows ssh only to the fleet addresses, and the keys it holds are
`restrict`ed to the bastion as a source. The file also empties
`ansible_ssh_private_key_file`, so Ansible passes no `-i` and `~/.ssh/config`
picks each host's group key.

### Step 8: Owner keys, and the bootstrap key goes

When the FIDO2 keys exist (`ed25519-sk`, verify-required), add their public lines
to `bastion_owner_keys` in `hosts.local.yml` and run:

```bash
ansible-playbook playbooks/bastion.yml --limit bastion --tags access
```

Log in with each key (touch required). Only then set
`bastion_bootstrap_key_state: absent` and run the same command again: the role
refuses to remove the bootstrap key while `bastion_owner_keys` is empty.

After that, `bastion.yml` is run with the owner key: in `hosts.local.yml` set the
bastion's `ansible_host` to its tailnet address and `ansible_ssh_private_key_file`
to the FIDO2 key handle (`~/.ssh/id_ed25519_sk`), and expect a touch per
connection (`ControlPersist` in `ansible.cfg` keeps the number down, but the
firewall step opens a fresh connection by design).
Rollback: set the state back to `present` and rerun, from a session that still
works.

### Step 9: Stop trusting the bootstrap source

`bastion_ssh_sources` lets a controller that is not on the tailnet in, by the
address OPNsense presents. A tailnet login arrives on the tailnet interface, so
no entry is needed for it. When every controller (ubuntu-dev included) reaches the
bastion over its tailnet address, remove that address from `bastion_ssh_sources`,
leaving `[]`, and apply it **from a controller that is already using the tailnet
address**, because the firewall step opens a fresh connection and reverts itself
if that connection is not allowed:

```bash
ansible-playbook playbooks/bastion.yml --limit bastion --tags firewall
```

Check: `sudo nft list chain inet bastion input` shows one tcp/22 rule, on the
tailnet interface. Rollback: put the address back and rerun from a session that
works (or wait for the revert).

## Keeping it patched

The bastion is patched like any other host: it is in the `autoupdate` group, so
the `unattended_upgrades` role applies every available update nightly and never
reboots (the policy is in [Package patching](patching.md)). Put the host in the
group in `hosts.local.yml` as the example inventory does, then apply it from the
bastion itself:

```bash
ansible-playbook playbooks/unattended-upgrades.yml --limit bastion -e @extra-vars/from-bastion.yml
```

Check: `systemctl list-timers apt-daily-upgrade.timer` shows the next run, and
`/etc/apt/apt.conf.d/52unattended-upgrades-fleet` exists. A kernel update waits for a
reboot by hand, like the rest of the fleet.

Only apt packages are covered. Tools installed for the login user (the agent CLIs
and their services) update through their own mechanisms, outside this repository.

## The infra agent's limits

The infra agent (Argus) runs on the bastion. A separate role, `argus_guard`
(`playbooks/argus-guard.yml`), gives it its own user without sudo or fleet keys
and one root-owned command, `argus-act`, that runs only the actions the policy
allows and asks the owner in Homelab Urgent for the rest. What it allows, how it
is applied and the cutover of the agent's gateway to that user are in
[Argus's action limits](argus-guard.md).

## Limits and what is not verified

- The roles are rendered and checked offline (`tests/bastion-test.py`, the ruleset
  with `nft -c`). Steps 1, 4, 5 and 6 and the login-user switch have been applied
  to a live VM; `admin-keys.yml` (Step 7) is checked offline only until it runs.
- The bastion runs the pinned `ansible-core` from pipx, not Debian's package, so a
  playbook behaves there as it does on the controller it was tested on.
- The Tailscale direct path needs the peer to reach UDP 41641 on the bastion
  first or the bastion to reach it; the input chain does not open that port, so
  a peer behind a hard NAT uses a relay.
- IPv6 is dropped except neighbour discovery and ping; nothing in the fleet is
  reached over it.
