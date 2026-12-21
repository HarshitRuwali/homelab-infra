# Setup

This is the canonical procedure for installing the stack on a host. Run every
command on that host. The installer is a dry run unless you pass `--apply`.

## Prerequisites

| Needed | Check |
|---|---|
| Docker Engine with the Compose plugin | `docker compose version` |
| The media share mounted at `MEDIA_ROOT` (default `/mnt/storage`), with a `Torrent` directory in it | `findmnt /mnt/storage` and `ls /mnt/storage/Torrent` |
| `/dev/net/tun`, which gluetun needs for WireGuard | `ls -l /dev/net/tun` |
| root, or a user with `sudo` | The installer runs its privileged steps through `sudo` unless it is already root |
| `tailscale`, logged in (optional) | `tailscale status`. Without it, or with `--no-tailscale-serve`, the WebUIs stay on `127.0.0.1` only |

The media share must be owned by `MEDIA_UID:MEDIA_GID` (default
`100000:100000`), so that downloads get the same owner as the rest of it.

The installer checks all of this before it changes anything and stops with a
message if a requirement is missing. It also stops if a WebUI port is already
taken by something other than this stack: `QBT_WEBUI_PORT` (default `8081`),
and the fixed `9696` (Prowlarr), `7878` (Radarr) and `8989` (Sonarr).

Radarr and Sonarr import into `MEDIA_ROOT/media/movies` and
`MEDIA_ROOT/media/tv`; the installer creates both if they are missing.

## 1. Review the settings

Settings live in `.env.example`, which the installer copies to
`MEDIA_DIR/.env` on the first run and never overwrites afterwards.

| Key | Default | Meaning |
|---|---|---|
| `TZ` | `Asia/Kolkata` | Time zone for the containers |
| `MEDIA_DIR` | `/opt/media` | Where the stack lives on the host: `compose.yaml`, `.env`, config, secrets. Install-time only, see below |
| `MEDIA_ROOT` | `/mnt/storage` | The media share on the host |
| `MEDIA_UID`, `MEDIA_GID` | `100000` | Owner of the files on the share |
| `QBT_WEBUI_PORT` | `8081` | qBittorrent WebUI port, on `127.0.0.1` and the tailnet only |
| `MEDIA_SUBNET` | `172.20.0.0/16` | Subnet of the compose network (`media_default`), fixed so it does not renumber. Must not overlap another Docker network on the host: check `docker network ls` first. On an existing host it must equal what `docker network inspect media_default` reports |
| `PLEX_HOST_ADDRESS` | none, **required** | The host's tailnet IPv4 address (`tailscale ip -4`). The arr apps notify Plex there, and `gluetun-music`'s firewall allows exactly it as a `/32`. Per host, so it has no default: `compose.yaml` and `install.sh` stop with a message while it is empty. Set it in `.env.example` before the first install, or in `MEDIA_DIR/.env` after |
| `QBT_MEM_LIMIT` | `512m` | Memory cap for `qbittorrent` |
| `GLUETUN_MEM_LIMIT` | `192m` | Memory cap for `gluetun` |
| `PLEX_TUNNEL_MEM_LIMIT` | `128m` | Memory cap for `plex-tunnel` |
| `PROWLARR_MEM_LIMIT` | `384m` | Memory cap for `prowlarr` |
| `RADARR_MEM_LIMIT` | `1g` | Memory cap for `radarr` |
| `SONARR_MEM_LIMIT` | `1g` | Memory cap for `sonarr` |
| `FLARESOLVERR_MEM_LIMIT` | `2g` | Memory cap for `flaresolverr` |
| `GLUETUN_MUSIC_MEM_LIMIT` | `192m` | Memory cap for `gluetun-music` (the second tunnel: the arr apps, FlareSolverr, Sockseek) |
| `SOCKSEEK_MEM_LIMIT` | `1g` | Memory cap for `sockseek` |
| `WALKMAN_MEM_LIMIT` | `1g` | Memory cap for `walkman` |
| `PLEX_TUNNEL_METRICS_PORT` | `20241` | Loopback port of the `plex-tunnel` metrics endpoint that its healthcheck queries |

To change a value before the first install, edit `.env.example`. After the
first install, edit `MEDIA_DIR/.env` and run the installer again.

`MEDIA_DIR` is the exception. It is chosen at install time, from the
environment or `.env.example`:

```bash
MEDIA_DIR=/srv/media ./install.sh --apply
```

Do not edit the `MEDIA_DIR=` line in the installed `.env` afterwards. The
installer reads `MEDIA_DIR` from the environment or `.env.example`, while
`docker compose` reads it from the installed `.env`, so the two would point at
different directories. The installer stops with a message if the line in an
existing `.env` differs from the `MEDIA_DIR` in use. To move the stack, install
it again with the new `MEDIA_DIR` and move the state by hand.

## 2. Create the secret files

The VPN tunnels and the Cloudflare tunnel each need a secret that is never part
of this repository. [Secrets](secrets.md) explains what goes in each file and how
to write it without it reaching your shell history. In short, you need:

- `/opt/media/secrets/wireguard_music_private_key`, for `gluetun-music`. Required:
  `--apply` stops before changing anything without it, because the arr apps and
  FlareSolverr run inside that tunnel. A dry run only warns.
- `/opt/media/secrets/plex-tunnel.env`, for `plex-tunnel` (optional)
- `/opt/media/secrets/wireguard_private_key`, for `gluetun` (optional)

A fourth file, `gluetun_control_auth.toml`, needs no action: the installer
generates it (see [Secrets](secrets.md#gluetun_control_authtoml)). The last two
files above can come later. The installer starts only the services whose secret
is in place: Plex always, `plex-tunnel` once its file exists, `gluetun` and
`qbittorrent` once the key exists, and the arr services with
`gluetun-music`.

## 3. Preview, then install

```bash
cd media
./install.sh                    # dry run: every action is printed, nothing changes
./install.sh --apply            # create the directories, copy the files, pull and start
```

`./install.sh --help` lists the options. With `--apply` the installer:

1. runs the preflight checks above;
2. validates `compose.yaml` against a scratch directory holding empty stand-in secrets, before anything is installed, so a broken file never replaces the installed copy;
3. creates `MEDIA_DIR`, `MEDIA_DIR/secrets` (mode 0700, root) and the `config/plex`, `config/qbittorrent`, `config/prowlarr`, `config/radarr`, `config/sonarr` and `transcode` directories (owned by `MEDIA_UID:MEDIA_GID`), and `media/movies` and `media/tv` on the share if they are missing (plain `mkdir`, no owner or mode, because an exFAT share refuses both);
4. generates `MEDIA_DIR/secrets/gluetun_control_auth.toml` if it is missing, copies `compose.yaml` to `MEDIA_DIR` and creates `MEDIA_DIR/.env` if it is not there yet, and installs the systemd drop-in `docker.service.d/media-storage.conf` (`WantsMountsFor=` the value of `MEDIA_ROOT`, systemd 256 or later), so at boot Docker starts after the share's mount. A mount that fails or is restarted does not take Docker down with it, see [Operations](operations.md#resource-limits-logs-and-health) for the behaviour and for removing the drop-in;
5. seeds `MEDIA_DIR/config/qbittorrent/qBittorrent/qBittorrent.conf` if it does not exist (see below);
6. pulls the images and starts the services whose secrets are in place, and, with the second key, `gluetun-music` with Prowlarr, Radarr, Sonarr and FlareSolverr;
7. publishes the WebUIs on the tailnet with `tailscale serve` if `tailscale` is installed: qBittorrent's (only if the VPN key exists) and Prowlarr's, Radarr's and Sonarr's. With `--no-tailscale-serve` it skips that and, if `tailscale` is installed, removes an existing serve for each of those ports (for example `tailscale serve --tcp 8081 off`);
8. verifies the result.

### The qBittorrent configuration file

gluetun's port-forward hook sets qBittorrent's listen port by calling its API
on `127.0.0.1` without a login, which needs `WebUI\LocalHostAuth=false`. On a
fresh install the installer therefore creates
`MEDIA_DIR/config/qbittorrent/qBittorrent/qBittorrent.conf` (owner
`MEDIA_UID:MEDIA_GID`, mode 0640) with exactly:

```ini
[Preferences]
WebUI\Port=8081
WebUI\LocalHostAuth=false
```

`WebUI\Port` is the value of `QBT_WEBUI_PORT`. The installer never modifies an
existing `qBittorrent.conf`. A file migrated from another host is adapted by
hand, see [Migration](migration.md#qbittorrent). In a dry run the step is
printed like the others. The reasoning is in
[Security](security.md#webui-authentication-and-localhostauth).

Re-run `./install.sh --apply` after any change to `compose.yaml` or after adding
a secret. It is idempotent.

## 4. Verify

The installer's last step checks these, and fails with a message when one does
not hold:

- Plex answers on `http://127.0.0.1:32400/identity`.
- When the VPN key exists: gluetun becomes healthy, its public IPv4 address differs from the host's (the installer stops if it cannot determine the host's address), and the qBittorrent WebUI answers `200` on `127.0.0.1:8081`. Plex and the WebUI are polled for up to about two minutes, since both can take a while to start.
- Always: `gluetun-music` becomes healthy and its public IPv4 address differs from the host's, Prowlarr, Radarr and Sonarr answer on `127.0.0.1:9696`, `:7878` and `:8989` with `200`, `301`, `302` or `401` (they redirect to a login page), both gluetun control servers answer an unauthenticated request with `401` (asked from inside the `prowlarr` and `qbittorrent` containers), FlareSolverr answers from inside the `prowlarr` container (`docker exec prowlarr curl http://localhost:8191/`), and Prowlarr's public IPv4 address equals `gluetun-music`'s, which proves the apps leave through the tunnel (see [step 9 in Prowlarr, Radarr and Sonarr](arr.md#9-check-that-the-apps-leave-through-the-vpn)).

To check by hand:

```bash
docker compose -p media ps                      # every service running, gluetun healthy
docker exec gluetun wget -qO- https://ipv4.icanhazip.com   # the VPN exit address
curl -4s https://ipv4.icanhazip.com                        # the host's address; must differ from the line above
```

Open the qBittorrent WebUI at `http://127.0.0.1:8081` on the host, or over the
tailnet at the host's tailnet name on port 8081. Prowlarr, Radarr and Sonarr
are on ports 9696, 7878 and 8989 the same way. They start unconfigured: follow
[Prowlarr, Radarr and Sonarr](arr.md) to wire them to qBittorrent, an indexer
and Plex.

If you are moving an existing Plex library and torrents in, do that before the
first start. See [Migration](migration.md).
