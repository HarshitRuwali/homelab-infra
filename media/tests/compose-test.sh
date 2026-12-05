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
: > "$scratch/secrets/httpproxy_password"
sed "s#^MEDIA_DIR=.*#MEDIA_DIR=$scratch#" "$MEDIA_ENV_EXAMPLE" > "$scratch/.env"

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
done < <(python3 -I - "$rendered" <<'PY'
import json
import sys

cfg = json.load(open(sys.argv[1]))
services = cfg["services"]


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

# 2. Exactly these services publish ports: gluetun (qBittorrent's WebUI) and the
#    three arr WebUIs. flaresolverr is reached by name and publishes nothing,
#    and neither do the host-network services.
owners = sorted({name for name, _ in published})
expected = ["gluetun", "prowlarr", "radarr", "sonarr"]
say(owners == expected, f"ports are published by gluetun, prowlarr, radarr and sonarr only (found: {owners})")
say(not services["flaresolverr"].get("ports"), "flaresolverr publishes no port")

# 2b. flaresolverr leaves through gluetun-music's tunnel: it shares that
#     namespace, waits for it to be healthy, and publishes nothing.
mode = services["flaresolverr"].get("network_mode")
say(mode == "service:gluetun-music", f"flaresolverr network_mode is service:gluetun-music (found: {mode!r})")
dep = (services["flaresolverr"].get("depends_on") or {}).get("gluetun-music") or {}
say(dep.get("condition") == "service_healthy", f"flaresolverr waits for gluetun-music to be healthy (found: {dep!r})")
say("networks" not in services["flaresolverr"], "flaresolverr declares no networks of its own")

# 2c. The HTTP proxy is never on gluetun: in its namespace 127.0.0.1 is
#     qBittorrent with LocalHostAuth=false, which the proxy could reach.
genv = services["gluetun"].get("environment", {})
proxy_keys = sorted(k for k in genv if k.startswith("HTTPPROXY"))
say(not proxy_keys, f"gluetun has no HTTPPROXY setting at all (found: {proxy_keys})")
gsecrets = [s.get("source") for s in services["gluetun"].get("secrets", [])]
say("httpproxy_password" not in gsecrets, "gluetun is not given the httpproxy_password secret")

# 3. qbittorrent has no network of its own.
mode = services["qbittorrent"].get("network_mode")
say(mode == "service:gluetun", f"qbittorrent network_mode is service:gluetun (found: {mode!r})")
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
# gluetun-music is always on: sockseek (profile music) and flaresolverr join it,
# and the default set contains it.
say("gluetun-music" in services and not services["gluetun-music"].get("profiles"),
    "gluetun-music is always on (no profile)")
musicsharing = ns_members(services, "gluetun-music")
say(musicsharing == ["flaresolverr"],
    f"without the music profile only flaresolverr ends up in gluetun-music's namespace (found: {musicsharing})")
menv = services["gluetun-music"].get("environment", {})
say(menv.get("HTTPPROXY") == "on", f"gluetun-music has its HTTP proxy on (found: {menv.get('HTTPPROXY')!r})")
say(menv.get("HTTPPROXY_PASSWORD_SECRETFILE") == "/run/secrets/httpproxy_password"
    and "HTTPPROXY_PASSWORD" not in menv,
    "gluetun-music reads the proxy password from a secret file, with no plaintext HTTPPROXY_PASSWORD")
msecrets = sorted(s.get("source") for s in services["gluetun-music"].get("secrets", []))
say(msecrets == ["httpproxy_password", "wireguard_music_private_key"],
    f"gluetun-music has exactly the two secrets it needs (found: {msecrets})")
say(not services["gluetun-music"].get("ports"), "gluetun-music publishes no port")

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

# 8. Every service but Plex has a memory cap, and every service has rotated
#    json-file logs. The host has no swap, so an uncapped container can take
#    RAM from its neighbours. Plex is left uncapped on purpose: a transcode
#    needs room, and its peak is about 1 GiB, almost all page cache.
UNCAPPED = {"plex"}
for name, svc in sorted(services.items()):
    mem = svc.get("mem_limit")
    if name in UNCAPPED:
        say(not mem, f"{name} has no memory limit (found: {mem!r})")
        continue
    say(bool(mem) and str(mem) not in ("0", "0b"),
        f"{name} has a memory limit (found: {mem!r})")
    log = svc.get("logging") or {}
    opts = log.get("options") or {}
    say(log.get("driver") == "json-file" and bool(opts.get("max-size")) and bool(opts.get("max-file")),
        f"{name} rotates its logs (json-file with max-size and max-file; found: {log!r})")

# 9. The two services that had no health state have a healthcheck.
for name in ("qbittorrent", "plex-tunnel"):
    hc = services[name].get("healthcheck") or {}
    say(bool(hc.get("test")) and not hc.get("disable"), f"{name} has a healthcheck")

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
say(sharing == ["flaresolverr", "sockseek"],
    f"only sockseek and flaresolverr end up in gluetun-music's namespace (found: {sharing})")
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
for port, name in zip(ports, names):
    published = [str(p.get("published")) for p in services.get(name, {}).get("ports", [])]
    print(("PASS " if published == [port] else "FAIL ")
          + f"install.sh says {name} is on {port}; compose publishes {published}")
PY
)

echo
printf '%d passed, %d failed\n' "$PASS" "$FAIL"
(( FAIL == 0 ))
