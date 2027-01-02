# Fleet Automation

Ansible control plane for every host in the homelab. It owns the Grafana Alloy
collector config, the textfile exporters that report pending updates and disk
health, the package patching policy, the container update timers, and the
provisioned Grafana dashboards and alert rules.

**📖 Documentation: <https://harshitruwali.github.io/homelab-infra/ansible/>**

Source under [`docs/`](docs/index.md); build it locally with
[Building the docs](docs/reference/tooling.md).

## Why it is at the repository root

It started inside `monitoring/`, and moved up when it stopped being about
monitoring alone: patching, container updates and host onboarding apply to
every machine, whatever stack it runs.

It has its own dedicated docs site, separate from the monitoring stack's. The
split follows the deployment boundary: **this site covers getting things onto
hosts and keeping them current**, while the
[monitoring site](https://harshitruwali.github.io/homelab-infra/monitoring/)
covers what the resulting telemetry means.

## Quick start

```bash
brew install ansible                            # macOS
# Debian/Ubuntu: python3 -m venv ~/.venvs/ansible
#                ~/.venvs/ansible/bin/pip install ansible

cd ansible                                      # from the repository root
cp inventory/hosts.example.yml inventory/hosts.local.yml   # then edit it
ansible-playbook playbooks/preflight.yml        # read-only, changes nothing
ansible-playbook playbooks/site.yml             # everything, idempotent
```

> [!IMPORTANT]
> **`cd ansible` first, always.** `ansible.cfg` resolves `inventory`,
> `roles_path` and `vault_password_file` relative to the working directory, and
> Ansible only reads a config file from the directory it was invoked in. Run
> `ansible-playbook ansible/playbooks/site.yml` from the repository root and it
> loads no inventory, no roles and no vault password, then fails in a way that
> looks like a permissions problem.

> [!IMPORTANT]
> `site.yml` **configures** the machinery; it does not itself install packages
> or pull images. Those apply on a schedule: **03:00** for packages, **04:00**
> for containers, both with jitter. Nothing here ever reboots a machine, with one
> opt-in exception: the `desk_appliance` role, for a host that is not in the
> patching groups.

New to Ansible? [Ansible concepts](docs/getting-started/ansible-basics.md)
assumes no prior knowledge and uses examples from this repository.

## Layout

```text
ansible.cfg                    inventory, roles_path and vault password, all
                               resolved relative to THIS directory
requirements.yml               the Ansible collections the playbooks use
docs/                          the MkDocs site published to GitHub Pages
docs/requirements.txt          pinned MkDocs toolchain
inventory/
  hosts.example.yml            template, committed; documents the group scheme
  hosts.local.yml              real estate map, GITIGNORED
  group_vars/all/main.yml      ingest URLs, collector defaults
  group_vars/all/vault.yml     committed, ansible-vault encrypted
  group_vars/<group>/main.yml  per-group overrides
  host_vars/<host>.yml         per-host pins
playbooks/                     entry points, see the table below
roles/                         one role per thing installed on a host
tests/                         consistency and property checks, run by hand; see the header of each (fix-properties-hypothesis-test.py runs itself in a container)
```

## Playbooks

| Playbook | What it does |
|---|---|
| `site.yml` | everything, in dependency order; safe to re-run, `changed=0` on a clean fleet |
| `preflight.yml` | read-only reachability and privilege checks; run before every rollout phase |
| `onboard.yml` | one new host, from "it is in the inventory" to "visible in Grafana" |
| `collectors.yml` | the Alloy collector on every monitored host |
| `update-metrics.yml` | apt and reboot-required textfile exporter |
| `dell-fan-boost.yml` | runs the Dell CPU fan at full speed while its package is hot, where `host_vars` enables it |
| `tplink-router.yml` | polls a TP-Link router for per-client traffic from a host on its LAN, where the host's inventory entry enables it |
| `internet-probe.yml` | tracks internet outages from one host per site (probes, ledger, metrics), where the host's inventory entry enables it |
| `mirror-usage.yml` | counts home internet usage per device from the ER605 port mirror on a spare NIC (capture, ledger, metrics), where the host's inventory entry enables it |
| `opnsense-exporter.yml` | the OPNsense API exporter in a container on a LAN Docker host, where the host's inventory entry enables it |
| `er605-snmp.yml` | household ISP monitoring: the ER605 over SNMPv3 (snmp_exporter and a poller in containers), where the host's inventory entry enables it |
| `lease-history.yml` | who leased the GPU and when, for good: copies the records of the GPU lease portal from Loki into PostgreSQL, with a Grafana datasource, where `lease_history_enabled` is set; also posts it to Matrix with `lease_history_matrix_enabled` |
| `network-history.yml` | long-term network history: a 90-day Prometheus tier, permanent daily rows and monthly views in PostgreSQL, the Grafana datasources, and `nethist` plus an agent skill and a nightly off-site dump of the history database where the host's inventory entry enables them |
| `unattended-upgrades.yml` | package patching policy |
| `docker-updates.yml` | container image update script, unit and timer |
| `force-updates.yml` | install every pending package **now**; still never reboots |
| `dashboards.yml` | the committed Grafana dashboards |
| `central-alerting.yml` | the Matrix relay and Grafana unified alerting |
| `rotate-collector-password.yml` | rotate the shared collector basic-auth password |
| `desk-appliance.yml` | the `desk_appliances` baseline: X11 autologin desktop, audio, serial, Bluetooth adapter quirks, Docker, security updates; not part of `site.yml` |
| `tailscale-node.yml` | the `tailscale_nodes` baseline: Tailscale installed, the host joined under a tag, local services published with `tailscale serve`; not part of `site.yml` |
| `bastion.yml` | the admin jump host (the `bastions` group): packages and collections, login keys, routes to the segments behind OPNsense, a host firewall with a timed revert, then the tailnet join under `tag:bastion`; not part of `site.yml`; see [the bastion guide](docs/fleet/bastion.md) |
| `lease-netlog.yml` | the network connection records of the leased VMs, fetched from the bastion; inert unless `lease_netlog_targets` is set; not part of `site.yml` |
| `ssh-hardening.yml` | the `ssh_hardened` group: keys only, no password logins, no agent forwarding, verbose auth logs, as one validated sshd drop-in; not fleet-wide, not part of `site.yml` |
| `matrix-seal.yml` | encrypts what programs send to Matrix, on `matrix_seal_hosts`; its logins are made by hand; not part of `site.yml`; see [Encrypted Matrix](docs/fleet/matrix-encryption.md) |
| `argus-guard.yml` | Argus's action limits on the bastion: the `argus` user without sudo, `/usr/local/sbin/argus-act` as its only privileged command, the approval flow; not part of `site.yml`; see [the Argus guide](docs/fleet/argus-guard.md) |
| `admin-keys.yml` | one key per host group, generated on the bastion and authorized on that group's hosts next to the existing keys, pinned with `from=` and `restrict`; not part of `site.yml` |
| `image-registry.yml` | the `image_registries` baseline: Docker, the private container image registry on loopback, weekly garbage collection; not part of `site.yml` |

Full reference: [Playbooks](docs/reference/playbooks.md).

## Roles

| Role | Installs |
|---|---|
| `alloy_collector` | Grafana Alloy, the collector on every monitored host |
| `update_metrics` | pending-package and reboot-required textfile exporter |
| `smart_metrics` | SMART disk health, bare metal only |
| `pve_guest_metrics` | names each Proxmox guest's NIC counters and reports tenant VMs' connections, packet-rate drops and firewall drops, PVE hosts only |
| `gpu_exporter` | NVIDIA GPU telemetry, autodetected off the host |
| `dell_fan_boost` | a fan boost controller for a Dell workstation's CPU fan, per host only |
| `tplink_router_poll` | per-client traffic from a TP-Link router (DEV2 web API) as textfile metrics, per host only |
| `internet_probe` | stdlib Python poller that probes the internet and the gateway, keeps an outage ledger and writes textfile metrics, per host only |
| `mirror_usage` | stdlib Python capture daemon that counts internet bytes per device from a switch port mirror, keeps an hourly ledger and writes textfile metrics, per host only |
| `opnsense_exporter` | `opnsense-exporter` for OPNsense API metrics, in a container, per host only; the firewall-side scripts in `files/opnsense/` |
| `lease_history` | the `lease-history` collector from Loki into its own PostgreSQL database on the memory LXC, the Grafana datasource, and opt-in Matrix messages |
| `network_history` | `prometheus-network` (90 days, federated), the `net-history` aggregator into PostgreSQL on the memory LXC, the Grafana datasources, the `nethist` client with its skill, and the optional nightly off-site backup of the history database |
| `er605_snmp` | the ER605 home router over SNMPv3: `snmp_exporter` and a stdlib poller in a compose project, with an hourly usage ledger, per host only |
| `unattended_upgrades` | apt patching policy, applied by group membership only |
| `docker_updates` | container image update timer |
| `grafana_dashboards` | the committed dashboard JSON |
| `grafana_alerting` | provisioned alert rules and contact points |
| `matrix_seal` | end-to-end encryption for programs that talk to Matrix; see `docs/fleet/matrix-encryption.md` |
| `matrix_webhook` | the local Grafana-to-Matrix relay |
| `desk_appliance` | an always-on X11 desk appliance; see `roles/desk_appliance/README.md` |
| `tailscale_node` | Tailscale on a host, joined under a tag, with `tailscale serve` publishing; see `roles/tailscale_node/README.md` |
| `image_registry` | the private container image registry; see `roles/image_registry/README.md` |
| `bastion` | the admin jump host: packages, routes, nftables firewall with a timed revert, ssh config; see `roles/bastion/README.md` |
| `admin_keys` | per-group ed25519 keys on the bastion and their `from=`-pinned authorization on the fleet; see `roles/admin_keys/README.md` |
| `argus_guard` | the infra agent's own user and `argus-act`, the one root-owned command it may run; see `roles/argus_guard/README.md` |
| `lease_netlog` | collector on the bastion for the connection records that `proxmox/lease-netlog-setup.sh` keeps in a leased VM |
| `sshd_hardening` | one validated sshd drop-in (keys only, no passwords); see `roles/sshd_hardening/README.md` |

## Inventory

Two axes, kept deliberately separate. **Platform then distro family**
(`lxc` → `lxc_debian`, `vm` → `vm_debian`, `pi` → `pi_debian`,
`metal` → `metal_debian`); every monitored host sits in exactly one leaf.
**Overlay groups** cut across that tree: `monitored`, `central`, `lan_guests`,
`autoupdate`, `no_autoupdate`, `tailscale_nodes`, `image_registries`, `bastions`, `ssh_hardened`,
`admin_keys_targets` (with its `admin_keys_<name>` children).

`hosts.example.yml` documents the whole scheme inline, including which level a
given variable belongs to and why. Start there.

> [!CAUTION]
> `inventory/hosts.local.yml` is gitignored and must stay that way. This
> repository is public, and an inventory is a complete map of the estate:
> ingest endpoint, internal addressing, valid usernames, and which box to hit
> to blind the monitoring. `group_vars/all/vault.yml` **is** committed, but it
> is ansible-vault encrypted; the point is encrypted-at-rest in git. The vault
> password lives at `~/.config/ansible/monitorting-vault-pass`, outside this
> repository, and must be backed up separately.

## Design commitments

- **Machines never reboot themselves**, under any policy, except hosts in the
  opt-in `desk_appliances` group, which reboot in a set window (Kali hosts
  only when `desk_appliance_updates_enabled` is set) and are kept
  out of `autoupdate` and `no_autoupdate`. Kernel updates
  therefore accumulate until a human acts, which is why
  `fleet-reboot-required-too-long` nags at seven days.
- **Patching is decided by inventory group membership only**, never by a
  conditional inside a role. A conditional inside a role is one typo away from
  auto-upgrading a hypervisor.
- **Capability is autodetected, policy is declared.** Whether a host *can* do
  something (Docker socket, NVIDIA GPU) is read off the host; whether it
  *should* is read off the inventory. The two are never conflated.
- **Alerting is provisioned from files.** Rules edited in the UI are not the
  source of truth, and rules deleted in the UI do not come back on their own.
- **Config is owned by Ansible**, not by the install scripts.
  `monitoring/scripts/lxc-install.sh` is a bootstrap path, guarded by a marker
  file so it can never revert what Ansible manages.

## Read next

| Section | Start at |
|---|---|
| Never used Ansible | [Getting started](docs/getting-started/index.md) |
| Set up the controller | [Controller setup](docs/fleet/setup.md) |
| Add a host | [Onboarding](docs/fleet/onboarding.md) |
| The admin jump host | [Bastion](docs/fleet/bastion.md) |
| What runs at what time | [What runs when](docs/fleet/schedules.md) |
| Something broke | [Troubleshooting](docs/fleet/troubleshooting.md) |
| Every variable | [Variables](docs/reference/variables.md) |
| What the telemetry means | [Monitoring stack](https://harshitruwali.github.io/homelab-infra/monitoring/) |
