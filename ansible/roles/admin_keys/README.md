# admin_keys

Phase 2 of the admin-access plan: one ed25519 key per host group, made on the
bastion and authorized on that group's hosts next to the keys already there.
The steps, order and rollback are in
[the bastion guide](../../docs/fleet/bastion.md#step-7-per-group-keys); this
page is the variable reference.

## What it does

`playbooks/admin-keys.yml` runs two parts of this role.

| Part | Runs on | Does |
|---|---|---|
| `generate` | the bastion | `ssh-keygen -t ed25519 -N ""` for each group that has no key yet, as `~/.ssh/fleet-<group>` (`0600`), then reads the public keys. A key that exists is never replaced. |
| `authorize` | the hosts in `admin_keys_targets` | Adds the group's public key to the `ansible_user`'s `authorized_keys` with `from="<address>",restrict,pty`, using `ansible.posix.authorized_key` without `exclusive`, so no other line is ever touched. With `-e admin_keys_state=absent` it removes exactly that key. |

The keys have **no passphrase**: they exist so the bastion can run playbooks
unattended. That is why each is pinned with `from=` and `restrict`, and why the
private halves never leave the bastion.

## Groups

The groups come from the inventory, not from this role. Every group named
`admin_keys_<name>` is a key group (the key is `fleet-<name>`); the parent group
`admin_keys_targets` holds all of them. A host is in exactly one, and the role
fails for a host in two or in none of the mapped ones. The example inventory has
`hypervisor`, `home_lan`, `inside` and `personal`.

## What `from=` names

It follows how the bastion reaches **that host**, not the host's key group. The
address the bastion uses is the host's `bastion_ssh_address` when set, else its
`ansible_host`; it must be an IPv4 literal (the role fails otherwise).

| Address the bastion uses | The target sees | Pin |
|---|---|---|
| in `100.64.0.0/10` | the bastion's tailnet address | `admin_keys_bastion_tailnet_address` |
| anything else | the bastion's LAN address (its `ansible_host`) | routed traffic is not NATed, so this holds for the home LAN and for the segments behind OPNsense alike |

A single host can list the exact addresses itself with the hostvar
`admin_keys_from` (a list, for example both addresses). `authorized_key` runs with
`follow: true`, so a linked `authorized_keys` is followed, not replaced. The one
exception is a link into `/etc/pve` (Proxmox's `/root/.ssh/authorized_keys`): the
cluster filesystem refuses the chmod and rename the module needs, so on such a host
the key goes into `~/.ssh/authorized_keys2`, which sshd reads as well (OpenSSH's
default `AuthorizedKeysFile`, which `sshd_hardening` leaves as it is).

## Variables

| Variable | Default | Notes |
|---|---|---|
| `admin_keys_state` | `present` | `absent` removes the keys this role added (the rollback) |
| `admin_keys_bastion` | the first host of `bastions` | whose keys and addresses are used |
| `admin_keys_dir` | the admin user's `~/.ssh` | from the `user_dir` fact |
| `admin_keys_prefix` | `fleet-` | key file name is `<prefix><group>` |
| `admin_keys_comment_prefix` | `bastion-fleet-` | the key comment is `<prefix><group>` |
| `admin_keys_options` | `restrict,pty` | authorized_keys options besides `from=`: no forwarding of any kind, but an interactive terminal works |

Set in the bastion's inventory entry (`hosts.local.yml`), because the targets read
them from there: `ansible_host` is the bastion's LAN address, and
`admin_keys_bastion_tailnet_address` is its tailnet address, which exists only
after it has joined (`tailscale ip -4` on the bastion). A group that needs the
tailnet address fails with that instruction while it is empty.
