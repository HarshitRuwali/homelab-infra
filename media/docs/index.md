# Media stack

Plex, qBittorrent and the Prowlarr, Radarr and Sonarr automation on one host, as a Docker Compose project named `media`.
The stack lives in `compose.yaml`; `install.sh` copies it to `MEDIA_DIR`
(default `/opt/media`) and starts it. Everything that differs per host is in
`MEDIA_DIR/.env`, created from `.env.example` on the first run.

## What runs

| Service | Image | Network | Job |
|---|---|---|---|
| `plex` | `plexinc/pms-docker` | host | Plex Media Server on `:32400`, reads the media share read-only |
| `plex-tunnel` | `cloudflare/cloudflared` | host | Remote access to Plex through an existing remote-managed Cloudflare tunnel whose ingress is `http://localhost:32400` |
| `gluetun` | `qmcgaw/gluetun` | its own, published on `127.0.0.1` only | ProtonVPN WireGuard client with NAT-PMP port forwarding, and the firewall for everything behind it |
| `qbittorrent` | `lscr.io/linuxserver/qbittorrent` | `service:gluetun` | The torrent client. It has no network of its own |
| `prowlarr` | `lscr.io/linuxserver/prowlarr` | compose default, published on `127.0.0.1:9696` | Indexer manager; pushes its indexers to Radarr and Sonarr |
| `radarr` | `lscr.io/linuxserver/radarr` | compose default, published on `127.0.0.1:7878` | Movie manager; sends downloads to qBittorrent and imports them into `media/movies` |
| `sonarr` | `lscr.io/linuxserver/sonarr` | compose default, published on `127.0.0.1:8989` | TV manager; sends downloads to qBittorrent and imports them into `media/tv` |
| `flaresolverr` | `ghcr.io/flaresolverr/flaresolverr` | `service:gluetun-music`, no published port | Solves the Cloudflare challenge for indexers such as 1337x; used by Prowlarr at `http://gluetun-music:8191/`. Its fetches exit through the second tunnel |
| `gluetun-music` | `qmcgaw/gluetun` | its own, publishes nothing | Always on. Second ProtonVPN WireGuard tunnel with its own key. Carries FlareSolverr and Sockseek, and serves an HTTP proxy (`:8888`, password in a secret) that Prowlarr, Radarr and Sonarr use |
| `sockseek` | built from source | `service:gluetun-music` | `music` profile only. One-shot Soulseek downloader for Spotify playlists |
| `walkman` | built from `music/` | none | `music` profile only. One-shot converter that builds the MP3 folder for the Walkman |

The last two are optional and start only with `--profile music`; see [Music for the Walkman](music.md).

Every image follows `:latest`, and the fleet's nightly container updater keeps
them current. See [Operations](operations.md#update-the-images).

## Architecture

```mermaid
flowchart LR
    subgraph host["Host (cloud-services)"]
        subgraph hostnet["Host network"]
            PLEX["plex<br/>:32400"]
            TUN["plex-tunnel<br/>cloudflared"]
        end
        subgraph ns["Shared network namespace"]
            GLU["gluetun<br/>WireGuard + firewall"]
            QBT["qbittorrent<br/>WebUI :8081"]
        end
        subgraph arr["Compose default network"]
            PRO["prowlarr<br/>:9696"]
            RAD["radarr<br/>:7878"]
            SON["sonarr<br/>:8989"]
        end
        subgraph musicns["Second tunnel namespace"]
            GLM["gluetun-music<br/>WireGuard + firewall + HTTP proxy :8888"]
            FS["flaresolverr<br/>:8191"]
        end
        SHARE[("media share<br/>MEDIA_ROOT")]
    end

    CF["Cloudflare edge"]
    PROTON["ProtonVPN<br/>P2P server"]
    TS["Tailnet devices"]
    LOOP["127.0.0.1:8081, 9696,<br/>7878, 8989"]

    CF <-->|"outbound tunnel"| TUN
    TUN -->|"http://localhost:32400"| PLEX
    QBT --- GLU
    GLU <-->|"WireGuard, NAT-PMP port"| PROTON
    LOOP --> GLU
    TS -->|"tailscale serve, TCP 8081, 9696, 7878, 8989"| LOOP
    LOOP --> PRO
    LOOP --> RAD
    LOOP --> SON
    PRO -->|"gluetun-music:8191"| FS
    FS --- GLM
    GLM <-->|"WireGuard"| PROTON2["ProtonVPN"]
    PRO -->|"HTTP proxy, set in the app"| GLM
    RAD -->|"HTTP proxy, set in the app"| GLM
    SON -->|"HTTP proxy, set in the app"| GLM
    PRO -->|"syncs indexers"| RAD
    PRO -->|"syncs indexers"| SON
    RAD -->|"gluetun:8081, WebUI login"| GLU
    SON -->|"gluetun:8081, WebUI login"| GLU
    SHARE -->|"/data/share (read-only)"| PLEX
    SHARE -->|"/data/share/Torrent (read-write)"| QBT
    SHARE -->|"Torrent and media (read-write)"| RAD
    SHARE -->|"Torrent and media (read-write)"| SON
```

`plex` and `plex-tunnel` both use the host network. The tunnel's ingress is
`http://localhost:32400`, so it reaches Plex with no change to the tunnel's
configuration in Cloudflare.

`qbittorrent` has `network_mode: service:gluetun`, so it shares gluetun's
network namespace: the same interfaces, the same routes and the same firewall.
gluetun publishes qBittorrent's WebUI port on the host, on `127.0.0.1` only,
because published ports belong to the container that owns the namespace.

The media share is mounted inside both containers at `/data/share`, the path
the Plex libraries and the qBittorrent save paths were created with. Plex
mounts all of `MEDIA_ROOT` read-only. qBittorrent mounts only
`MEDIA_ROOT/Torrent`, read-write, at `/data/share/Torrent`. Radarr and Sonarr
mount `MEDIA_ROOT/Torrent` at the same path, so qBittorrent's download paths are
valid in them, and `MEDIA_ROOT/media` at `/data/share/media`, where they import
into `movies` and `tv`. They never mount the whole share, which also holds
personal data. Prowlarr mounts no media at all.

`prowlarr`, `radarr` and `sonarr` are on the compose default network, not in
gluetun's namespace. They reach qBittorrent at `gluetun:8081` with its WebUI
login, and each other by service name. Their outbound traffic leaves through
the second tunnel when each app's proxy setting points at `gluetun-music:8888`.
`flaresolverr` shares `gluetun-music`'s namespace, so Prowlarr reaches it at
`gluetun-music:8191`. See [Prowlarr, Radarr and Sonarr](arr.md) for the wiring
and [Security](security.md#what-leaves-the-host-through-which-address) for what
exits where.

## What is exposed where

| Endpoint | Reachable from | Protected by |
|---|---|---|
| Plex `:32400` on the host | The host's LAN | Plex's own sign-in |
| Plex through Cloudflare | The internet | The tunnel (outbound only, no router port) and Plex's own sign-in |
| qBittorrent WebUI `127.0.0.1:8081` | The host | The WebUI login |
| qBittorrent WebUI over the tailnet, TCP 8081 | Tailnet devices, only if `tailscale serve` is set up | Tailnet access rules and the WebUI login |
| Prowlarr `127.0.0.1:9696`, Radarr `127.0.0.1:7878`, Sonarr `127.0.0.1:8989` | The host | Each app's Forms login |
| The same three over the tailnet, TCP 9696, 7878, 8989 | Tailnet devices, only if `tailscale serve` is set up | Tailnet access rules and each app's login |
| FlareSolverr `:8191` and the proxy `:8888`, both on `gluetun-music` | Other containers on the compose network only | Nothing published on the host; the proxy also needs its password |
| The torrent listen port | The internet, through the VPN's forwarded port | Nothing else: it is the BitTorrent port |

The reasoning behind each row is in [Security](security.md).

## Where to go next

- [Setup](setup.md): install the stack on a host.
- [Secrets](secrets.md): the files you create before the VPN and the tunnel start, and the proxy password the installer generates.
- [Prowlarr, Radarr and Sonarr](arr.md): wire the automation apps together.
- [Music for the Walkman](music.md): the optional music job, which shares the second tunnel.
- [Operations](operations.md): day-two tasks.
- [Migration](migration.md): move an existing Plex and qBittorrent in.
