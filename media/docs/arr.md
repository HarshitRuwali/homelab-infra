# Prowlarr, Radarr and Sonarr

`install.sh` starts Prowlarr, Radarr, Sonarr and FlareSolverr next to Plex and
qBittorrent. They start unconfigured: this page is the canonical wiring, done
once in each web UI. The settings persist in `MEDIA_DIR/config/prowlarr`,
`config/radarr` and `config/sonarr`. Their outbound traffic goes through the
second VPN tunnel once you do [step 9](#9-route-the-apps-through-the-vpn).

How the pieces fit:

```mermaid
flowchart LR
    PRO["prowlarr<br/>:9696"] -->|"gluetun-music:8191"| FS["flaresolverr<br/>in gluetun-music"]
    PRO -->|"syncs indexers"| RAD["radarr<br/>:7878"]
    PRO -->|"syncs indexers"| SON["sonarr<br/>:8989"]
    RAD -->|"gluetun:8081, WebUI login"| QBT["qbittorrent"]
    SON -->|"gluetun:8081, WebUI login"| QBT
    RAD -->|"copy on import"| LIB[("MEDIA_ROOT/media")]
    SON -->|"copy on import"| LIB
    RAD -->|"library update"| PLEX["plex"]
    SON -->|"library update"| PLEX
```

## Open the web UIs

Each one listens on `127.0.0.1` on the host and, unless you passed
`--no-tailscale-serve`, on the tailnet at the same port:

| App | Address |
|---|---|
| Prowlarr | `http://127.0.0.1:9696` |
| Radarr | `http://127.0.0.1:7878` |
| Sonarr | `http://127.0.0.1:8989` |

For friendly `https://<name>.lan` names, add `tailnet` sites for `prowlarr`,
`radarr` and `sonarr` to the ingress module's `sites.tsv`. That file lives on
the ingress host, not here; the format is in the ingress module's
documentation.

## 1. Require a login

On first open, each app asks for an authentication method. Choose **Forms**,
set a username and password, and enable authentication for all requests. The
three apps hold API keys and download clients, so none of them may stay open.

## 2. qBittorrent categories

In the qBittorrent WebUI, Categories, Add category:

| Category | Save path |
|---|---|
| `radarr` | `/data/share/Torrent/radarr` |
| `sonarr` | `/data/share/Torrent/sonarr` |

`/data/share/Torrent` is the same path inside qBittorrent, Radarr and Sonarr,
so the path qBittorrent reports for a download is valid in the apps.

## 3. Root folders

In Radarr, Settings, Media Management, Root Folders: add
`/data/share/media/movies`. In Sonarr: add `/data/share/media/tv`.
`install.sh` creates both folders on the share.

## 4. Download client in Radarr and Sonarr

Settings, Download Clients, Add, qBittorrent:

| Field | Value |
|---|---|
| Host | `gluetun` |
| Port | `8081` (`QBT_WEBUI_PORT`) |
| Username, Password | The qBittorrent WebUI login |
| Category | `radarr` in Radarr, `sonarr` in Sonarr |

The host is `gluetun`, not `qbittorrent`: qBittorrent has no network of its
own and is reached through gluetun's. Use the WebUI login, not an
unauthenticated call. In the same dialog, tick **Remove Completed** (under
Completed Download Handling; the exact label can differ between releases).
The app then removes a torrent once it is imported and qBittorrent has
stopped it at its share limit (`Session\ShareLimitAction=Stop` in the existing
configuration).

## 5. Prowlarr: FlareSolverr, indexers, apps

1. Settings, Indexers, Add Indexer Proxy, FlareSolverr. Host
   `http://gluetun-music:8191/`, tag `flaresolverr`. FlareSolverr shares the
   second VPN tunnel's network namespace, so it is reached by that service's
   name, not `flaresolverr`.
2. Indexers, Add Indexer, 1337x. Give it the tag `flaresolverr`, so its
   requests go through the proxy and the Cloudflare challenge is solved.
   Without the tag, the test fails with "blocked by CloudFlare Protection".
   Set **Seed Ratio** to `1.0`: Radarr and Sonarr pass it to qBittorrent, which
   stops the torrent there, and Remove Completed then deletes it.
   Set **App Minimum Seeders** to `5`. Seeder counts on public trackers go
   stale, and at the default of 1 a release with no live seeders still passes
   and sits at 0% in qBittorrent.
3. Settings, Apps, Add Application, Radarr: Prowlarr Server
   `http://prowlarr:9696`, Radarr Server `http://radarr:7878`, and Radarr's API
   key (Radarr, Settings, General).
4. Settings, Apps, Add Application, Sonarr: Prowlarr Server
   `http://prowlarr:9696`, Sonarr Server `http://sonarr:8989`, and Sonarr's API
   key.

Prowlarr then pushes its indexers into both apps, and keeps them in sync.

## 6. Tell Plex about new media

In Radarr and Sonarr, Settings, Connect, Add, Plex Media Server. Plex is on the
host network, so `127.0.0.1` inside the Radarr or Sonarr container is the
container itself and does not reach Plex. Use the host's LAN address, or the
Docker bridge gateway address, with port `32400`, and sign in with your Plex
account. Enable the triggers On Import and On Upgrade.

The host's tailnet address also works and does not change when the compose
network is recreated.

In Plex, add the new folders to the existing libraries (the mount path is the
same as Plex's): `/data/share/media/movies` to the movie library and
`/data/share/media/tv` to the TV library.

If a library also scans `Torrent` itself, add `MEDIA_ROOT/Torrent/.plexignore`
with the lines `radarr/*` and `sonarr/*`, so a download that is still seeding
is not shown next to its imported copy.

## 7. Requests from the Plex watchlist

In Radarr and Sonarr, Settings, Import Lists, Add, Plex Watchlist, signed in
with the Plex account. Anything added to the watchlist is then searched for.
In Sonarr, set Monitor to **First Season** and Monitor New Seasons to **None**,
so one watchlist entry does not pull a whole series. Saving with an empty
watchlist only shows a warning.

The list is read at most every 6 hours, so a new watchlist entry can take that
long to appear. To pick it up now: Settings, Import Lists, **Sync Lists**.

A film still in cinemas is added but not grabbed: with Minimum Availability
**Released**, Radarr waits for the digital or physical release date. After
that, Radarr only sees new uploads (RSS every 30 minutes); it does not search
older uploads on its own, so use **Search** on the film if nothing arrives.

Turn on **Rename Movies** (Radarr) and **Rename Episodes** (Sonarr) under
Media Management, so imported files carry the names Plex matches best.

## 8. Pick releases the clients play directly

Plex has no GPU here, so a release that needs its video converted plays badly.
The clients (a MacBook Air M2 and a Google TV) both decode H.264 and HEVC in
hardware; the M2 has no AV1 decoder, and Dolby Vision without an HDR10 layer
shows wrong colours where Dolby Vision is not supported. In Radarr and Sonarr,
Settings, Custom Formats, add three formats, each with one Release Title
condition (two for the second):

- `AV1`, score `-10000`: Release Title `\bAV1\b`.
- `DV without HDR10`, score `-10000`: Release Title
  `\b(DV|DoVi|Dolby[ ._-]?Vision)\b`, plus a second Release Title
  `\bHDR(10)?(\+|Plus)?\b` with **Negate** and **Required** ticked.
- `x265 (HEVC)`, score `10`: Release Title `\b(x265|HEVC|h\.?265)\b`.

The scores are set in the HD-1080p profile.

The profile's minimum custom format score stays `0`, so the two negative
formats are never grabbed, and x265 wins between releases of the same quality.
In Radarr, also untick **Remux-1080p** in HD-1080p: it ranks above
Bluray-1080p, so it wins whenever it exists, at 25 to 45 GB per film with
lossless audio the clients have Plex convert anyway.

Cap the file size in Settings, Quality (Quality Definitions), which is in MB
per minute of runtime. For HDTV-1080p, WEBDL-1080p, WEBRip-1080p and
Bluray-1080p in both apps set minimum `10`, preferred `30` and maximum `65`:
about 1.2, 3.5 and 7.6 GB for a 2-hour film, and 0.45, 1.3 and 2.9 GB for a
45-minute episode. Radarr's default has no maximum for Bluray-1080p and
prefers about 11 GB per film.

Check a rule against a release name in Radarr or Sonarr with
`GET /api/v3/parse?title=<release name>`; the response lists the matching
custom formats.

## 9. Route the apps through the VPN

Everything except Plex leaves the host through ProtonVPN. qBittorrent
and FlareSolverr are tied to a tunnel by their network namespace. Prowlarr,
Radarr and Sonarr are not, so each one is told to use the HTTP proxy of
`gluetun-music` in its own settings. Do this in all three, once.

1. Read the proxy password on the host, without printing it into a log or a
   chat: `sudo cat /opt/media/secrets/httpproxy_password` (`install.sh` generated it
   on the first `--apply` and never overwrites it).
2. In Prowlarr, Radarr and Sonarr, Settings, General, Proxy (turn on
   **Show Advanced** if the section is hidden), set:

   | Field | Value |
   |---|---|
   | Use Proxy | on |
   | Proxy Type | HTTP(S) |
   | Hostname | `gluetun-music` |
   | Port | `8888` |
   | Username | `arr` |
   | Password | the contents of `MEDIA_DIR/secrets/httpproxy_password` |
   | Bypass Proxy for Local Addresses | on |
   | Ignored Addresses | `^https?://gluetun(:\d+)?$,^https?://gluetun-music(:\d+)?$,^https?://prowlarr(:\d+)?$,^https?://radarr(:\d+)?$,^https?://sonarr(:\d+)?$,^https?://localhost(:\d+)?$,^https?://127\.0\.0\.1(:\d+)?$,^https?://<plex-host>(:\d+)?$` |

   `<plex-host>` is the host's tailnet address used for the Plex connection
   in step 6, with its dots escaped (`100\.64\.1\.2`). Save.

Each entry must be an anchored pattern like the ones above, never a bare name.
The apps hand the list to .NET, which treats every entry as a regular expression
matched anywhere in `scheme://host:port`. A bare `radarr` therefore also matches
`https://api.radarr.video`, and a bare `sonarr` matches `https://skyhook.sonarr.tv`:
the apps' own metadata services then bypass the proxy and leave with the host's
address. Measured on 2026-12-05 with plain names: Radarr and Sonarr held direct
connections to those services; with the anchored list they reach the internet
only through `gluetun-music:8888`.

The ignored list is what keeps local traffic off the proxy: qBittorrent
(`gluetun:8081`), the apps talking to each other, and the Plex notification.
If the Plex connection uses the host's tailnet address (`100.x`), that address is
not covered by "Bypass Proxy for Local Addresses", so it must be listed by hand,
otherwise the notification is sent through the VPN and fails. A LAN or Docker
gateway address is covered already, though listing it too is harmless.

To check it, compare exit addresses. Run `docker exec gluetun-music wget -qO-
https://ipv4.icanhazip.com` and `curl -4s https://ipv4.icanhazip.com`: they must
differ. Then in each app run Settings, Indexers or Download Clients, Test, or
trigger any search. To see the requests arrive, set `HTTPPROXY_LOG: "on"` on
`gluetun-music` temporarily, recreate it, read `docker logs gluetun-music`, and
remove the line again afterwards, since it logs every URL the apps fetch. To
see direct connections instead, list each app's open TCP peers while it works:
`sudo nsenter -t "$(docker inspect -f '{{.State.Pid}}' radarr)" -n ss -Htn state established`.
Every peer must be `gluetun-music`'s address on port 8888 or a private address.

Two known gaps after this step:

- Prowlarr still opens a direct HTTPS connection to its own project server,
  `prowlarr.servarr.com` (indexer definitions and update checks), whatever
  the proxy setting. Searches and indexer traffic go through the proxy.
- Some sites refuse VPN exit addresses. On 2026-12-05, 1337x answered every
  request through the tunnel with Cloudflare's `error code: 1006` (address
  banned), and kickasstorrents.to returned nothing usable, so both were
  disabled in Prowlarr. Knaben, a meta-search that includes 1337x results,
  covers most of the gap.

This setting is the only thing that routes these three apps through the
tunnel. Unlike qBittorrent and FlareSolverr, nothing blocks them if it is
cleared, so re-check after restoring a backup or recreating a config.
[Security](security.md#what-leaves-the-host-through-which-address) explains the
limit.

## Disk use: copy on import

The media share is exFAT, which has no hardlinks. Radarr and Sonarr therefore
copy a finished download into `media/movies` or `media/tv` instead of linking
it, and the file exists twice until the torrent is removed. qBittorrent keeps
seeding the original; once the torrent reaches its share ratio (or seeding
time) and **Remove Completed** applies, it is removed and its files in
`Torrent/radarr` or `Torrent/sonarr` are deleted, which frees the space.

Leave **Use Hardlinks instead of Copy** on in Radarr and Sonarr: they fall
back to a copy when a hardlink is not possible, which is the case here.

## Why they are not behind gluetun

qBittorrent allows its API without a login for clients inside gluetun's network
namespace. A service placed in that namespace could drive it, so these
services stay on the compose network and sign in to qBittorrent like any
other client. They use `gluetun-music`'s proxy instead of `gluetun`'s, for the
same reason. [Security](security.md) has the reasoning.
