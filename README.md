# homelab-infra

> Everything that keeps a self-hosted homelab running, as code: fleet
> automation, monitoring, off-site backup, and a semantic memory service for
> AI agents.

[![Deploy docs](https://github.com/HarshitRuwali/homelab-infra/actions/workflows/deploy-docs.yml/badge.svg)](https://github.com/HarshitRuwali/homelab-infra/actions/workflows/deploy-docs.yml)
[![Documentation](https://img.shields.io/badge/docs-harshitruwali.github.io-3f51b5)](https://harshitruwali.github.io/homelab-infra/)
[![Ansible](https://img.shields.io/badge/Ansible-EE0000?logo=ansible&logoColor=white)](https://harshitruwali.github.io/homelab-infra/ansible/)
[![Grafana](https://img.shields.io/badge/Grafana-F46800?logo=grafana&logoColor=white)](https://harshitruwali.github.io/homelab-infra/monitoring/)
[![Proxmox](https://img.shields.io/badge/Proxmox-E57000?logo=proxmox&logoColor=white)](https://www.proxmox.com/)

Nine independent modules covering a Proxmox and Tailscale estate: Debian VMs,
LXC containers, Raspberry Pis and one bare-metal hypervisor. Every machine is
configured, patched and observed the same way, and every automated action
writes a metric, so **"it updates itself" can never quietly become "it broke
itself three weeks ago"**.

## Modules

| | Module | What it does | Docs |
|---|---|---|---|
| 🤖 | [**`ansible/`**](ansible/README.md) | Fleet control plane. Installs collectors, applies patches, updates containers, onboards hosts, provisions alerting. | [site](https://harshitruwali.github.io/homelab-infra/ansible/) |
| 📊 | [**`monitoring/`**](monitoring/README.md) | Central Grafana, Prometheus, Loki and Alloy. Dashboards, alert rules, Matrix notifications. | [site](https://harshitruwali.github.io/homelab-infra/monitoring/) |
| 🧠 | [**`memory/`**](memory/README.md) | Self-hosted semantic memory for AI agents. PostgreSQL and Qdrant behind FastAPI, with an MCP server. | [site](https://harshitruwali.github.io/homelab-infra/memory/) |
| 💾 | [**`s3-backup/`**](s3-backup/README.md) | Nightly off-site backup of Immich and Nextcloud to Amazon S3, with restores drilled monthly. | [site](https://harshitruwali.github.io/homelab-infra/s3-backup/) |
| 🤖 | [**`aibox-model-queue/`**](aibox-model-queue/README.md) | Proxy in front of the AI box's llama.cpp llama-server (:8090): model serialization, tool-schema cleaning, reasoning off-switch. | [README](aibox-model-queue/README.md) |
| 🖥️ | [**`proxmox/`**](proxmox/README.md) | Builds a VM template and creates VMs and containers from the images already on the hypervisor, plus firewalled VMs leased to other people. Dry run by default. | [README](proxmox/README.md) |
| 🛡️ | [**`security/`**](security/README.md) | Wazuh, CrowdSec, AdGuard Home and Greenbone on four small guests, with Suricata and NetFlow capture on the firewall and its logs in Loki. Open source throughout. | [site](https://harshitruwali.github.io/homelab-infra/security/) |
| 📓 | [**`vault-viewer/`**](vault-viewer/README.md) | Read-only web viewer for an Obsidian vault on a Tailscale address, with search, live reload and PDF export. Treats vault content as untrusted. | [site](https://harshitruwali.github.io/homelab-infra/vault-viewer/) |
| 🎬 | [**`media/`**](media/README.md) | Plex, and qBittorrent behind a ProtonVPN WireGuard tunnel with port forwarding, as one Docker Compose stack. Remote Plex access through a Cloudflare tunnel, the WebUI on the tailnet only. | [site](https://harshitruwali.github.io/homelab-infra/media/) |
| 🌐 | [**`ingress/`**](ingress/README.md) | HTTPS `.lan` names for web UIs on the LAN and the tailnet. One small LXC runs Caddy with its own CA and two dnsmasq instances. | [site](https://harshitruwali.github.io/homelab-infra/ingress/) |

Each module stands alone. Nothing here requires you to run the others, and
every directory's README is a complete quick start by itself.

## How it fits together

```mermaid
flowchart TB
    ANS["<b>ansible/</b><br/>fleet control plane"]

    subgraph fleet["The fleet: Proxmox VMs, LXCs, Raspberry Pis, bare metal"]
        direction LR
        COL["Alloy collector<br/>+ textfile exporters"]
        SVC["self-hosted services<br/>Immich · Nextcloud · <b>memory/</b>"]
    end

    MON["<b>monitoring/</b><br/>Grafana · Prometheus · Loki"]
    SEC["<b>security/</b><br/>Wazuh · CrowdSec · Suricata"]
    MTX["Matrix room"]
    S3["<b>s3-backup/</b><br/>Amazon S3"]

    ANS -->|"configures · patches · onboards"| fleet
    fleet -->|"agent events<br/>FIM · logs · behaviour"| SEC
    ANS -->|"provisions dashboards<br/>and alert rules"| MON
    COL -->|"metrics + logs<br/>HTTPS, Basic Auth"| MON
    MON -->|"alerts"| MTX
    SVC -->|"nightly restic + rclone"| S3
```

`ansible/` puts software on machines and keeps it current. `monitoring/`
explains what the resulting telemetry means. That is the boundary between the
two, and it is why they are separate modules with separate docs.

## Quick start

Pick the module you need. Every command runs from the repository root.

To put a module on the host it runs on, `homelab.sh` does it over SSH: it
checks the host's prerequisites, runs the module's own dry run there, and
installs with `--apply` (missing apt packages included). `./homelab.sh --help`
has the details.

```bash
./homelab.sh list                                        # modules, hosts, prerequisites
./homelab.sh check media root@media-host                 # prerequisites only
./homelab.sh install media root@media-host               # dry run, changes nothing
./homelab.sh install media root@media-host --apply
./homelab.sh install memory root@db-host --role storage --dest /root/memory
```

Without a checkout, the one-line installer fetches the repository and runs
`homelab.sh` (HOST `local` is the machine it runs on; `HOMELAB_REF` pins a tag
or commit):

```bash
curl -fsSL https://raw.githubusercontent.com/HarshitRuwali/homelab-infra/master/get.sh | sudo bash -s -- install media local
curl -fsSL https://raw.githubusercontent.com/HarshitRuwali/homelab-infra/master/get.sh | sudo bash -s -- install media local --apply
```

<details>
<summary><b>🤖 Configure the fleet</b></summary>

```bash
cd ansible
cp inventory/hosts.example.yml inventory/hosts.local.yml   # then edit it
ansible-playbook playbooks/preflight.yml    # read-only, changes nothing
ansible-playbook playbooks/site.yml         # everything, idempotent
```

`site.yml` **configures** the machinery; it does not itself install packages or
pull images. Those apply on a schedule: 03:00 for packages, 04:00 for
containers. Nothing ever reboots a machine, except hosts in the opt-in
`desk_appliances` group (`ansible/roles/desk_appliance`).

Two host-class playbooks sit outside `site.yml` and run on purpose:
`playbooks/tailscale-node.yml` (a host on the tailnet, with services published
over `tailscale serve`) and `playbooks/image-registry.yml` (the on-prem container
image registry). See `ansible/roles/tailscale_node` and
`ansible/roles/image_registry`.

</details>

<details>
<summary><b>📊 Bring up the monitoring stack</b></summary>

```bash
cd monitoring
cp .env.example .env                        # set the two passwords and the domain
scripts/monitoring.sh central up            # Docker Compose
# or, for a native systemd LXC:
scripts/lxc-install.sh central
```

Ports bind to `127.0.0.1`. Put your own TLS reverse proxy in front, or use the
nginx config the LXC installer writes.

</details>

<details>
<summary><b>🧠 Run the memory service</b></summary>

```bash
cd memory
cp .env.example .env                        # then fill in POSTGRES_PASSWORD
mkdir -p memory-service/data/{qdrant,postgres,redis} api-service/logs
docker compose up -d --build
```

The API comes up on `http://localhost:8088`, with Swagger UI at `/docs`. It
needs an embedding model reachable at `AI_VM_HOST:EMBED_PORT`; without one,
`/health` is green but every write returns 502.

</details>

<details>
<summary><b>💾 Set up off-site backup</b></summary>

```bash
cd s3-backup
sudo ./install.sh --secrets aws             # on the server that has the HDD
```

Deploys to `/opt/s3-backup`, builds the pinned runner image, writes the config
by inspecting your running containers, and enables the timers. It then prints
the commands that finish the job.

</details>

<details>
<summary><b>📓 Serve a vault in the browser</b></summary>

```bash
cd vault-viewer
./install.sh --bind 100.64.0.10 --tailnet-user you@github ~/obsidian
```

Installs one Python file and a systemd user unit, then checks that the server
answers. Open `http://100.64.0.10:7777` from your own tailnet devices. Add
`--install-pdf-runtime` for PDF export (a pinned headless Chromium, no docker).

</details>

<details>
<summary><b>🎬 Run Plex and qBittorrent behind a VPN</b></summary>

```bash
cd media
./install.sh                                # dry run: prints every action
./install.sh --apply                        # deploys to /opt/media
```

Needs the media share mounted, `/dev/net/tun`, and two root-only secret files
in `/opt/media/secrets` (a Cloudflare tunnel token and a ProtonVPN WireGuard
key). Plex starts without them; the tunnel and the VPN wait for their secret.

</details>

<details>
<summary><b>🌐 Give web UIs HTTPS names under .lan</b></summary>

```bash
cd ingress
sudo mkdir -p /etc/ingress/cas
sudo cp sites.example.tsv /etc/ingress/sites.tsv    # then edit it
sudo cp hosts.example.tsv /etc/ingress/hosts.tsv    # then edit it
sudo ./install.sh                           # dry run: renders, validates, changes nothing
sudo ./install.sh --apply
```

Run on a small Debian LXC that is on the home LAN and the tailnet, with Caddy,
dnsmasq and Tailscale installed. It prints the SHA-256 fingerprint of the
root certificate your devices need to trust once.

</details>

> [!IMPORTANT]
> **Run Ansible from `ansible/`, never from here.** `ansible/ansible.cfg`
> resolves `inventory` and `roles_path` relative to the working directory, and
> Ansible reads a config file only from the directory it was invoked in. From
> the repository root it silently loads no inventory, no roles and no vault
> password, then fails in a way that looks like a permissions problem.

## Layout

```text
homelab.sh      Installs or updates a module on its host over SSH, dry run first
get.sh          One-line installer: fetches the repository and runs homelab.sh
ansible/        Playbooks, roles, inventory. At the root, not under monitoring/,
                because patching and onboarding apply to every machine
monitoring/     Central stack, dashboards, alert rules, install scripts
memory/         api-service/, memory-service/, mcp-server/, ingestion scripts
s3-backup/      restic and rclone automation, installer, restore drills
aibox-model-queue/
                Serializing proxy for a shared LM Studio host
vault-viewer/   artifacts.py: read-only Obsidian vault viewer, installer, tests
media/          compose.yaml: Plex and qBittorrent behind gluetun, installer, tests
ingress/        render.sh, install.sh: Caddy and dnsmasq for https://<name>.lan
proxmox/        pve-guest.sh: VM template, new VMs and containers
docs-landing/   The static index page of the published docs site
tests/           tests/run.sh runs every module's test suites (CONTRIBUTING.md, Tests)
.github/        Workflows (docs, releases, PR checks) and the scripts they run
CONTRIBUTING.md Commit messages, pull requests, versioning and the release flow
release-please-config.json
                Per-module release settings (.release-please-manifest.json
                holds the last released versions)
```

## Documentation

One MkDocs Material site per documented module plus a landing page, on one GitHub Pages site:

| Path | Source |
|---|---|
| [`/`](https://harshitruwali.github.io/homelab-infra/) | `docs-landing/index.html` |
| [`/ansible/`](https://harshitruwali.github.io/homelab-infra/ansible/) | `ansible/mkdocs.yml` |
| [`/monitoring/`](https://harshitruwali.github.io/homelab-infra/monitoring/) | `monitoring/mkdocs.yml` |
| [`/memory/`](https://harshitruwali.github.io/homelab-infra/memory/) | `memory/mkdocs.yml` |
| [`/s3-backup/`](https://harshitruwali.github.io/homelab-infra/s3-backup/) | `s3-backup/mkdocs.yml` |
| [`/aibox-model-queue/`](https://harshitruwali.github.io/homelab-infra/aibox-model-queue/) | `aibox-model-queue/mkdocs.yml` |
| [`/security/`](https://harshitruwali.github.io/homelab-infra/security/) | `security/mkdocs.yml` |
| [`/vault-viewer/`](https://harshitruwali.github.io/homelab-infra/vault-viewer/) | `vault-viewer/mkdocs.yml` |
| [`/media/`](https://harshitruwali.github.io/homelab-infra/media/) | `media/mkdocs.yml` |
| [`/ingress/`](https://harshitruwali.github.io/homelab-infra/ingress/) | `ingress/mkdocs.yml` |

```bash
cd ansible                                  # or monitoring, memory, s3-backup, aibox-model-queue, security, vault-viewer, media, ingress
python3 -m venv .venv
.venv/bin/pip install -r docs/requirements.txt
.venv/bin/mkdocs serve                      # live preview on :8000
```

The configs share the same Material theme and pinned dependencies, with
each site's name, URL and navigation tailored to its module. **Keep shared
theme and dependency changes aligned across all of them.** Pull
requests build every site with `--strict`, which turns a broken link or a page
missing from the nav into a failure rather than a warning nobody reads.

Details, including the manual GitHub Pages step that cannot be automated, are
in [Building the docs](https://harshitruwali.github.io/homelab-infra/ansible/reference/tooling/).

## Versioning

Each module has its own [SemVer](https://semver.org) version, because each
stands alone. A release is tagged `<module>-vX.Y.Z` (for example
`monitoring-v0.2.0`) and published as its own GitHub release, which carries the
release notes (the same notes go into the module's `CHANGELOG.md`). Versions and notes come from
[Conventional Commits](https://www.conventionalcommits.org). The commit rules,
the release flow and pinned deploys are in [CONTRIBUTING.md](CONTRIBUTING.md).

## Secrets

Nothing in this repository holds a plaintext credential, and no workflow holds a
repository secret either (the release workflow uses only the built-in
`GITHUB_TOKEN`).

| What | Where it lives |
|---|---|
| Stack configuration | local `.env` files, gitignored |
| Ansible inventory | `ansible/inventory/hosts.local.yml`, **gitignored** |
| Ansible vault contents | `ansible/inventory/group_vars/all/vault.yml`, committed but **encrypted** |
| The vault password | `~/.config/ansible/monitorting-vault-pass`, outside this repository |
| Backup credentials | `/etc/s3-backup/` on the server, or AWS Secrets Manager |

The inventory is gitignored rather than merely tidy: this repository is public,
and an inventory is a complete map of the estate, including which box to hit to
blind the monitoring.

> [!CAUTION]
> **Two passwords are unrecoverable and live only outside this repository.**
> The Ansible vault password, without which `vault.yml` is lost, and the restic
> password, without which every S3 snapshot is permanently unreadable. Losing
> the AWS account loses that one *and* the backups together. Keep offline
> copies of both. See [Secrets](s3-backup/docs/secrets.md).
