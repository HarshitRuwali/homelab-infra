# bastion

The admin jump host: Proxmox VM 106 `bastion`, Debian 13, on the home LAN. This
role configures it. What the host is, why it is where it is, the order of the
steps, how to check each and how to undo it are in
[the bastion guide](../../docs/fleet/bastion.md); this page is the variable
reference.

Applied to the `bastions` group only, from `playbooks/bastion.yml`. The
Tailscale join is the `tailscale_node` role, in the playbook's second play.

## What it does

Before any tag, a preflight (tag `always`, no change) refuses: more or fewer than
one host in `bastions`; empty `bastion_dns_servers`; routes without a gateway; a
fleet address that is not an IPv4 literal (the firewall cannot follow a name, so
the host would otherwise be dropped from the allowlist without a word); a host in
two key groups (two ssh config blocks); a host of `opnsense` or `work_vms` in a
key group.

| Tag | Does |
|---|---|
| `user` | Creates the login user `bastion_admin_user` with passwordless sudo (`/etc/sudoers.d/90-bastion-admin`, checked with `visudo`) when it is not the image's own user, and switches cloud-init off (`/etc/cloud/cloud-init.disabled`) so a change to the VM's Proxmox cloud-init settings cannot provision it again. |
| `packages` | Installs `git`, `nftables`, `pipx` and a few helpers from Debian, removes Debian's older `ansible-core`, installs `ansible-core` `bastion_ansible_core_version` system-wide with `pipx install --global` into `/usr/local/bin` (only when that version is not already there), then the collections in `ansible/requirements.yml` for that user (`ansible-galaxy` skips what is installed). |
| `access` | Authorizes the owner keys (a list, empty until the FIDO2 keys exist) and the bootstrap key. Refuses to remove the bootstrap key while the owner list is empty. |
| `routes` | A netplan drop-in with the resolvers (DHCP-provided DNS off, `bastion_dns_servers` set, the same list the firewall allows) and a route per inside subnet via OPNsense's home-LAN address, checked with `netplan generate` and undone if rejected, then `netplan apply`. |
| `ssh_config` | The admin user's `~/.ssh/config`: one `Host` block per fleet host, matching its name and its `ansible_host`, with `HostName` set to the address the bastion uses (`bastion_ssh_address`, else `ansible_host`), the key of its group (`~/.ssh/fleet-<group>`) and its user, and one shared connection per host (`bastion_ssh_control_persist`). |
| `firewall` | The nftables ruleset in its own table, loaded with a timed revert (below). |

### The firewall and its timed revert

The ruleset is `templates/bastion.nft.j2`: policy drop in both directions, in
the table `inet bastion` (never `flush ruleset`, so Tailscale's tables stay).
Input allows loopback, established and related, tcp/22 from the tailnet interface
and from `bastion_ssh_sources`, ping, and IPv6 neighbour discovery. Output allows
loopback, established and related, DHCP, ping, neighbour discovery, DNS to
`bastion_dns_servers`, NTP, tcp/22 to the fleet and the inside subnets, tcp
80 and 443 to any address, the Tailscale UDP ports, and the log and metric
shippers' endpoints. Everything else is logged (rate-limited) and dropped. The
comment next to the web rule in the template says why it is not narrower: apt's
mirrors, GitHub, Galaxy and Tailscale's control plane and relays have no stable
address list.

The tcp/22 destinations are not listed anywhere: they are the `ansible_host` of
every host in `admin_keys_targets` that has an IPv4 address, plus the inside
subnets.

Loading it cannot strand the host:

1. the ruleset is rendered to `/var/lib/bastion-firewall/candidate.nft` and checked with `nft -c -f`; nothing is loaded if that fails;
2. the live table is saved to `revert.nft` and a transient systemd timer (`bastion-nft-revert`) is armed to reload it after `bastion_firewall_revert_minutes`;
3. the candidate is loaded;
4. the connection is reset and Ansible waits for a NEW ssh connection, which tests the input rules for real;
5. only then is the timer stopped and the ruleset written to `/etc/nftables.conf`, with `nftables.service` enabled for the next boot.

If step 3 or 4 fails or the session is lost, nothing stops the timer and the
previous table comes back by itself. The restore point is the live table, so a
run refuses to start while the timer is active: it would otherwise save an
unconfirmed table as the one to go back to.

There is no such revert for the netplan step, and none is needed: it adds routes
to subnets the bastion does not otherwise reach and sets the resolvers, and does
not change the address, the default route or the DHCP lease; an open TCP session
survives the link being reconfigured, and a wrong resolver breaks DNS, not ssh
by address. `netplan generate` rejects an unparsable file before it is applied.

Decisions in the ruleset: IPv4 ping is allowed out; there is no DHCPv6 or MLD
rule, because the host has a link-local IPv6 address only and runs no DHCPv6
client; `udp sport 41641` is matched on the source port alone, because WireGuard
packets go to whatever address and port a peer's NAT gave it, so no destination
can be named (the comment in the template states the cost). Check it with `systemctl list-timers
bastion-nft-revert.timer`; cancel it by hand with `systemctl stop
bastion-nft-revert.timer`.

## Variables

Defaults in `defaults/main.yml`; the derived values are in `vars/main.yml`.
Override them in the inventory (`hosts.local.yml`, group `bastions`), not in
`group_vars/bastions`. The role carries no site addresses: `hosts.example.yml`
shows the ones to set. A host's own `bastion_ssh_address` (hostvar, not a role
default) is the address the bastion uses for it when that is not its
`ansible_host`.

| Variable | Default | Notes |
|---|---|---|
| `bastion_admin_user` | `admin` | the login user; the `user` step creates it when it differs from the image's user |
| `bastion_admin_groups` | `[sudo, adm]` | its groups |
| `bastion_disable_cloud_init` | `true` | write `/etc/cloud/cloud-init.disabled` |
| `bastion_ansible_core_version` | `2.21.4` | the ansible-core release, installed with `pipx --global` |
| `bastion_ansible_bin` | `/usr/local/bin` | where `pipx --global` puts `ansible`, `ansible-playbook` and `ansible-galaxy` |
| `bastion_admin_home` | `/home/<user>` | |
| `bastion_packages` | `acl`, `ca-certificates`, `git`, `gnupg`, `nftables`, `openssh-client`, `pipx`, `python3-apt` | `gnupg` and `ca-certificates` serve the Tailscale apt repository step |
| `bastion_requirements_file` | `ansible/requirements.yml` | the one list of collections |
| `bastion_collections_path` | `<home>/.ansible/collections` | |
| `bastion_owner_keys` | `[]` | FIDO2 `ed25519-sk` public keys, one line each |
| `bastion_owner_key_options` | `verify-required` | authorized_keys options for them |
| `bastion_bootstrap_key` | empty | the temporary key's public line; empty leaves authorized_keys alone |
| `bastion_bootstrap_key_state` | `present` | `absent` removes it; refused while `bastion_owner_keys` is empty |
| `bastion_inside_subnets` | `[]` | routed via the gateway; also allowed on tcp/22. Set in the inventory |
| `bastion_inside_gateway` | empty | OPNsense's home-LAN address. Set in the inventory |
| `bastion_dns_servers` | `[]`, required | the resolvers: set by the netplan drop-in and allowed by the firewall, from this one list. Put a public resolver second as a fallback while there is a single AdGuard |
| `bastion_netplan_interface` | `eth0` | the id cloud-init gave the NIC |
| `bastion_netplan_file` | `/etc/netplan/60-bastion-routes.yaml` | |
| `bastion_nft_table` | `bastion` | the `inet` table |
| `bastion_nft_conf` | `/etc/nftables.conf` | loaded at boot by `nftables.service` |
| `bastion_state_dir` | `/var/lib/bastion-firewall` | candidate and revert files |
| `bastion_ssh_sources` | `[]` | addresses allowed to ssh in besides the tailnet interface, for a controller that is not on the tailnet yet (OPNsense's home-LAN address, behind which one is NATed). Tailnet logins arrive on the tailnet interface and need no entry. A `/0` is refused. Empty it once every controller uses the tailnet |
| `bastion_tailscale_interface` | `tailscale0` | |
| `bastion_tailnet_tcp_ports` | `[22]` | TCP ports the tailnet interface accepts; must contain 22 (the run stops otherwise). Add 443 when `tailscale serve` publishes a local service, such as T3 Code |
| `bastion_extra_egress` | `[]` | other single destinations a service on the bastion needs: `{address, port, why}`, one IPv4 host and one TCP port each; the reason is written next to the rule; the run stops on anything wider |
| `bastion_ssh_extra_hosts` | `[]` | hosts outside the `admin_keys` groups (the firewall, the work VMs): `{name, address, user, key, aliases}`, one `ssh_config` block each with key `~/.ssh/<key>`. The key is made by hand and authorized on the host; the address needs a `bastion_extra_egress` entry for port 22 (the run stops otherwise) |
| `bastion_ingest_urls` | `loki_write_url` and `prometheus_remote_write_url` | an IPv4 host and port gets its own rule |
| `bastion_firewall_revert_minutes` | `3` | |
| `bastion_firewall_confirm_timeout` | `60` | seconds to wait for the new connection; keep below the revert time |
| `bastion_ssh_config` | `<home>/.ssh/config` | |
| `bastion_ssh_control_persist` | `5m` | every fleet `Host` block shares one connection per host, kept this long after its last session (`ControlMaster auto`, socket `~/.ssh/cm-%C`); empty turns it off. `ssh -O exit <host>` closes one, for example after a key or firewall change |

The Tailscale tag and auth key are in `inventory/group_vars/bastions/main.yml`:
the tag is `tag:bastion`, and the key is read from the `BASTION_TS_AUTHKEY`
environment variable at run time.
