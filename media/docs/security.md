# Security

The stack publishes as little as possible, and the one component that touches
the public internet (the torrent client) cannot reach it except through a VPN.
Everything except Plex leaves the host through ProtonVPN; see [What leaves the
host through which address](#what-leaves-the-host-through-which-address).

## Exposure model

| Component | Listens on | Reachable from | Why |
|---|---|---|---|
| Plex | Host network, `:32400` | The host's LAN | Plex's own sign-in protects it. Local clients find it on the LAN |
| Plex, remote | Nothing: `plex-tunnel` dials out to Cloudflare | The internet, through the tunnel | No router port is forwarded. The tunnel's ingress is `http://localhost:32400`, and Plex authentication still applies |
| qBittorrent WebUI | `127.0.0.1:8081`, published by gluetun | The host, and the tailnet through `tailscale serve` | Never the LAN, never the internet |
| Prowlarr, Radarr, Sonarr WebUIs | `127.0.0.1:9696`, `127.0.0.1:7878`, `127.0.0.1:8989`, published by `gluetun-music` | The host, and the tailnet through `tailscale serve` | Never the LAN, never the internet. Each app requires a Forms login (see [Prowlarr, Radarr and Sonarr](arr.md)) |
| FlareSolverr | `:8191` inside `gluetun-music`'s namespace | The apps in that namespace (`localhost`) | Publishes nothing, and no other container reaches it. It is an unauthenticated headless browser, so it is never exposed |
| BitTorrent port | The VPN's forwarded port, inside the tunnel | The internet, through ProtonVPN | The only inbound path for torrent peers |

`compose.yaml` publishes four ports (gluetun's for qBittorrent, and
`gluetun-music`'s for Prowlarr, Radarr and Sonarr, whose namespace they share),
all bound to `127.0.0.1`. `tests/compose-test.sh` fails if any service
publishes a port on another address, or if a service other than those two
publishes one, or if an arr app publishes a port itself.

### The WebUIs on the tailnet

For each WebUI port (8081, 9696, 7878 and 8989), `install.sh` runs:

```bash
tailscale serve --bg --tcp 8081 tcp://127.0.0.1:8081
```

This makes the WebUI reachable from the tailnet on that TCP port without
binding it to any LAN address. It is a plain TCP forward, so each app's login
still applies. qBittorrent's is published only when the VPN key exists. Pass
`--no-tailscale-serve` to `install.sh` to skip them; if `tailscale` is
installed, the installer then also removes an existing serve for each port
(for example `tailscale serve --tcp 8081 off`).

### Why port 8081

Two ports are taken on this host. `8000` is gluetun's own control server inside
the shared network namespace, so qBittorrent cannot also listen on it. `8080`
is Nextcloud on the host. The port is set by `QBT_WEBUI_PORT`; the installer
refuses to continue if something other than this stack already holds it.

## What leaves the host through which address

| Traffic | Leaves through | Enforced by |
|---|---|---|
| qBittorrent (torrents) | `gluetun`, ProtonVPN tunnel 1 | The shared namespace and gluetun's kill switch |
| Prowlarr, Radarr, Sonarr (indexers, metadata) | `gluetun-music`, ProtonVPN tunnel 2 | The shared namespace and gluetun-music's kill switch |
| FlareSolverr (headless Chrome fetches) | `gluetun-music`, ProtonVPN tunnel 2 | The shared namespace and gluetun-music's kill switch |
| Sockseek (Soulseek, `music` profile) | `gluetun-music`, ProtonVPN tunnel 2 | The shared namespace and gluetun-music's kill switch |
| Plex and `plex-tunnel` | The host's own address | Nothing: they are the only part that uses it |

Every service except Plex, `plex-tunnel` and the two gluetuns has
`network_mode: service:gluetun` or `service:gluetun-music`, and none of the arr
apps has `ports` or `networks` of its own. There is no app-level proxy setting
to forget: `tests/compose-test.sh` fails if that changes.

**What the apps in `gluetun-music` may reach outside the tunnel.**
`FIREWALL_OUTBOUND_SUBNETS` on `gluetun-music` is exactly the host's tailnet
address (`PLEX_HOST_ADDRESS`, a `/32`), for the Plex library-update
notification. It has no default, because it differs per host. The compose
network needs no entry: each gluetun already accepts traffic to and from its
own bridge subnet (its firewall holds `-d <subnet> -i eth0 -j ACCEPT` for input
and `-s <own address> -d <subnet> -o eth0` for output), which is how the apps
reach qBittorrent at `gluetun:8081` (with the WebUI login) and Docker's DNS
names. The apps' source address there is `gluetun-music`'s. Everything else
leaves through the tunnel or is dropped.

**No HTTP proxy.** Neither gluetun runs one. gluetun's HTTP proxy fetches
whatever URL a client asks for from inside its own namespace. In `gluetun`'s
namespace `127.0.0.1` is qBittorrent with `WebUI\LocalHostAuth=false`, so a
client of that proxy could ask for `http://127.0.0.1:8081/` and drive
qBittorrent without a login. The arr apps used to need a proxy on
`gluetun-music`; sharing its namespace made it unnecessary, so it was removed.
`tests/compose-test.sh` fails if either gluetun gets any `HTTPPROXY` setting.

**Shared `localhost`.** Prowlarr, Radarr, Sonarr and FlareSolverr share one
loopback. FlareSolverr has no login and fetches any URL it is given, so each of
the apps can use it, which is the point. The apps' own APIs need their login
(authentication for all requests, [Prowlarr, Radarr and Sonarr](arr.md)).
Nothing in that namespace controls qBittorrent.

**gluetun's control server is locked.** gluetun v3 (checked at v3.41.3) serves
a control server on `:8000` in each gluetun's namespace, and by default it gives
every client a "public" role with no authentication on `PUT /v1/vpn/status`,
`PUT /v1/dns/status`, `GET /v1/portforward`, `GET /v1/publicip/ip` and more.
Anything in the namespace (the apps, FlareSolverr, and for `gluetun` anything on
the compose bridge) could stop a tunnel. Nothing here uses the API, so both
gluetuns mount `MEDIA_DIR/secrets/gluetun_control_auth.toml` at
`/gluetun/auth/config.toml`: one role with a random API key and no routes, so
every route answers 401. `install.sh` generates the file and, with `--apply`,
checks the answer from inside both namespaces. gluetun's own healthcheck uses a
separate health server (`127.0.0.1:9999`) and the port-forward hook calls
qBittorrent, so neither goes through the control server.
`tests/compose-test.sh` fails if either gluetun lacks the file.

**Honest limits.** The routing is enforced by construction for everything
except Plex: no service has a network of its own, and gluetun's firewall drops
anything that would leave outside the tunnel, apart from the two allowed
destinations above. A site that refuses VPN exit addresses is refused for the
apps too ([Prowlarr, Radarr and Sonarr](arr.md#9-check-that-the-apps-leave-through-the-vpn)).

## Kill switch by construction

There is no separate kill-switch to configure or to fail.

- `qbittorrent` uses `network_mode: service:gluetun`. It has no network
  interface of its own, only gluetun's.
- gluetun's firewall drops egress that is not going through the VPN. If the
  tunnel drops, torrent traffic stops rather than falling back to the host's
  address.
- When the port-forward hook goes down, gluetun resets qBittorrent's listen
  port to `0` and its interface to `lo`.
- gluetun only connects to P2P servers that support port forwarding
  (`PORT_FORWARD_ONLY=on`).

[Operations](operations.md) shows how to confirm that the exit address differs
from the host's.

## WebUI authentication and `LocalHostAuth`

On a fresh install, `install.sh` seeds
`MEDIA_DIR/config/qbittorrent/qBittorrent/qBittorrent.conf` with
`WebUI\LocalHostAuth=false` (and `WebUI\Port`), which lets clients on
`127.0.0.1` call qBittorrent's API without logging in. gluetun's port-forward
hook needs this: it sets the listen port and interface by calling the API from
inside the shared namespace, without credentials. The installer only creates
the file when it does not exist and never modifies an existing one. A migrated
file is adapted by hand, see [Migration](migration.md#qbittorrent).

What "localhost" means here:

- Requests through the published `127.0.0.1` port, or through
  `tailscale serve`, arrive from the Docker bridge, not from `127.0.0.1`
  inside the namespace. They are not exempt and still need the WebUI login.
- gluetun's hook is not the only client on `127.0.0.1` inside the namespace.
  qBittorrent itself runs there, so its add-by-URL feature and its RSS
  downloader, any search plugin, and any external program it is configured to
  run all reach the API without a login.

The residual risk is a request forged from inside qBittorrent, for example a
malicious RSS feed or torrent URL that makes it fetch a URL on `127.0.0.1`.
That is a server-side request forgery limited to `GET` requests, and
qBittorrent's state-changing API endpoints require `POST`. Two settings keep it
that way:

- Leave search plugins off, which is the default. Do not install any.
- Do not set an autorun program (Options, Downloads, Run external program),
  since it would run inside the namespace with the same unauthenticated access.

Do not add another container to `network_mode: service:gluetun`, and do not
publish the port on anything but `127.0.0.1`, without revisiting this.

### Why the arr services are not in gluetun's namespace

Anything in gluetun's namespace is "localhost" to qBittorrent and can call its
API without a login. Prowlarr, Radarr and Sonarr talk to the internet
(indexers, metadata) and run application code that handles untrusted data, so
they share `gluetun-music`'s namespace instead. They reach qBittorrent at
`gluetun:8081`, which arrives from the Docker bridge, not from `127.0.0.1`
inside the namespace, so they must use the WebUI login.
`tests/compose-test.sh` fails if any service other than `qbittorrent` uses
`network_mode: service:gluetun`. (`prowlarr`, `radarr`, `sonarr`,
`flaresolverr` and `sockseek` are in `gluetun-music`'s namespace, not gluetun's;
see below.)

## The second tunnel and the music services

`gluetun-music` is always on. It carries Prowlarr, Radarr, Sonarr and
FlareSolverr, and, with the `music` profile ([Music for the Walkman](music.md)),
`sockseek`. The profile also adds `walkman`. Only the three arr WebUIs are
published, on `127.0.0.1`.

- **A second tunnel, not gluetun's namespace.** The arr apps, FlareSolverr (a
  headless browser that loads arbitrary pages) and Sockseek (which talks to the
  Soulseek network and handles untrusted peers) are the kind of code that must
  not be "localhost" to qBittorrent, which can be called without a login in
  gluetun's namespace (see above). They get `gluetun-music` instead: its own
  ProtonVPN WireGuard tunnel and key, with the same firewall behaviour, and no
  qBittorrent in it. None ever uses the host's address.
- **`walkman` has no network** (`network_mode: none`) and only mounts
  `MEDIA_ROOT/Music`.
- **Credentials.** `MEDIA_DIR/config/sockseek/sockseek.conf` holds the Soulseek
  login and the Spotify client secret and refresh token. It is created by hand,
  mode `0600`, owned by `MEDIA_UID`, and the container mounts its directory
  read-only. `install.sh` never writes it.
- **No whole-share mount.** `sockseek` and `walkman` mount only `MEDIA_ROOT/Music`.
- **The second key** is a compose secret like the first, in the root-only
  `MEDIA_DIR/secrets`. It is required, because the arr apps and FlareSolverr
  depend on this tunnel. `music-sync` only starts `gluetun-music`, never stops it.

`tests/compose-test.sh` fails if a music service publishes a port, if anything
but the arr apps, `sockseek` and `flaresolverr` joins `gluetun-music`'s
namespace, or if `walkman` has a network.

## Plex Remote Access

Plex runs on the host network. If Remote Access is enabled in Plex (in
`Preferences.xml` it shows as `PublishServerOnPlexOnlineKey="1"`), Plex tries to
map a public port on the router with UPnP or NAT-PMP. Remote access for this
stack is meant to go only through the tunnel, as a custom server access URL
(Settings, Network, Custom server access URLs) that points at the tunnel's
hostname. Check that nothing else is exposed:

1. In Plex, Settings, Remote Access, confirm that no public port is mapped (it
   should report that the server is not mapped).
2. Keep UPnP and NAT-PMP disabled on the router. For the cloud-services VM that
   is OPNsense.

Do not turn Remote Access off to get this result: whether that would hide the
custom server URL from clients has not been verified.

## Secrets

The tunnel token and the WireGuard keys are root-only files outside the
repository. See [Secrets](secrets.md). The keys are passed to gluetun as compose
secrets and `_SECRETFILE` variables, so they are not environment variables in
`docker inspect` output. `.env` holds no secrets.

## File ownership

qBittorrent, Prowlarr, Radarr, Sonarr and Plex run as `MEDIA_UID:MEDIA_GID` (default `100000:100000`),
the owner of the media share, so files written by the stack have the same owner
as the rest of the share and nothing runs as root against it. Plex mounts the
share read-only. The share also holds personal data, so no other service
mounts it whole: qBittorrent mounts only `Torrent`, and Radarr and Sonarr mount
only `Torrent` and `media`. `tests/compose-test.sh` fails if any service other
than Plex mounts `MEDIA_ROOT` itself.
