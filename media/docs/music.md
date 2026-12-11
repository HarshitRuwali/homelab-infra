# Music for the Walkman

A nightly job that turns Spotify playlists and an old Walkman backup into a folder of MP3 files the
player can read. It is optional: the rest of the stack runs without it, and `sockseek` and
`walkman` start only with the `music` Compose profile. `gluetun-music` is not optional: it is
always on, because the arr apps and FlareSolverr live in its network namespace (see
[Security](security.md#what-leaves-the-host-through-which-address)).

## What it does

1. Reads the playlist list in `Music/playlists.txt` and has Sockseek download each playlist's
   songs from Soulseek, over the second VPN tunnel (`gluetun-music`).
2. Looks for better copies of songs in the old backup that sit below 300 kbps, and downloads
   those too.
3. Builds `Music/Walkman`, a derived copy of everything as MP3 with names the player's
   filesystem accepts (`walkman`).

| Service | Network | Job |
|---|---|---|
| `gluetun-music` | its own, publishes only the three arr WebUIs on `127.0.0.1` | Second ProtonVPN WireGuard tunnel with NAT-PMP port forwarding. Always on and shared with the arr apps and FlareSolverr, so `music-sync` starts it but never stops it |
| `sockseek` | `service:gluetun-music` | One-shot downloader. Reads Spotify playlists, searches and downloads from Soulseek. Does not share files back |
| `walkman` | none | One-shot converter. Python and ffmpeg, no network at all |

`music-sync` runs all three in order. The systemd timer `media-music.timer` runs it every night at
02:30 `Asia/Kolkata`; you can run it by hand at any time.

## Folder layout

Everything lives under `Music` on the media share (`MEDIA_ROOT`), which may be exFAT with one fixed
owner for every file.

| Path | Holds |
|---|---|
| `Music/playlists.txt` | The playlists to follow (see below) |
| `Music/Spotify/<Folder>/` | Sockseek downloads for one playlist, FLAC or MP3 |
| `Music/Backup/<Group>/` | The old Walkman backup, one folder per original archive. The archives are kept |
| `Music/Upgrades/<Group>/<line>.<ext>` | Better copies of Backup songs, named by the line number in the group's search list |
| `Music/Walkman/<Folder>/Artist - Title.mp3` | The derived copy of each playlist |
| `Music/Walkman/Backup - <Group>/` | The derived copy of each Backup group |
| `Music/.walkman/` | State: `manifest.json`, `index/`, and `upgrades/` with `<Group>.txt` (search list) and `<Group>.map.tsv` (line to original name, append-only) |

Only `Music/Walkman` is meant to be copied to the player. `walkman` deletes files only when it
created them (the manifest), so nothing you put there by hand is removed.

## One-time setup

### 1. A second Proton WireGuard key

The second tunnel needs its own key (it is required even without music, see [Secrets](secrets.md#wireguard_music_private_key)): one WireGuard key cannot hold two tunnels. In the Proton
account dashboard, go to Downloads, then WireGuard configuration, create a configuration with
the **NAT-PMP (Port Forwarding)** option enabled, and write its `PrivateKey` value to
`MEDIA_DIR/secrets/wireguard_music_private_key`, the same way as the first key (see
[Secrets](secrets.md#wireguard_music_private_key)). The forwarded port lets Soulseek peers
connect in, so more of them can serve files.

### 2. A Spotify developer app

Since February 2026 Spotify only lets an app read playlist tracks when it is registered by the
user, and the app's owner needs a Premium account. Only playlists the user owns or collaborates
on can be read.

1. Create an app in the Spotify developer dashboard.
2. Register the redirect URI `http://127.0.0.1:48721/callback`.
3. Note the client ID and client secret.

### 3. The refresh token

Sockseek needs a long-lived refresh token. Get one once with the standard authorization-code flow:

1. Open the authorize URL in a browser while signed in to the Spotify account, with the client ID,
   the redirect URI above, `response_type=code` and the scopes
   `playlist-read-private playlist-read-collaborative user-library-read`.
2. Approve. The browser is redirected to `http://127.0.0.1:48721/callback?code=...`. Nothing needs to
   listen there; copy the `code` value from the address bar.
3. Exchange the code at Spotify's token endpoint with a `POST` (`grant_type=authorization_code`,
   the code, the same redirect URI, and the client ID and secret). The response contains a
   `refresh_token`.

Codes are single use and expire within minutes. Do the exchange from a shell on the host, and do
not paste the client secret or the token into a chat or a ticket.

### 4. sockseek.conf

Create `MEDIA_DIR/config/sockseek/sockseek.conf` by hand, mode `0600`, owned by `MEDIA_UID`. The
installer creates the directory and never writes or overwrites this file. Keys:

| Key | Value |
|---|---|
| `username`, `password` | A Soulseek login. The account is registered automatically on the first login |
| `spotify-id`, `spotify-secret`, `spotify-refresh` | The client ID, client secret and refresh token from above |
| `format` | `flac,mp3,wav` (required) |
| `min-bitrate` | `256` (required) |
| `pref-format` | `flac` |
| `pref-min-bitrate` | `320` |

The container mounts the directory read-only.

### 5. Install and list playlists

Run `./install.sh --apply` again. With `sockseek.conf` in place, it builds the `walkman` and
`sockseek` images and enables `media-music.timer`. `gluetun-music` is already running with the
rest of the stack, and the installer checks that its exit address differs from the host's.
Without `sockseek.conf` it says so and leaves the timer off.

`Music/playlists.txt` has one playlist per line, a folder name and a Spotify playlist URL separated
by `|`. A `#` starts a comment.

```text
# Folder name | playlist URL
Road trip | https://open.spotify.com/playlist/<id>
```

## Running it

```text
Usage: music-sync [options]

  --dry-run          show what would be fetched and built; download and write no files
  --no-fetch         skip the Spotify playlists
  --no-upgrades      skip the search for better copies of Backup songs
  --retry-not-found  search again for songs Soulseek did not have last time
                     (done automatically on Sundays)
  -h, --help         this text

Environment: MEDIA_DIR (default /opt/media).
```

Try a dry run first:

```bash
sudo /opt/media/music-sync --dry-run
```

The timer and the last run's output:

```bash
systemctl list-timers media-music.timer
journalctl -u media-music.service -e
```

To see how much each folder takes against the player's capacity, run the converter's report:

```bash
docker compose -p media --profile music run --rm walkman report
```

## Quality rules

- Sockseek accepts FLAC, MP3 and WAV at 256 kbps or more, and prefers FLAC, then 320 kbps.
  A file whose bitrate the sharing peer does not report still passes (Sockseek's conditions are
  not strict), so an occasional lower-bitrate MP3 can get through.
- An MP3 source is copied without re-encoding; only its tags are rewritten (ID3v2.3 and ID3v1).
- Everything else (FLAC, WAV, M4A, video) is encoded once to MP3 at 320 kbps constant bitrate,
  44.1 kHz, stereo.
- Names are made safe for FAT and exFAT: reserved characters become spaces, quotes become
  apostrophes, trailing dots and spaces go.

## Upgrades of the old backup

A Backup song below 300 kbps gets a Soulseek search. A song at 256 to 299 kbps needs a result at
320 kbps or more; anything lower needs 256 kbps or more. Matches must contain the title
(`--strict-title`). There is no length check, because many old files are truncated rips.
Songs Soulseek does not have are skipped, except on Sundays or with `--retry-not-found`. When a
better copy exists, `Music/Walkman` uses it instead of the original.

## Capacity

The player (Sony NWZ-B183, 4 GB) plays only MP3 up to 320 kbps, and WMA. About 3.7 GB is usable, so
copy only the folders you want from `Music/Walkman`.

## Getting the files onto the Walkman

The share reaches the Mac through the Nextcloud external storage called "HDD", which exposes the
whole share. Open the `Music/Walkman` folder there, and copy the folders you want to the player.

## Limitations

- Soulseek is peer to peer: a song may be missing, mislabelled or low quality. Not-found songs are
  retried weekly.
- Only playlists the Spotify account owns or collaborates on can be read.
- Sockseek is built from source at a pinned commit (v3.0.6); it is not updated by the nightly image
  updater.
- Soulseek searches are rate limited, so a full upgrade pass over a large backup takes hours. The
  nightly run is limited to four hours.
- The music services need `MEDIA_ROOT/Music` to exist; the installer creates it.
