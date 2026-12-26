# media

Plex, qBittorrent, Prowlarr, Radarr, Sonarr and FlareSolverr as one Docker
Compose stack on a single host. Plex is reachable remotely through a Cloudflare
tunnel, with no router port open. qBittorrent shares a network namespace with
gluetun, a ProtonVPN WireGuard client with NAT-PMP port forwarding, so every
torrent packet leaves through the VPN or does not leave at all. Prowlarr,
Radarr and Sonarr find and import media, with FlareSolverr for indexers behind
a Cloudflare challenge. All four share the network namespace of a second
ProtonVPN tunnel, `gluetun-music`, so they leave the host through it or not at
all (see [Prowlarr, Radarr and Sonarr](docs/arr.md)). Only Plex uses the host's
address. The qBittorrent,
Prowlarr, Radarr and Sonarr WebUIs are published on `127.0.0.1` and,
optionally, the tailnet.

Optionally, a `music` profile fetches Spotify playlists from Soulseek over that
same second tunnel and builds an MP3 folder for a Walkman; see
[Music for the Walkman](docs/music.md).

**Documentation:** <https://harshitruwali.github.io/homelab-infra/media/>

## Quick start

Run on the host that will run the stack, as root or as a user with sudo.

Needs the Docker Compose plugin, the media share mounted at `MEDIA_ROOT`
(default `/mnt/storage`, with a `Torrent` directory in it; the installer adds
`media/movies` and `media/tv`), `/dev/net/tun`, and
optionally the `tailscale` CLI. The secret files are described in
[Secrets](docs/secrets.md). Plex's tunnel token and the first VPN key can come
later, and each service that needs one waits for it, but `--apply` stops without
the second WireGuard key (`gluetun-music`, which the arr apps and FlareSolverr
run inside).

```bash
cd media
./install.sh                                # dry run: prints every action, changes nothing
./install.sh --apply                        # copies the stack to /opt/media and starts it
```

Before the first run set `PLEX_HOST_ADDRESS` (the host's tailnet IPv4 address) in
`.env.example`: it has no default, and the installer stops without it. The
installer creates `/opt/media/.env` from `.env.example` on the first run
and never overwrites it afterwards. On a fresh install it also seeds
qBittorrent's configuration with the setting the VPN port-forward hook needs.
Add `--no-tailscale-serve` to keep the WebUIs off the tailnet; if
`tailscale` is installed, that also removes an existing `tailscale serve` for
each WebUI port. [Setup](docs/setup.md) has the full
procedure, including how to create the secret files and how to verify the
result. Prowlarr, Radarr and Sonarr start unconfigured; wire them up with
[Prowlarr, Radarr and Sonarr](docs/arr.md).

## Layout

```text
compose.yaml    The stack: plex, plex-tunnel, gluetun, qbittorrent,
                prowlarr, radarr, sonarr, flaresolverr, gluetun-music, and
                the optional music profile (sockseek, walkman)
music/          The music job: walkman.py, music-sync and its systemd units
.env.example    Per-host settings, copied to MEDIA_DIR/.env on the first run
install.sh      Dry-run-first installer
tests/          Compose, docs-consistency, installer, walkman and property tests
docs/           MkDocs source for the published site
  javascripts/  diagram-zoom.js: click a diagram to zoom and pan it
  stylesheets/  diagram-zoom.css: styles for that viewer
mkdocs.yml      Site configuration
```

## Documentation

| Page | Covers |
|---|---|
| [Overview](docs/index.md) | What runs where, and what is exposed |
| [Setup](docs/setup.md) | Prerequisites, installing, verifying |
| [Secrets](docs/secrets.md) | The secret files and how to write them safely |
| [Prowlarr, Radarr, Sonarr](docs/arr.md) | Wiring the automation apps to qBittorrent, the indexer and Plex |
| [Music for the Walkman](docs/music.md) | Optional: Spotify playlists and an old backup, fetched from Soulseek and built as MP3 for the Walkman |
| [Operations](docs/operations.md) | Updating images, checking the VPN, logs, rollback, state |
| [Security](docs/security.md) | Exposure model and the reasons for each choice |
| [Migration](docs/migration.md) | Moving an existing Plex and qBittorrent from LXC containers |

A diagram on the site opens full screen when you click it. Scroll or pinch to
zoom, drag to pan, `0` fits it to the screen, Esc closes it. The viewer is
`docs/javascripts/diagram-zoom.js` and `docs/stylesheets/diagram-zoom.css`,
both loaded by `mkdocs.yml`, and it applies to every diagram written as a
`mermaid` fence. Material fetches Mermaid itself from unpkg, so diagrams, in the
local preview too, need internet access.

Preview the site locally:

```bash
python3 -m venv .venv
.venv/bin/pip install -r docs/requirements.txt
.venv/bin/mkdocs serve                      # live preview on :8000
```

## Tests

Run from this directory:

```bash
./tests/run.sh                              # everything below
./tests/compose-test.sh                     # rendered compose file: ports, network, secret
./tests/docs-consistency-test.sh            # docs against the code, and the files mkdocs.yml loads
./tests/install-test.sh                     # install.sh against fake docker and tailscale
./tests/walkman-test.sh                     # walkman.py name helpers and upgrade planning, in a python container
./tests/properties-test.py                  # every service, port, mount, secret and setting checked against its invariant
```

The compose, docs and properties tests need only `docker` with the Compose plugin and `python3`
(the properties test also needs PyYAML); the walkman test also pulls a python image. The
install test fakes every external command and needs no Docker at all. None of
them starts a container or touches `/opt/media`.
