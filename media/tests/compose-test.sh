#!/usr/bin/env bash
#
# compose-test.sh - render compose.yaml and assert the properties that keep the
# stack safe. Needs docker with the Compose plugin and python3; it starts no
# container and touches nothing outside a temporary directory.
#
#   ./tests/compose-test.sh
#
# The compose file reads four secrets from MEDIA_DIR/secrets, which do not exist
# in a checkout, so the test renders against a scratch MEDIA_DIR holding empty
# stand-ins (the same trick install.sh uses to validate).
set -uo pipefail
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." || exit 1

PASS=0; FAIL=0
ok() { printf '  \033[32mPASS\033[0m %s\n' "$*"; PASS=$((PASS+1)); }
no() { printf '  \033[31mFAIL\033[0m %s\n' "$*"; FAIL=$((FAIL+1)); }

MEDIA_COMPOSE_FILE="${MEDIA_COMPOSE_FILE:-compose.yaml}"
MEDIA_ENV_EXAMPLE="${MEDIA_ENV_EXAMPLE:-.env.example}"

scratch="$(mktemp -d)"; trap 'rm -rf "$scratch"' EXIT
mkdir -p "$scratch/secrets"
: > "$scratch/secrets/plex-tunnel.env"
: > "$scratch/secrets/wireguard_private_key"
: > "$scratch/secrets/wireguard_music_private_key"
: > "$scratch/secrets/gluetun_control_auth.toml"
# PLEX_HOST_ADDRESS has no default (it is per host), so the test supplies one.
PLEX_TEST_ADDRESS=100.64.0.10
sed -e "s#^MEDIA_DIR=.*#MEDIA_DIR=$scratch#" -e "s#^PLEX_HOST_ADDRESS=.*#PLEX_HOST_ADDRESS=$PLEX_TEST_ADDRESS#" "$MEDIA_ENV_EXAMPLE" > "$scratch/.env"

compose() {
  docker compose --project-directory "$scratch" -f "$MEDIA_COMPOSE_FILE" \
    --env-file "$scratch/.env" "$@"
}

echo "== the file renders =="
if compose config -q 2>"$scratch/err"; then
  ok "docker compose config -q accepts $MEDIA_COMPOSE_FILE"
else
  no "docker compose config -q rejects $MEDIA_COMPOSE_FILE: $(head -3 "$scratch/err" | tr '\n' ' ')"
fi

# The example's own PLEX_HOST_ADDRESS is empty: compose must refuse to render with it
# and say why, rather than fall back to some host's address.
sed "s#^MEDIA_DIR=.*#MEDIA_DIR=$scratch#" "$MEDIA_ENV_EXAMPLE" > "$scratch/.env.unset"
if docker compose --project-directory "$scratch" -f "$MEDIA_COMPOSE_FILE" --env-file "$scratch/.env.unset" config -q 2>"$scratch/err2"; then
  no "compose renders with PLEX_HOST_ADDRESS unset: it must be required"
elif grep -q 'PLEX_HOST_ADDRESS' "$scratch/err2"; then
  ok "compose refuses an unset PLEX_HOST_ADDRESS and names it"
else
  no "compose failed with PLEX_HOST_ADDRESS unset, but not on PLEX_HOST_ADDRESS: $(head -2 "$scratch/err2" | tr '\n' ' ')"
fi

rendered="$scratch/rendered.json"
if ! compose config --format json > "$rendered" 2>"$scratch/err"; then
  no "could not render JSON: $(head -3 "$scratch/err" | tr '\n' ' ')"
  printf '\n%d passed, %d failed\n' "$PASS" "$FAIL"
  exit 1
fi

# One python call prints a line per finding: "PASS <text>" or "FAIL <text>".
echo
echo "== exposure, isolation, limits and logs of the rendered stack =="
while IFS= read -r line; do
  case "$line" in
    PASS\ *) ok "${line#PASS }" ;;
    FAIL\ *) no "${line#FAIL }" ;;
  esac
done < <(PLEX_TEST_ADDRESS="$PLEX_TEST_ADDRESS" python3 -I - "$rendered" <<'PY'
import json
import os
import re
import sys

cfg = json.load(open(sys.argv[1]))
services = cfg["services"]
plex_address = os.environ["PLEX_TEST_ADDRESS"]


def say(ok, text):
    print(("PASS " if ok else "FAIL ") + text)


def ns_owner(svcs, name):
    """The service whose network namespace `name` ends up in, following
    service:X and container:X (a container_name or a service name) chains."""
    by_container = {v.get("container_name", k): k for k, v in svcs.items()}
    seen = set()
    while name not in seen:
        seen.add(name)
        mode = str(svcs[name].get("network_mode", ""))
        kind, _, target = mode.partition(":")
        if kind == "service" and target in svcs:
            name = target
        elif kind == "container" and by_container.get(target) in svcs:
            name = by_container[target]
        elif kind in ("service", "container"):
            return "?" + target
        else:
            return name
    return "?cycle"


def ns_members(svcs, owner):
    return sorted(n for n in svcs if n != owner and ns_owner(svcs, n) == owner)


# 1. No service publishes a port except on 127.0.0.1. A port with no host_ip
#    binds 0.0.0.0, which is what this rule exists to catch.
published = []
bad = []
for name, svc in sorted(services.items()):
    for port in svc.get("ports", []):
        published.append((name, port))
        if port.get("host_ip") != "127.0.0.1":
            bad.append(f"{name} publishes {port.get('published')} on "
                       f"{port.get('host_ip') or '0.0.0.0 (no host_ip)'}")
for item in bad:
    say(False, item)
if not bad:
    say(True, f"every published port ({len(published)}) is bound to 127.0.0.1")

# 2. Exactly these services publish ports: gluetun (qBittorrent's WebUI) and
#    gluetun-music (the three arr WebUIs, because the apps share its
#    namespace). The apps themselves publish nothing, nor does flaresolverr.
owners = sorted({name for name, _ in published})
say(owners == ["gluetun", "gluetun-music"],
    f"ports are published by gluetun and gluetun-music only (found: {owners})")
music_ports = sorted(str(p.get("published")) for p in services["gluetun-music"].get("ports", []))
say(music_ports == ["7878", "8989", "9696"],
    f"gluetun-music publishes the three arr WebUI ports and nothing else (found: {music_ports})")
ARR = ("prowlarr", "radarr", "sonarr")
for name in ARR + ("flaresolverr",):
    say(not services[name].get("ports"), f"{name} publishes no port itself")
    say("networks" not in services[name], f"{name} declares no networks of its own")
    mode = services[name].get("network_mode")
    say(mode == "service:gluetun-music", f"{name} network_mode is service:gluetun-music (found: {mode!r})")

# 2b. Every service in a gluetun namespace waits for that gluetun to be healthy
#     and is restarted with it, so a gluetun restart never strands it.
for name, svc in sorted(services.items()):
    kind, _, target = str(svc.get("network_mode", "")).partition(":")
    if kind != "service":
        continue
    dep = (svc.get("depends_on") or {}).get(target) or {}
    say(dep.get("condition") == "service_healthy" and dep.get("restart") is True,
        f"{name} depends on {target} with condition service_healthy and restart: true (found: {dep!r})")

# 2c. No HTTP proxy anywhere: nothing needs one, and on gluetun it could drive
#     qBittorrent's unauthenticated localhost API. No app proxy setting is
#     referenced either.
for g in ("gluetun", "gluetun-music"):
    genv = services[g].get("environment", {})
    proxy_keys = sorted(k for k in genv if "PROXY" in k.upper())
    say(not proxy_keys, f"{g} has no HTTPPROXY setting at all (found: {proxy_keys})")
    gsecrets = [s.get("source") for s in services[g].get("secrets", [])]
    say("httpproxy_password" not in gsecrets, f"{g} is not given an httpproxy_password secret")
say("httpproxy_password" not in cfg.get("secrets", {}), "no httpproxy_password secret is defined")
proxyish = sorted(n for n, svc in services.items()
                  if any("proxy" in k.lower() for k in (svc.get("environment") or {})))
say(not proxyish, f"no service sets a proxy environment variable (found: {proxyish})")

# 3. qbittorrent has no network of its own, and starts only with gluetun.
mode = services["qbittorrent"].get("network_mode")
say(mode == "service:gluetun", f"qbittorrent network_mode is service:gluetun (found: {mode!r})")
dep = (services["qbittorrent"].get("depends_on") or {}).get("gluetun") or {}
say(dep.get("condition") == "service_healthy" and dep.get("restart") is True,
    f"qbittorrent depends on gluetun, healthy, with restart: true (found: {dep!r})")
say("networks" not in services["qbittorrent"],
    "qbittorrent declares no networks of its own")

# 4. gluetun gets the WireGuard key as a compose secret, not an env value.
secrets = [s.get("source") for s in services["gluetun"].get("secrets", [])]
say("wireguard_private_key" in secrets,
    f"gluetun has the wireguard_private_key secret (found: {secrets})")
env = services["gluetun"].get("environment", {})
say("WIREGUARD_PRIVATE_KEY" not in env,
    "gluetun is not given the key as an environment value")
say(env.get("WIREGUARD_PRIVATE_KEY_SECRETFILE") == "/run/secrets/wireguard_private_key",
    "gluetun reads the key from /run/secrets/wireguard_private_key")

# 5. The host-network services are exactly plex and plex-tunnel.
host = sorted(n for n, s in services.items() if s.get("network_mode") == "host")
say(host == ["plex", "plex-tunnel"], f"host network is used by plex and plex-tunnel only (found: {host})")

# 6. Only qbittorrent joins gluetun's network namespace: anything else there
#    could call qBittorrent's API without a login (LocalHostAuth=false).
sharing = ns_members(services, "gluetun")
say(sharing == ["qbittorrent"],
    f"only qbittorrent ends up in gluetun's network namespace, following service: and container: chains (found: {sharing})")
# gluetun-music is always on: the arr apps and flaresolverr live in its
# namespace, sockseek (profile music) joins it, and the default set contains it.
say("gluetun-music" in services and not services["gluetun-music"].get("profiles"),
    "gluetun-music is always on (no profile)")
musicsharing = ns_members(services, "gluetun-music")
say(musicsharing == ["flaresolverr", "prowlarr", "radarr", "sonarr"],
    f"without the music profile prowlarr, radarr, sonarr and flaresolverr end up in gluetun-music's namespace (found: {musicsharing})")
msecrets = sorted(s.get("source") for s in services["gluetun-music"].get("secrets", []))
say(msecrets == ["gluetun_control_auth", "wireguard_music_private_key"],
    f"gluetun-music has exactly its key and the control-server auth file (found: {msecrets})")
# Neither gluetun's control server may be open: v3's default gives every client
# on the shared loopback a "public" role that can stop the VPN. The generated
# auth file replaces it, and must be mounted at gluetun's default config path.
for g in ("gluetun", "gluetun-music"):
    auth = [x for x in services[g].get("secrets", []) if x.get("source") == "gluetun_control_auth"]
    say(len(auth) == 1 and auth[0].get("target") == "/gluetun/auth/config.toml",
        f"{g} mounts gluetun_control_auth at /gluetun/auth/config.toml (found: {auth})")
    say("HTTP_CONTROL_SERVER_AUTH_CONFIG_FILEPATH" not in services[g].get("environment", {})
        and "HTTP_CONTROL_SERVER_AUTH_DEFAULT_ROLE" not in services[g].get("environment", {}),
        f"{g} does not redirect gluetun's auth config elsewhere")
src = (cfg.get("secrets", {}).get("gluetun_control_auth") or {}).get("file", "")
say(src.endswith("/secrets/gluetun_control_auth.toml"),
    f"gluetun_control_auth comes from MEDIA_DIR/secrets/gluetun_control_auth.toml (found: {src!r})")

# 6b. The compose network has a fixed subnet, and gluetun-music's firewall lets
#     the apps reach Plex's tailnet address and nothing else outside the tunnel
#     (the compose network is allowed by gluetun itself).
ipam = ((cfg.get("networks") or {}).get("default") or {}).get("ipam", {}).get("config") or []
subnet = ipam[0].get("subnet") if ipam else None
say(bool(subnet), f"the compose network has an explicit subnet (found: {subnet!r})")
outbound = [x for x in str(services["gluetun-music"].get("environment", {}).get("FIREWALL_OUTBOUND_SUBNETS", "")).split(",") if x]
say(outbound == [plex_address + "/32"],
    f"gluetun-music's FIREWALL_OUTBOUND_SUBNETS is exactly PLEX_HOST_ADDRESS/32, {plex_address}/32 (found: {outbound})")

# 6c. Both tunnels enforce port forwarding on P2P servers, are pinned to the
#     stable v3 line, and come back after a reboot or a crash.
for g in ("gluetun", "gluetun-music"):
    genv = services[g].get("environment", {})
    say(genv.get("PORT_FORWARD_ONLY") == "on" and genv.get("VPN_PORT_FORWARDING") == "on",
        f"{g} forwards a port on P2P servers only (PORT_FORWARD_ONLY and VPN_PORT_FORWARDING on; found: {genv.get('PORT_FORWARD_ONLY')!r}, {genv.get('VPN_PORT_FORWARDING')!r})")
    say(services[g].get("image") == "qmcgaw/gluetun:v3",
        f"{g} is pinned to qmcgaw/gluetun:v3 (found: {services[g].get('image')!r})")
for name, svc in sorted(services.items()):
    say(svc.get("restart") == "unless-stopped", f"{name} restarts unless stopped (found: {svc.get('restart')!r})")

# 7. The arr apps mount Torrent and media, and never the whole share. Only
#    plex mounts MEDIA_ROOT itself, and read-only.
root = None
for v in services["plex"].get("volumes", []):
    if v.get("target") == "/data/share":
        root = v["source"]
for name in ("radarr", "sonarr"):
    sources = {v.get("source"): v for v in services[name].get("volumes", [])}
    targets = {v.get("target") for v in services[name].get("volumes", [])}
    say(root is not None and f"{root}/Torrent" in sources and f"{root}/media" in sources
        and {"/data/share/Torrent", "/data/share/media"} <= targets,
        f"{name} mounts MEDIA_ROOT/Torrent and MEDIA_ROOT/media")
plex_root = [v for v in services["plex"].get("volumes", []) if v.get("source") == root]
say(root is not None and len(plex_root) == 1 and plex_root[0].get("read_only") is True,
    "plex mounts the whole MEDIA_ROOT read-only")
whole = sorted(n for n, s in services.items() if n != "plex"
               and any(v.get("source") == root or v.get("target") == "/data/share"
                       for v in s.get("volumes", [])))
say(root is not None and not whole, f"no service except plex mounts the whole MEDIA_ROOT (found: {whole})")

# 7b. A bind of the share fails when the share is not mounted, instead of
#     Docker creating the directory: bind.create_host_path is false.
for name, svc in sorted(services.items()):
    for v in svc.get("volumes", []):
        src = str(v.get("source", ""))
        if root and v.get("type") == "bind" and (src == root or src.startswith(root + "/")):
            flag = (v.get("bind") or {}).get("create_host_path")
            say(flag is False, f"{name} mounts {v.get('target')} from the share with create_host_path: false (found: {flag!r})")

# 8. Every service but Plex has a memory cap, and every service has rotated
#    json-file logs. The host has no swap, so an uncapped container can take
#    RAM from its neighbours. Plex is left uncapped on purpose: a transcode
#    needs room, and its peak is about 1 GiB, almost all page cache.
UNCAPPED = {"plex"}


def log_bytes(text):
    m = re.fullmatch(r"(\d+)([kmg]?)b?", str(text).strip().lower())
    return int(m.group(1)) * {"": 1, "k": 1 << 10, "m": 1 << 20, "g": 1 << 30}[m.group(2)] if m else None


for name, svc in sorted(services.items()):
    # Logs first: Plex is exempt from the memory cap, not from log rotation. The
    # size must be a real bound (the daemon refuses 0 and negatives, and a huge
    # size is no rotation), and so must the file count.
    log = svc.get("logging") or {}
    opts = log.get("options") or {}
    size = log_bytes(opts.get("max-size", ""))
    files = str(opts.get("max-file", ""))
    say(log.get("driver") == "json-file" and size is not None and (1 << 20) <= size <= (100 << 20)
        and files.isdigit() and 1 <= int(files) <= 10,
        f"{name} rotates its logs (json-file, max-size 1m to 100m, max-file 1 to 10; found: {log!r})")
    mem = svc.get("mem_limit")
    if name in UNCAPPED:
        say(not mem, f"{name} has no memory limit (found: {mem!r})")
    else:
        say(bool(mem) and str(mem) not in ("0", "0b"),
            f"{name} has a memory limit (found: {mem!r})")
# Radarr and Sonarr got OOM-killed at 512m during an ffprobe scan.
for name in ("radarr", "sonarr"):
    mem = services[name].get("mem_limit")
    say(str(mem) in ("1g", "1073741824"), f"{name} is capped at 1g by default (found: {mem!r})")

# 9. Every app has a healthcheck that asks the app itself (plex and gluetun
#    have one from their image). The arr apps answer /ping on their own port.
for name in ("qbittorrent", "plex-tunnel", "prowlarr", "radarr", "sonarr", "flaresolverr"):
    hc = services[name].get("healthcheck") or {}
    say(bool(hc.get("test")) and not hc.get("disable"), f"{name} has a healthcheck")
for name, port in (("prowlarr", "9696"), ("radarr", "7878"), ("sonarr", "8989")):
    test = " ".join((services[name].get("healthcheck") or {}).get("test", []))
    say(f"http://localhost:{port}/ping" in test and "curl" in test,
        f"{name}'s healthcheck is curl on http://localhost:{port}/ping (found: {test!r})")
test = " ".join((services["flaresolverr"].get("healthcheck") or {}).get("test", []))
say("http://localhost:8191/health" in test, f"flaresolverr's healthcheck asks http://localhost:8191/health (found: {test!r})")
# Everything in a gluetun namespace also asks gluetun's health server on the
# shared loopback, so a namespace whose owner was restarted (only lo left) turns
# the container unhealthy instead of leaving it green on its own /ping.
for name, svc in sorted(services.items()):
    if not str(svc.get("network_mode", "")).startswith("service:gluetun"):
        continue
    test = " ".join((svc.get("healthcheck") or {}).get("test", []))
    say("http://127.0.0.1:9999/" in test,
        f"{name}'s healthcheck also asks gluetun's health server on 127.0.0.1:9999 (found: {test!r})")

# 10. plex-tunnel shares the host network, so its metrics endpoint must stay on
#    loopback (cloudflared's default is 0.0.0.0:20241).
metrics = services["plex-tunnel"].get("environment", {}).get("TUNNEL_METRICS", "")
say(metrics.startswith("127.0.0.1:"), f"plex-tunnel metrics listen on loopback (found: {metrics!r})")
PY
)

# The music services sit behind a profile, so they are rendered separately.
rendered_music="$scratch/rendered-music.json"
if ! compose --profile music config --format json > "$rendered_music" 2>"$scratch/err"; then
  no "could not render JSON with --profile music: $(head -3 "$scratch/err" | tr '\n' ' ')"
  printf '\n%d passed, %d failed\n' "$PASS" "$FAIL"
  exit 1
fi

echo
echo "== the music profile =="
while IFS= read -r line; do
  case "$line" in
    PASS\ *) ok "${line#PASS }" ;;
    FAIL\ *) no "${line#FAIL }" ;;
  esac
done < <(python3 -I - "$rendered" "$rendered_music" <<'PY'
import json
import re
import sys

default = json.load(open(sys.argv[1]))["services"]
full = json.load(open(sys.argv[2]))["services"]


def say(ok, text):
    print(("PASS " if ok else "FAIL ") + text)


def ns_owner(svcs, name):
    """The service whose network namespace `name` ends up in, following
    service:X and container:X (a container_name or a service name) chains."""
    by_container = {v.get("container_name", k): k for k, v in svcs.items()}
    seen = set()
    while name not in seen:
        seen.add(name)
        mode = str(svcs[name].get("network_mode", ""))
        kind, _, target = mode.partition(":")
        if kind == "service" and target in svcs:
            name = target
        elif kind == "container" and by_container.get(target) in svcs:
            name = by_container[target]
        elif kind in ("service", "container"):
            return "?" + target
        else:
            return name
    return "?cycle"


def ns_members(svcs, owner):
    return sorted(n for n in svcs if n != owner and ns_owner(svcs, n) == owner)


MUSIC = ["sockseek", "walkman"]
say(all(n in full for n in MUSIC), "--profile music renders sockseek and walkman")
say(not any(n in default for n in MUSIC),
    f"without the profile neither music service renders (found: {sorted(set(MUSIC) & set(default))})")
say(sorted(set(full) - set(MUSIC)) == sorted(default),
    "the music profile adds only sockseek and walkman to the default set")
for n in MUSIC:
    say(full[n].get("profiles") == ["music"], f"{n} is in the music profile only (found: {full[n].get('profiles')})")
    say(not full[n].get("ports"), f"{n} publishes no port")
mode = full["sockseek"].get("network_mode")
say(mode == "service:gluetun-music", f"sockseek network_mode is service:gluetun-music (found: {mode!r})")
mode = full["walkman"].get("network_mode")
say(mode == "none", f"walkman network_mode is none (found: {mode!r})")
sharing = ns_members(full, "gluetun-music")
say(sharing == ["flaresolverr", "prowlarr", "radarr", "sockseek", "sonarr"],
    f"only the arr apps, flaresolverr and sockseek end up in gluetun-music's namespace (found: {sharing})")
dep = (full["sockseek"].get("depends_on") or {}).get("gluetun-music") or {}
say(dep.get("condition") == "service_healthy" and dep.get("restart") is True,
    f"sockseek depends on gluetun-music, healthy, with restart: true (found: {dep!r})")
# Leak property: every service except plex, plex-tunnel and the two gluetuns
# is in a gluetun namespace (walkman has no network at all, which is stricter).
HOSTLIKE = {"plex", "plex-tunnel", "gluetun", "gluetun-music"}
loose = sorted(n for n, svc in full.items() if n not in HOSTLIKE
               and not (str(svc.get("network_mode", "")).startswith("service:gluetun")
                        or svc.get("network_mode") == "none"))
say(not loose, f"every service except plex, plex-tunnel and the gluetuns is in a gluetun namespace or has no network (found outside: {loose})")
withnet = sorted(n for n, svc in full.items() if n not in HOSTLIKE and (svc.get("ports") or svc.get("networks")) )
say(not withnet, f"no service in a namespace has ports or networks of its own (found: {withnet})")
sharing = ns_members(full, "gluetun")
say(sharing == ["qbittorrent"], f"with the profile only qbittorrent still ends up in gluetun's namespace (found: {sharing})")
ctx = full["sockseek"].get("build", {}).get("context", "")
say(re.search(r"#[0-9a-f]{40}$", ctx) is not None, f"sockseek build context is pinned to a 40-hex commit (found: {ctx!r})")
nofile = full["sockseek"].get("ulimits", {}).get("nofile")
soft = nofile.get("soft") if isinstance(nofile, dict) else nofile
say(isinstance(soft, int) and soft >= 8192,
    f"sockseek raises its open-file limit above Docker's 1024 (peers hold sockets; found: {nofile!r})")
secrets = [s.get("source") for s in full["gluetun-music"].get("secrets", [])]
say("wireguard_music_private_key" in secrets, f"gluetun-music has the music key secret (found: {secrets})")
env = full["gluetun-music"].get("environment", {})
say(env.get("WIREGUARD_PRIVATE_KEY_SECRETFILE") == "/run/secrets/wireguard_music_private_key"
    and "WIREGUARD_PRIVATE_KEY" not in env, "gluetun-music reads its own key from a secret file, not an env value")
whole = [n for n in ("sockseek", "walkman") if any(v.get("target") == "/data/share" for v in full[n].get("volumes", []))]
say(not whole, "sockseek and walkman never mount the whole share")
PY
)

echo
echo "== install.sh agrees with the compose file =="
# install.sh keeps the arr WebUI ports in its own lists (preflight, tailscale
# serve, verify). They must match what compose.yaml publishes.
arr_ports="$(sed -n 's/^ARR_PORTS=(\(.*\))$/\1/p' install.sh)"
arr_names="$(sed -n 's/^ARR_NAMES=(\(.*\))$/\1/p' install.sh)"
while IFS= read -r line; do
  case "$line" in
    PASS\ *) ok "${line#PASS }" ;;
    FAIL\ *) no "${line#FAIL }" ;;
  esac
done < <(python3 -I - "$rendered" "$arr_ports" "$arr_names" <<'PY'
import json
import sys

services = json.load(open(sys.argv[1]))["services"]
ports, names = sys.argv[2].split(), sys.argv[3].split()
if not ports or len(ports) != len(names):
    print(f"FAIL install.sh ARR_PORTS and ARR_NAMES are missing or differ in length ({ports} / {names})")
    sys.exit()
published = sorted(str(p.get("published")) for p in services["gluetun-music"].get("ports", []))
print(("PASS " if published == sorted(ports) else "FAIL ")
      + f"install.sh's ARR_PORTS {sorted(ports)} are the ports gluetun-music publishes {published}")
for port, name in zip(ports, names):
    test = " ".join((services.get(name, {}).get("healthcheck") or {}).get("test", []))
    print(("PASS " if f"localhost:{port}/" in test else "FAIL ")
          + f"install.sh says {name} is on {port}; its healthcheck asks {test!r}")
PY
)

echo
echo "== defaults carried by compose.yaml itself (an older installed .env lacks the new keys) =="
for pair in RADARR_MEM_LIMIT:1g SONARR_MEM_LIMIT:1g; do
  k="${pair%%:*}"; v="${pair##*:}"
  if grep -qF "\${$k:-$v}" "$MEDIA_COMPOSE_FILE" && [[ "$(sed -n "s/^$k=//p" "$MEDIA_ENV_EXAMPLE")" == "$v" ]]; then
    ok "$k defaults to $v in compose.yaml and .env.example"
  else
    no "$k does not default to $v in both compose.yaml and .env.example"
  fi
done
# PLEX_HOST_ADDRESS is per host: no default in compose.yaml, an empty line in the example.
if grep -qF '${PLEX_HOST_ADDRESS:?' "$MEDIA_COMPOSE_FILE" && ! grep -qF '${PLEX_HOST_ADDRESS:-' "$MEDIA_COMPOSE_FILE" \
   && grep -qxF 'PLEX_HOST_ADDRESS=' "$MEDIA_ENV_EXAMPLE"; then
  ok "PLEX_HOST_ADDRESS is required in compose.yaml and empty in .env.example"
else
  no "PLEX_HOST_ADDRESS must be required (\${PLEX_HOST_ADDRESS:?...}) in compose.yaml and empty in .env.example"
fi
sub="$(sed -n 's/^MEDIA_SUBNET=//p' "$MEDIA_ENV_EXAMPLE")"
if [[ -n "$sub" ]] && grep -qF "\${MEDIA_SUBNET:-$sub}" "$MEDIA_COMPOSE_FILE"; then
  ok "MEDIA_SUBNET has the same default ($sub) in compose.yaml and .env.example"
else
  no "MEDIA_SUBNET differs between compose.yaml and .env.example"
fi

echo
printf '%d passed, %d failed\n' "$PASS" "$FAIL"
(( FAIL == 0 ))
