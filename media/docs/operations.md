# Operations

Commands below run on the host. `docker compose -p media` addresses the stack
from any directory; add `sudo` if your user cannot reach the Docker socket.
State and the installed compose file live in `MEDIA_DIR` (default `/opt/media`).

## Update the images

Every image in `compose.yaml` follows `:latest`, except the two gluetun
services, which follow `:v3`: gluetun's `:latest` is a development build, and
`v3` is its stable release line. The fleet's nightly container updater (the
Ansible role `docker_updates`, `fleet-docker-update.timer` on cloud-services)
pulls whatever tag the compose file names, so it keeps pulling new `v3`
releases, and runs `docker compose up -d` on the project, which recreates every
service whose image changed. Nothing here needs a commit for a new release. A
new gluetun major (`v4`) needs the tag changed by hand.

To update at once instead of waiting for the timer:

```bash
docker compose -p media pull
docker compose -p media up -d
```

Then check [the VPN](#check-the-vpn) and the logs. `./install.sh --apply` pulls
and recreates the same way, and is still the way to apply a change to
`compose.yaml` itself. It does not touch `MEDIA_DIR/.env` or the secrets.

The updater starts every service of the project, so
all four [secret files](secrets.md) must stay in place on the host: `plex-tunnel.env`,
`wireguard_private_key`, `wireguard_music_private_key` and `gluetun_control_auth.toml`.
The nightly `docker compose up -d` also starts `gluetun-music` and the apps in its
namespace, which fail without the music key. Without the WireGuard key
gluetun cannot start. To take a secret away for a while, first add `media` to
`docker_update_skip_projects` in `ansible/inventory/host_vars/cloud-services.yml`
and re-run `playbooks/docker-updates.yml`.

A new Plex, qBittorrent, Prowlarr, Radarr or Sonarr can migrate its own database on the first start, so
[rolling back](#roll-back) to an older image may need the copy of the
state directories described there.

## Check the VPN

The address gluetun and gluetun-music reach the internet from must differ from the host's:

```bash
docker exec gluetun wget -qO- https://ipv4.icanhazip.com     # through the VPN
docker exec gluetun-music wget -qO- https://ipv4.icanhazip.com   # through the second tunnel
curl -4s https://ipv4.icanhazip.com                          # the host's own address
```

If an address matches the host's, or a command prints nothing, that tunnel is not
carrying traffic. Because qBittorrent has no network except gluetun's, and the
arr apps and FlareSolverr none except gluetun-music's, their failure mode is "no
connectivity", not a leak. Look at the gluetun logs. To check the apps themselves
see [step 9](arr.md#9-check-that-the-apps-leave-through-the-vpn).

## Find the forwarded port

gluetun asks ProtonVPN for a forwarded port over NAT-PMP and logs it. Its
port-forward hook then sets that port as qBittorrent's listen port and binds
qBittorrent to the tunnel interface through qBittorrent's API on `127.0.0.1`.

```bash
docker logs gluetun 2>&1 | grep -i 'port forward'
```

In the qBittorrent WebUI, Options, Connection, the listening port should show
the same number. If the line is missing, the key was created without NAT-PMP
(Port Forwarding) enabled, or gluetun has not reached a P2P server yet.

## Resource limits, logs and health

Every service except Plex has a memory cap, and every service has rotated
logs, set in `compose.yaml`. Plex is left uncapped because a transcode needs
room and its peak is about 1 GiB, almost all page cache. The host
has no swap and shares its RAM with other stacks, so the caps keep one runaway
container from taking everything. The defaults come from 7-day peaks with
headroom (see the table in [Setup](setup.md#1-review-the-settings)); raise one in
`MEDIA_DIR/.env` and run `./install.sh --apply` if a service grows past it. A
container that exceeds its cap is killed and restarted by
`restart: unless-stopped`; `docker inspect -f '{{.State.OOMKilled}}' <name>`
tells you if that was the reason.

Logs use the `json-file` driver capped at 3 files of 10 MB per container.

Every service has a health state in `docker compose -p media ps`. Prowlarr,
Radarr and Sonarr answer `/ping` on their own port, FlareSolverr answers
`/health`, qBittorrent's login page answers on its WebUI port, and `cloudflared
tunnel ready` reports a live connection to Cloudflare. Docker does not restart
an unhealthy container; the state is there for you and for monitoring.

Everything in a gluetun namespace (qBittorrent behind `gluetun`, the arr apps
and FlareSolverr behind `gluetun-music`) has `depends_on` with `condition:
service_healthy` and `restart: true` on its gluetun. It starts only once the
tunnel is healthy, and when Compose restarts or recreates that gluetun it
restarts them too, so none is left behind.

That only covers Compose. If the gluetun container is restarted another way
(`docker restart gluetun-music`, a crash, the Docker daemon restarting it), the
containers that joined its namespace stay running but keep the old, dead one,
with only the loopback interface. Their healthchecks therefore also ask
gluetun's health server on `127.0.0.1:9999` (any HTTP answer will do, so a VPN
that is merely down does not count), and they turn **unhealthy**. Docker does
not repair that by itself. Restart the group together, for example
`docker compose -p media restart gluetun-music prowlarr radarr sonarr
flaresolverr`; `docker compose up -d` does not notice a plain restart of the
owner.

Radarr and Sonarr are capped at `1g` (`RADARR_MEM_LIMIT`, `SONARR_MEM_LIMIT`): at
`512m` Radarr was OOM-killed during an ffprobe scan.

Docker is ordered after the media share's mount: `install.sh` installs the
drop-in `/etc/systemd/system/docker.service.d/media-storage.conf` with
`WantsMountsFor=` the share (`MEDIA_ROOT`; systemd 256 or later, the host runs 259).
At boot systemd starts the mount first and Docker after it. It is a "wants", not
a "requires", on purpose: stopping or restarting the mount does not stop Docker
(and Immich and Nextcloud with it), and a share that fails to mount does not keep
Docker down. In that case the media containers fail to start, because the share's
bind mounts also set `create_host_path: false`, instead of Docker creating empty
directories where the share should be; everything else on the host keeps running.
To remove the drop-in (rollback):
`sudo rm /etc/systemd/system/docker.service.d/media-storage.conf &&
sudo systemctl daemon-reload`; if the directory is then empty, `sudo rmdir
/etc/systemd/system/docker.service.d`. `install.sh` writes it back on its next
`--apply`. The tunnel's metrics endpoint listens on
`127.0.0.1` only (`PLEX_TUNNEL_METRICS_PORT`).

The tunnel runs on the host network and binds that port explicitly, so cloudflared
cannot fall back to another one. If something else on the VM already listens on
it (default `20241`), `plex-tunnel` fails to start and restart-loops, and remote
Plex is down. Check with `ss -ltn | grep 20241`. To change it, set
`PLEX_TUNNEL_METRICS_PORT` to a free port in `.env` and run
`docker compose -p media up -d plex-tunnel`.

### Plex: transcoding and nightly maintenance

The VM has no `/dev/dri` (no GPU passed through), so Plex has no hardware
transcoding. Any transcode runs in software on the VM's vCPUs, and `compose.yaml`
adds no `devices:` for it. Plex's own nightly maintenance (Butler: library scan,
media analysis, preview thumbnails) runs from 02:00 to 05:00 in `TZ`
(Asia/Kolkata) and uses about one core for roughly an hour. That load is
expected. It is not a transcode, and it is not a fault.

## Logs and status

```bash
docker compose -p media ps
docker compose -p media logs -f gluetun
docker compose -p media logs --tail 100 qbittorrent
docker compose -p media logs --tail 100 plex plex-tunnel
docker compose -p media logs --tail 100 prowlarr radarr sonarr flaresolverr
```

## Restart

```bash
docker compose -p media restart plex
docker compose -p media restart plex-tunnel
docker compose -p media restart gluetun qbittorrent   # always together
docker compose -p media restart gluetun-music prowlarr radarr sonarr flaresolverr   # always together
```

qBittorrent shares gluetun's network namespace, and the arr apps and FlareSolverr
(and `sockseek` while it runs) share `gluetun-music`'s, so restart each group
together: a container left behind keeps a stale namespace and turns
unhealthy. (`restart: true` in `depends_on` does this when Compose itself
restarts the tunnel; naming them is the safe habit, and the only fix after a
plain `docker restart`.) To restart one app alone, `docker compose -p media restart
radarr` is fine. The `restart: unless-stopped` policy brings the whole stack
back after a reboot.

## Roll back

A bad release reaches the host with the next nightly run. To go back, set that
service's image in `compose.yaml` to the last good version tag (the one
`docker image ls` shows for the previous image, or the registry's tag list),
add `media` to `docker_update_skip_projects` on cloud-services so the next
nightly run leaves it alone, and run `./install.sh --apply`. Return to `:latest`
and drop the skip once a fixed release is out. Configuration is not changed by
an image update, but a newer Plex or qBittorrent can migrate its own database on
the first start, so going back may also need a copy of the state directories
listed below.

## Where state lives

| Path under `MEDIA_DIR` | Contents |
|---|---|
| `config/plex` | Plex's `/config`: the library database, metadata, watch history and server identity, under `Library/Application Support/Plex Media Server` |
| `config/qbittorrent/qBittorrent` | qBittorrent's configuration and data together: `qBittorrent.conf`, `categories.json`, resume data in `BT_backup` |
| `config/prowlarr`, `config/radarr`, `config/sonarr` | Each app's `/config`: database, indexers, download clients and API key. The wiring in [Prowlarr, Radarr and Sonarr](arr.md) lives here |
| `transcode` | Plex's transcode scratch space |
| `secrets` | The four [secret files](secrets.md) |
| `compose.yaml`, `.env` | The installed copy of this stack and its settings |

Downloads and media live on the share at `MEDIA_ROOT`, not under `MEDIA_DIR`.
Imports go to `media/movies` and `media/tv` on the share. Back up `config/plex`
and `config/qbittorrent` to keep the library and the torrent list, and
`config/prowlarr`, `config/radarr` and `config/sonarr` to keep the arr wiring.
