# Migration from LXC containers

This is the procedure used on 2026-10-22 to move this host's Plex and
qBittorrent from two Proxmox LXC containers into the stack. It is written to be
reusable. The goals are no library rescan, no loss of watch history, no torrent
recheck, and one live `cloudflared` connector at all times.

Do the work on the new host (`MEDIA_DIR` below, default `/opt/media`). Run
`./install.sh --apply` first so the directories exist. It starts Plex, so
stop it again (`docker compose -p media stop plex`) before you copy state in.
`plex-tunnel`, `gluetun` and `qbittorrent` do not start until their secrets
exist (see [Setup](setup.md)), so create those last.

## Plex

1. **Stop Plex in the LXC**, so the database is not written during the copy:
   `systemctl stop plexmediaserver`.
2. **Archive the server directory**, leaving out the transcoder's scratch directory:

    ```bash
    tar -C /var/lib/plexmediaserver/Library \
        --exclude='Application Support/Plex Media Server/Cache/Transcode' \
        -czf /tmp/plex.tar.gz 'Application Support/Plex Media Server'
    ```

    Copy the archive to the new host by whatever channel you trust.
3. **Unpack it into the stack's config**, so the path inside the container is
   `/config/Library/Application Support/Plex Media Server`:

    ```bash
    sudo install -d /opt/media/config/plex/Library
    sudo tar -C /opt/media/config/plex/Library -xzf /tmp/plex.tar.gz
    ```

4. **Fix the owner** to the share's owner (`MEDIA_UID:MEDIA_GID`):
   `sudo chown -R 100000:100000 /opt/media/config/plex`.
5. **Keep the library paths identical.** The stack mounts the share at
   `/data/share` inside the container. If the old Plex saw the same media
   under `/data/share`, nothing needs to be rescanned: the library root paths,
   the watch history and the server's `machineIdentifier` all carry over, so
   clients see the same server.
6. **Move the tunnel token** into `MEDIA_DIR/secrets/plex-tunnel.env` as
   `TUNNEL_TOKEN=...` (see [Secrets](secrets.md)).
7. **Start the stack** with `./install.sh --apply`, and check that Plex answers
   and the libraries are intact.
   The copied `Preferences.xml` may have Remote Access enabled
   (`PublishServerOnPlexOnlineKey="1"`), which makes Plex try UPnP or NAT-PMP
   port mapping on the router. Remote access here is meant to go only through
   the tunnel's custom server URL (Settings, Network, Custom server access
   URLs). In Settings, Remote Access, confirm that no public port is mapped, and
   keep UPnP and NAT-PMP disabled on the router (OPNsense for the cloud-services
   VM). Do not turn Remote Access off for this: whether that hides the custom
   URL from clients is unverified. See [Security](security.md#plex-remote-access).
8. **Stop the old cloudflared connector** in the LXC (stop whichever
   service or container runs it), so only one connector serves the tunnel. Check the tunnel in the
   Cloudflare dashboard shows the new connector only.

## qBittorrent

qBittorrent 5 in the linuxserver image keeps its configuration and its data
together in `/config/qBittorrent/`, because `XDG_CONFIG_HOME` and
`XDG_DATA_HOME` are both `/config`. On the old LXC they were two directories, so
merge both into the one:

| From (old LXC, in the qBittorrent user's home) | What | Skip |
|---|---|---|
| `.local/share/qBittorrent/` | `BT_backup` (the resume data for every torrent) | logs |
| `.config/qBittorrent/` | `qBittorrent.conf`, `categories.json`, `watched_folders.json`, `rss` | `ipc-socket`, `lockfile` |

1. Stop qBittorrent in the LXC.
2. Copy both directories into `MEDIA_DIR/config/qbittorrent/qBittorrent/`,
   leaving out the items in the right-hand column, then
   `sudo chown -R 100000:100000 /opt/media/config/qbittorrent`.
3. Edit `MEDIA_DIR/config/qbittorrent/qBittorrent/qBittorrent.conf`
   (with qBittorrent stopped, or the file is overwritten on exit):

    | Key | Value | Why |
    |---|---|---|
    | `WebUI\Port` | `8081` | Matches `QBT_WEBUI_PORT`; 8000 is gluetun's control server and 8080 is Nextcloud |
    | `WebUI\LocalHostAuth` | `false` | gluetun's port-forward hook calls the API without a login. The installer sets this only in a file it creates itself, never in one you copied in. See [Security](security.md#webui-authentication-and-localhostauth) |
    | `Session\Interface`, `Session\InterfaceName` | cleared | gluetun sets the interface to the tunnel when it forwards the port |

4. **Keep the save paths identical.** The stack mounts `MEDIA_ROOT/Torrent` at
   `/data/share/Torrent`. If the old torrents saved to `/data/share/Torrent`,
   they resume without a recheck.
5. Create `MEDIA_DIR/secrets/wireguard_private_key`, run `./install.sh --apply`,
   and check [the VPN and the forwarded port](operations.md#check-the-vpn).

## Move the arr apps into gluetun-music

A one-time upgrade for a host that ran Prowlarr, Radarr and Sonarr on the compose
default network with an app-level proxy setting. A new install does not need it:
[Prowlarr, Radarr and Sonarr](arr.md) already describes the end state.

### Before anything is applied

0. Do these first, with nothing changed on the host yet:
   - Note the live subnet: `docker network inspect media_default --format '{{range .IPAM.Config}}{{.Subnet}}{{end}}'`.
     `MEDIA_SUBNET` (default `172.20.0.0/16`) must equal it. If it differs, set
     `MEDIA_SUBNET` in `MEDIA_DIR/.env` to the live value before any `--apply`,
     or the network is renumbered.
   - Add `PLEX_HOST_ADDRESS` to `MEDIA_DIR/.env`: the host's tailnet IPv4 address
     (`tailscale ip -4`), the same one the Plex connection in Radarr and Sonarr
     already uses. It has no default, and `install.sh` stops without it.
   - Keep a copy of the current `MEDIA_DIR/compose.yaml` and `MEDIA_DIR/.env` for
     the rollback below, for example `sudo cp -a /opt/media/compose.yaml
     /opt/media/compose.yaml.before-arr-namespace`.
   - Leave `MEDIA_DIR/secrets/httpproxy_password` where it is for now.

### Apply

1. Run `./install.sh --apply`. It generates `secrets/gluetun_control_auth.toml`,
   installs the docker drop-in, and recreates the services: the three apps now
   have `network_mode: service:gluetun-music`, `gluetun-music` publishes their
   WebUIs, its firewall allows Plex's tailnet address, both gluetuns move to
   `qmcgaw/gluetun:v3`, and the compose network is declared with the subnet it
   already had. Expect a short outage of every service except Plex while the
   containers are recreated. If compose refuses to replace the network because
   containers are still attached, run `docker compose -p media down` (state lives
   on the host, nothing is lost) and `./install.sh --apply` again.
2. In Prowlarr, Radarr and Sonarr, Settings, General, Proxy (turn on **Show
   Advanced**): turn **Use Proxy** off. Leave the saved hostname, username,
   password and ignored addresses in place for now: they are what the rollback
   needs. Through the API this is `proxyEnabled: false` in the host config
   (`/api/v1/config/host` in Prowlarr, `/api/v3/config/host` in Radarr and Sonarr).
3. In Prowlarr, Settings, Apps: for Radarr set Prowlarr Server
   `http://localhost:9696` and Radarr Server `http://localhost:7878`; for Sonarr
   set Prowlarr Server `http://localhost:9696` and Sonarr Server
   `http://localhost:8989`. Test and save each.
4. Re-sync the indexers. The indexers Prowlarr pushed into Radarr and Sonarr point
   at `http://prowlarr:9696/<N>/` (the old service name), which no longer resolves.
   In Prowlarr, Settings, Apps, **Sync App Indexers**, so each indexer is rewritten
   with the new `http://localhost:9696/<N>/`. Then in Radarr and Sonarr, Settings,
   Indexers, **Test All**.
5. In Prowlarr, Settings, Indexers, the FlareSolverr indexer proxy: set Host
   `http://localhost:8191/`.
6. In Radarr and Sonarr, Settings, Download Clients, qBittorrent: Host `gluetun`,
   Port `8081`. This is the same as before the move, because the bridge name still
   resolves inside the new namespace; check it with Test.
7. In Radarr and Sonarr, Settings, Connect, the Plex Media Server connection:
   the host is the tailnet address (`PLEX_HOST_ADDRESS`) on port `32400`. A LAN or
   Docker gateway address is no longer reachable.
8. Check: `install.sh` printed "prowlarr exits through the gluetun-music tunnel"
   and that both control servers refuse unauthenticated requests, and in each app
   Settings, Indexers, Download Clients and Connect, Test all pass.
   [Step 9 in Prowlarr, Radarr and Sonarr](arr.md#9-check-that-the-apps-leave-through-the-vpn)
   has the exit address comparison.

### After it has run fine for a while

Once the stack has run through a few nightly updates and a reboot without trouble,
clear the saved proxy fields in the three apps and delete
`MEDIA_DIR/secrets/httpproxy_password` and the saved `compose.yaml` copy. Nothing
reads the password, and `install.sh` no longer creates it. Do not do this earlier:
the rollback below needs both.

### Roll back

1. Restore the previous compose file: `sudo cp -a
   /opt/media/compose.yaml.before-arr-namespace /opt/media/compose.yaml`, or check
   out the earlier revision of this module and run its `./install.sh --apply`. If
   the old file is used by hand, the old `.env` works unchanged (the new keys are
   unused by it).
2. `docker compose -p media up -d --remove-orphans`. This recreates the apps on
   the compose network with their own published ports, and gluetun-music with its
   HTTP proxy (the old file reads `secrets/httpproxy_password`, which is still
   there).
3. In Prowlarr, Radarr and Sonarr turn **Use Proxy** back on (the saved fields are
   still filled in; if not, see the old setup step in the earlier revision of
   [Prowlarr, Radarr and Sonarr](arr.md)). Set the Prowlarr app connections back to
   `http://prowlarr:9696`, `http://radarr:7878` and `http://sonarr:8989`, the
   FlareSolverr host back to `http://gluetun-music:8191/`, run **Sync App Indexers**
   and **Test All** in Radarr and Sonarr.
4. Optional: remove the `docker.service.d` drop-in, see
   [Operations](operations.md#resource-limits-logs-and-health).

## Retire the LXC containers

1. On the Proxmox host, set each container to not start at boot (`onboot 0`),
   and leave it stopped, not deleted, for two weeks as a way back.
2. **Remove the host from the Ansible inventory before stopping it for good.**
   The host-down alert rule is rendered from the inventory by
   `ansible/roles/grafana_alerting/templates/rules-availability.yaml.j2`, so a
   stopped host that is still in the inventory pages as down. After removing it,
   re-run `ansible/playbooks/central-alerting.yml` to regenerate the rule.
3. After two weeks with no need to go back, delete the containers.
