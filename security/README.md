# Security Stack

Four small guests, plus Suricata and NetFlow capture on the firewall, that give a
homelab intrusion detection, host integrity monitoring, DNS filtering, flow visibility
and vulnerability scanning. Every piece is chosen so a single-hypervisor estate
can run it without a dedicated budget or a dedicated box.

Open source throughout.

The design assumption is that **the network perimeter is not enough**. A
firewall only sees traffic that crosses it, so anything sharing a layer 2
segment, or any multi-homed host, is invisible to it. That is why this stack
pairs a network sensor with host agents rather than relying on either alone.

Four guests, **8 vCPU, 15.5 GB RAM, 96 GB disk** in total, sized for roughly
15 monitored hosts at 30 day retention. Suricata and the NetFlow capture run on
the firewall itself and need no guest. Full specs, and the working behind each
number, in [docs/reference](docs/reference/index.md).

## Quick start

Provisioning is **dry run by default**. Nothing is created until you pass
`--apply`.

```bash
# on the Proxmox host, as root
./provision-security-stack.sh                    # show what would happen
./provision-security-stack.sh --apply            # create all four
./provision-security-stack.sh --apply --only sec-dns   # or one at a time
```

Storage IDs, bridges and SSH key are environment variables with defaults.
`sec-scan` goes on `BRIDGE_SANDBOX`, every other guest on `BRIDGE`:

```bash
STORAGE_SSD=local-lvm STORAGE_HDD=local-lvm BRIDGE=vmbr0 BRIDGE_SANDBOX=vmbr1 \
  SSH_PUBKEY=~/.ssh/id_ed25519.pub ./provision-security-stack.sh
```

Both storage tiers default to the same pool because a stock Proxmox install has
exactly one storage that accepts guest disks. Split them only after confirming
the second pool advertises `images` and `rootdir`; a backup target does not, and
the script will tell you so before it creates anything.

The two VMs boot from the Debian cloud image (`CLOUD_IMAGE_URL`, cached in
`CLOUD_IMAGE_CACHE`). It is fetched over https only (a redirect to plain http
fails) and checked against the `SHA512SUMS` file Debian publishes next to it
(`CLOUD_IMAGE_SUMS_URL`, derived from the image URL by default). A mismatch, or
an image name that is not listed exactly once, stops the run and removes the
partial file. A cached image is hashed again on every run and replaced if it no
longer matches. The checksum list comes from the same https host, so it
protects against corruption, a truncated transfer and a redirected fetch, not
against a compromise of that host; the detached signature is not checked. A
dry run downloads nothing.

The script refuses to run anywhere that is not a Proxmox host, refuses to run as
a non-root user, checks that each storage exists **and carries the content type
it is being asked for**, refuses to start if the requested RAM exceeds what the
host has available, and **skips any VMID that already exists** rather than
modifying it.

Then, inside each guest:

```bash
./install/install-sec-dns.sh            # dry run
./install/install-sec-dns.sh --apply    # execute
```

Recommended order, with the reasoning and the per-step cautions, is in
[Getting started](docs/getting-started/index.md#recommended-order). The short
version: `sec-dns` first, then CrowdSec, then Suricata on the firewall, then
Wazuh, then the rest.

## How it fits with the other modules

`security/` provisions the guests and installs the services. It does not own
the fleet or the dashboard:

- **Agents** are deployed by `ansible/roles/wazuh_agent`, enabled solely by
  membership of the `wazuh_agents` inventory group. Same contract as
  `autoupdate` gating patching.
- **Guest telemetry** uses the existing Alloy collector and update-metrics
  exporter. The `security_guests` inventory overlay identifies all four guests;
  their CPU, memory, disk, network, systemd metrics and logs feed the existing
  Grafana stack. Each has a committed Servers dashboard. See
  [Host monitoring](docs/getting-started/index.md#host-monitoring-in-grafana).
- **Alerts** are forwarded into Loki so `monitoring/`'s Grafana stays the single
  pane. The Wazuh dashboard is kept for deep investigation only.
- **Firewall streams** reach Loki beside Suricata's alerts: the filter log, the
  resolver log and a per-minute state table line. The Tenant Activity dashboard
  and the `tenant-*` alert rules in `monitoring/` read them. See
  [Wiring](docs/wiring/index.md#3-firewall-streams-and-flow-visibility).

## What's here

| Path | Contents |
|---|---|
| `provision-security-stack.sh` | Creates the four guests on Proxmox. Dry run by default. |
| `install/` | One installer per guest, same dry-run convention. |
| `opnsense/pfstats/` | The per-minute `pfstats` line the firewall writes to syslog, and its installer. Run on the firewall, not on a guest. See [Wiring](docs/wiring/index.md#pfstats). |
| `opnsense/leaseflows/` | What the leased VMs sent and received, per destination and site name, as syslog lines, and its installer. Run on the firewall. See [Wiring](docs/wiring/index.md#leaseflows). |
| `opnsense/segflows/` | Inter-segment traffic accounting from the firewall's NetFlow: Prometheus counters through node_exporter and a permanent ledger on the firewall, with its installer and removal. Run on the firewall, not on a guest. See [Routers and firewall](https://harshitruwali.github.io/homelab-infra/monitoring/monitoring/routers/#inter-segment-traffic). |
| `docs/` | The MkDocs site published at the link below. |

## Documentation

Full docs at
[harshitruwali.github.io/homelab-infra/security/](https://harshitruwali.github.io/homelab-infra/security/),
or in [`docs/`](docs/index.md):

- [Getting started](docs/getting-started/index.md), provisioning and install
- [What runs where](docs/components/index.md), per-guest services, ports, config files and logins
- [How it works](docs/understanding/index.md), the mental model: virtualisation, routing, detection internals
- [Architecture](docs/architecture/index.md), placement and tool selection
- [Wiring](docs/wiring/index.md), connecting it to Grafana, Loki and the firewall
- [Operations](docs/operations/index.md), retention, sizing and maintenance
- [Reference](docs/reference/index.md), guest specs, ports, licences
- [Security](docs/security.md), this stack's own posture

## Tests

```bash
./tests/run.sh                     # everything below
python3 -I tests/config-test.py    # the installers, upgrade and provisioning scripts against shims, and the docs
./tests/properties-test.sh         # Hypothesis properties: segflows, the Wazuh cleanup, _configure.py
```

`config-test.py` needs only python3, bash and curl (one check runs a real curl
against a local server and fails, not skips, when curl is missing). It runs
every installer script against shims that log each call and change nothing,
and against a sandboxed copy of the system directories it writes to, so it
checks what the scripts would do to a host: dry runs, the upgrade preflight and
holds, agent group creation, HTTPS-only downloads (no wget without
`--max-redirect=0`, the cloud image checksum check against a stubbed curl), and
the guest table against the docs. A defect that is found and not fixed at once
goes into its `KNOWN_VIOLATIONS` table (empty now): it is reported on every run,
and a check fails with "no longer a violation: remove it" once the code is fixed.
`properties-test.sh` runs in a `python:3.12-slim` container (or a python3 that
has `hypothesis` and `pyyaml`) and installs nothing on the host.
`PROP_EXAMPLES=N` changes the example count; the draws are fixed, and
`PROP_SEED=N` draws another set. `SECURITY_DIR_UNDER_TEST` points
either test at another copy of the module, for example the code before a fix.

## Licences

Suricata, CrowdSec, Wazuh, AdGuard Home and Greenbone are all open source. Per-tool licences are in
[docs/reference](docs/reference/index.md#licences).

## Authenticated bootstrap

Wazuh and CrowdSec require prepared credentials and server certificates
before `--apply`; see [Security bootstrap inputs](docs/security.md#bootstrap-inputs).
Existing guests use `install/configure-sec-wazuh.sh` or
`install/configure-sec-crowdsec.sh` to apply these settings without reinstalling.
Keep Wazuh enrollment blocked during the initial vendor installation, and
prepare all CrowdSec clients for HTTPS before changing an existing LAPI.
