#!/usr/bin/env bash
#
# install-test.sh - run install.sh against a scratch MEDIA_DIR with fake
# docker, findmnt, ss, sudo, curl, sleep and tailscale commands first on PATH.
# No real Docker, no network and no root are needed, and nothing outside a
# temporary directory is touched. It asserts the properties of the installer
# that are easy to break by editing it:
#
#   - qBittorrent.conf is seeded when missing and never touched when present
#   - the compose file is validated before anything is installed
#   - --no-tailscale-serve removes an existing serve for every WebUI port
#   - the arr services need no secret: they start and are served without one
#   - the media/movies and media/tv folders and the arr config dirs are created
#   - a MEDIA_DIR that disagrees with the installed .env is refused
#   - the verify step polls the WebUI and checks IPv4 exit addresses
#   - the second tunnel (gluetun-music) holds the arr apps and FlareSolverr:
#     its key is required (--apply fails without it, a dry run warns), they are
#     started only with it, and their exit address must equal the tunnel's
#   - docker.service gets a drop-in (WantsMountsFor=MEDIA_ROOT, never the
#     Requires form), the same content every run, installed before the reload
#   - the gluetun control-server auth file is generated once (an API key role
#     with no routes), never overwritten, never printed, and --apply checks
#     that both control servers answer 401
#   - PLEX_HOST_ADDRESS is required: no value, no install
#   - music (docs/music.md): sockseek is built and the nightly timer enabled
#     only when sockseek.conf exists
#
#   ./tests/install-test.sh
#
# shellcheck disable=SC2016  # single quotes are deliberate: literal $ in patterns
set -uo pipefail
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." || exit 1

PASS=0; FAIL=0
ok() { printf '  \033[32mPASS\033[0m %s\n' "$*"; PASS=$((PASS+1)); }
no() { printf '  \033[31mFAIL\033[0m %s\n' "$*"; FAIL=$((FAIL+1)); }

# install.sh checks /dev/net/tun itself, and a test cannot fake a device node.
# A skip is fine on a developer machine, but a CI run that skips proves nothing.
if [[ ! -e /dev/net/tun ]]; then
  if [[ -n "${CI:-}" ]]; then
    echo "FAIL: /dev/net/tun is missing on this CI runner, so install-test.sh cannot run install.sh (it would stop in preflight). Use a runner with /dev/net/tun." >&2
    exit 1
  fi
  echo "SKIP: /dev/net/tun is missing on this host, install.sh would stop in preflight"
  exit 0
fi

T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
BIN="$T/bin"; mkdir -p "$BIN"
LOG="$T/fake.log"; : > "$LOG"

# --- fakes ------------------------------------------------------------------
fake() { printf '#!/usr/bin/env bash\n%s\n' "$2" > "$BIN/$1"; chmod +x "$BIN/$1"; }

fake docker '
echo "docker $*" >> "$FAKE_LOG"
case "$*" in
  "compose version --short") echo 2.40.0 ;;
  "compose version")         echo "Docker Compose version v2.40.0" ;;
  *" config -q")             [[ -z "${FAKE_CONFIG_FAIL:-}" ]] || { echo "fake: compose invalid" >&2; exit 1; } ;;
  "inspect "*)               echo healthy ;;
  "exec gluetun wget "*)     echo "${FAKE_VPN_IP-198.51.100.7}" ;;
  "exec gluetun-music wget "*) echo "${FAKE_MUSIC_IP-198.51.100.9}" ;;
  "exec prowlarr curl -4 "*)   echo "${FAKE_ARR_IP-198.51.100.9}" ;;
  "exec "*" curl -s -m 10 -o /dev/null -w "*":8000/"*) printf "%s" "${FAKE_CTRL_CODE-401}" ;;
esac
exit 0'
fake findmnt 'exit 0'
fake systemctl 'echo "systemctl $*" >> "$FAKE_LOG"; exit 0'
fake ss 'exit 0'
fake sleep 'exit 0'
# sudo without privileges: run the command, dropping -o/-g from install.
fake sudo '
if [[ "$1" == install ]]; then
  shift; args=()
  while (($#)); do case "$1" in -o|-g) shift 2 ;; *) args+=("$1"); shift ;; esac; done
  exec /usr/bin/install "${args[@]}"
fi
exec "$@"'
fake tailscale '
echo "tailscale $*" >> "$FAKE_LOG"
[[ "$*" == *" off" ]] && { echo "serve config not found" >&2; exit 1; }
exit 0'
# curl: Plex answers; the WebUI refuses FAKE_WEBUI_REFUSALS times, then 200;
# the IPv4 endpoint answers only when -4 is given.
fake curl '
args=" $* "
echo "curl $*" >> "$FAKE_LOG"
if [[ "$args" == *"%{http_code}"* ]]; then
  n=$(cat "$FAKE_STATE/webui" 2>/dev/null || echo 0); echo $((n+1)) > "$FAKE_STATE/webui"
  if (( n < ${FAKE_WEBUI_REFUSALS:-0} )); then printf 000; exit 7; fi
  printf 200; exit 0
fi
if [[ "$args" == *"ipv4.icanhazip.com"* ]]; then
  [[ "$args" == *" -4 "* ]] || exit 6
  [[ -z "${FAKE_HOST_IP_EMPTY:-}" ]] || exit 6
  echo "${FAKE_HOST_IP-203.0.113.5}"; exit 0
fi
exit 0'

# --- helpers ----------------------------------------------------------------
# newdir <name>: a MEDIA_DIR with the settings and both VPN keys in place, and
# a media share, all inside the scratch directory.
newdir() {
  local d="$T/$1"
  mkdir -p "$d/secrets" "$T/share/Torrent"
  echo dummy > "$d/secrets/wireguard_private_key"
  echo dummy > "$d/secrets/wireguard_music_private_key"
  sed -e "s#^MEDIA_DIR=.*#MEDIA_DIR=$d#" -e "s#^MEDIA_ROOT=.*#MEDIA_ROOT=$T/share#" -e "s#^PLEX_HOST_ADDRESS=.*#PLEX_HOST_ADDRESS=100.64.0.10#" .env.example > "$d/.env"
  printf '%s' "$d"
}
# inst <media_dir> <install.sh args...>: output in $out, exit code in $rc.
inst() {
  local d="$1"; shift
  out="$T/out.$RANDOM"
  mkdir -p "$T/units"   # /etc/systemd/system exists on a real host
  FAKE_LOG="$LOG" FAKE_STATE="$T/state" PATH="$BIN:$PATH" MEDIA_DIR="$d" UNIT_DIR="$T/units" \
    ./install.sh "$@" > "$out" 2>&1
  rc=$?
}
reset() { rm -rf "$T/state"; mkdir -p "$T/state"; unset FAKE_CONFIG_FAIL FAKE_VPN_IP FAKE_MUSIC_IP FAKE_ARR_IP FAKE_CTRL_CODE FAKE_HOST_IP FAKE_HOST_IP_EMPTY FAKE_WEBUI_REFUSALS; : > "$LOG"; }
has()   { grep -qE -e "$1" "$out"; }
line()  { grep -nE -e "$1" "$out" | head -1 | cut -d: -f1; }
check() { # check <description> <command...>
  local desc="$1"; shift
  if "$@"; then ok "$desc"; else no "$desc"; sed 's/^/        | /' "$out" | head -40; fi
}
nothas() { ! has "$1"; }

SEED_RE='install -m 0640 -o 100000 -g 100000 .*/qBittorrent\.conf .*/config/qbittorrent/qBittorrent/qBittorrent\.conf'

echo "== dry run: the qBittorrent.conf seed step =="
reset; d="$(newdir seed-missing)"; inst "$d"
check "dry run exits 0" test "$rc" -eq 0
check "dry run prints the seed step when qBittorrent.conf is missing" has "$SEED_RE"
check "dry run creates the qBittorrent config directory step" has 'install -d -m 0750 -o 100000 -g 100000 .*/config/qbittorrent/qBittorrent$'
check "dry run does not create the file" test ! -e "$d/config/qbittorrent/qBittorrent/qBittorrent.conf"
check "dry run installs nothing" test ! -e "$d/compose.yaml"

reset; d="$(newdir seed-present)"
mkdir -p "$d/config/qbittorrent/qBittorrent"; echo custom > "$d/config/qbittorrent/qBittorrent/qBittorrent.conf"
inst "$d"
check "dry run does not print the seed step when qBittorrent.conf exists" nothas "$SEED_RE"
check "dry run says the existing qBittorrent.conf is kept" has 'qBittorrent\.conf kept as is'

echo
echo "== validation happens before anything is installed =="
reset; d="$(newdir order)"; inst "$d"
v="$(line 'compose file validates')"; f="$(line 'install -m 0644 .*/compose\.yaml')"
check "validation output appears before the compose.yaml install step (lines ${v:-none} and ${f:-none})" \
  test -n "$v" -a -n "$f" -a "${v:-9999}" -lt "${f:-0}"
reset; d="$(newdir invalid)"; echo "stale" > "$d/compose.yaml"
FAKE_CONFIG_FAIL=1 inst "$d" --apply
check "an invalid compose file stops --apply" test "$rc" -ne 0
check "an invalid compose file does not replace the installed copy" test "$(cat "$d/compose.yaml")" = stale
check "an invalid compose file is reported" has 'compose\.yaml does not validate'

echo
echo "== --no-tailscale-serve =="
reset; d="$(newdir ts-on)"; inst "$d"
for port in 8081 9696 7878 8989; do
  check "the default publishes port $port" has "tailscale serve --bg --tcp $port tcp://127\\.0\\.0\\.1:$port"
  check "the default does not remove a serve for $port" nothas "serve --tcp $port off"
done
reset; d="$(newdir ts-off)"; inst "$d" --no-tailscale-serve
for port in 8081 9696 7878 8989; do
  check "--no-tailscale-serve prints the serve off action for $port" has "tailscale serve --tcp $port off"
done
check "--no-tailscale-serve does not publish the WebUI" nothas 'serve --bg'
check "dry run does not run tailscale" test -z "$(grep '^tailscale' "$LOG")"

reset; d="$(newdir ts-novpn)"; rm "$d/secrets/wireguard_private_key"; inst "$d"
check "without the VPN key the qBittorrent WebUI is not published" nothas 'tailscale serve --bg --tcp 8081 '
for port in 9696 7878 8989; do
  check "without the VPN key port $port is still published" has "tailscale serve --bg --tcp $port tcp://127\\.0\\.0\\.1:$port"
done

echo
echo "== the arr services =="
reset; d="$(newdir arr-dry)"; inst "$d"
for c in prowlarr radarr sonarr; do
  check "dry run creates config/$c" has "install -d -m 0750 -o 100000 -g 100000 .*/config/$c\$"
done
check "dry run creates media/movies on the share" has "mkdir -p $T/share/media/movies\$"
check "dry run creates media/tv on the share" has "mkdir -p $T/share/media/tv\$"
# exFAT refuses chown and chmod, so the share folders get neither.
check "share folders are made without owner or mode" nothas "install -d .*$T/share/media/"
check "dry run starts gluetun-music, then the apps in its namespace" has 'up -d .*gluetun-music prowlarr radarr sonarr flaresolverr'
check "dry run creates no media folder" test ! -e "$T/share/media"
reset; d="$(newdir arr-nosecret)"; rm "$d/secrets/wireguard_private_key" "$d/secrets/wireguard_music_private_key"
inst "$d"
check "without secrets only plex is started" has 'up -d plex$'
check "without the music key the arr apps are not listed (they need its namespace; --apply refuses anyway)" nothas 'up -d .*(prowlarr|radarr|sonarr)'
check "without the VPN key gluetun is not started" nothas 'up -d .*gluetun'
reset; d="$(newdir arr-apply)"
inst "$d" --apply --no-tailscale-serve
check "--apply succeeds with the arr services" test "$rc" -eq 0
for c in prowlarr radarr sonarr; do
  check "--apply created config/$c" test -d "$d/config/$c"
done
check "--apply created media/movies" test -d "$T/share/media/movies"
check "--apply created media/tv" test -d "$T/share/media/tv"
for port in 9696 7878 8989; do
  check "verify polls the WebUI on $port" grep -q "curl .*http://127.0.0.1:$port/" "$LOG"
done
check "verify checks flaresolverr from inside prowlarr, on localhost" \
  grep -q 'docker exec prowlarr curl -fsS -m 10 http://localhost:8191/' "$LOG"
check "verify reports flaresolverr" has 'flaresolverr answers from prowlarr on http://localhost:8191'
check "the old flaresolverr hosts are not used" nothas 'http://(flaresolverr|gluetun-music):8191'
check "verify compares prowlarr's exit address with the tunnel's" grep -q 'docker exec prowlarr curl -4 .*ipv4.icanhazip.com' "$LOG"
check "verify reports that prowlarr exits through the tunnel" has 'prowlarr exits through the gluetun-music tunnel'
check "the closing output points at the upgrade steps in docs/migration.md" has 'docs/migration\.md'
check "nothing mentions the removed HTTP proxy" nothas '8888|httpproxy|proxy password'
reset; d="$(newdir arr-leak)"
FAKE_ARR_IP=203.0.113.5 inst "$d" --apply --no-tailscale-serve
check "an arr exit address that is not the tunnel's fails --apply" test "$rc" -ne 0
check "the failure names prowlarr's exit address" has "prowlarr's exit address"

echo
echo "== the second tunnel key =="
CA='secrets/gluetun_control_auth.toml'
reset; d="$(newdir ca-dry)"; inst "$d"
check "dry run prints the auth file generation step when it is missing" has "sh -c .*/dev/urandom.* $d/$CA\$"
check "dry run does not create the auth file" test ! -e "$d/$CA"
reset; d="$(newdir pw-apply)"; inst "$d" --apply --no-tailscale-serve
check "--apply creates the control-server auth file, mode 0600" test "$(stat -c %a "$d/$CA")" = 600
check "it holds one API-key role with no routes and no auth = none" bash -c 'f="$1"; [[ "$(grep -c "^\[\[roles\]\]" "$f")" = 1 ]] && grep -qxE "apikey = \"[A-Za-z0-9]{48}\"" "$f" && grep -qx "routes = \[\]" "$f" && grep -qx "auth = \"apikey\"" "$f" && ! grep -qi "none" "$f"' _ "$d/$CA"
check "the API key is not printed" bash -c '! grep -qF "$(sed -n "s/^apikey = \"\(.*\)\"/\1/p" "$1")" "$2"' _ "$d/$CA" "$out"
check "the API key is not in any fake command line" bash -c '! grep -qF "$(sed -n "s/^apikey = \"\(.*\)\"/\1/p" "$1")" "$2"' _ "$d/$CA" "$LOG"
check "verify asks both control servers and reports 401 (prowlarr and qbittorrent)" bash -c 'grep -c "refuses an unauthenticated request (401)" "$1" | grep -qx 2' _ "$out"
cp "$d/$CA" "$T/ca-first"; echo keepme > "$d/$CA"
reset; inst "$d" --apply --no-tailscale-serve
check "a second --apply keeps an existing auth file byte for byte" test "$(cat "$d/$CA")" = keepme
check "a second --apply says it is kept" has 'gluetun_control_auth\.toml present, kept as is'
: > "$d/$CA"
reset; inst "$d" --apply --no-tailscale-serve
check "an empty auth file is regenerated" grep -qE '^apikey = "[A-Za-z0-9]{48}"$' "$d/$CA"
# A generator that writes no key (a fake head) must stop --apply.
reset; d="$(newdir ca-fail)"; mkdir -p "$T/badbin"
printf '#!/bin/sh\nexit 0\n' > "$T/badbin/head"; chmod +x "$T/badbin/head"
OLDPATH="$PATH"; PATH="$T/badbin:$PATH"; inst "$d" --apply --no-tailscale-serve; PATH="$OLDPATH"
check "--apply fails when the generated auth file has no key" test "$rc" -ne 0
check "the failure names the auth file" has 'could not generate .*gluetun_control_auth\.toml'
check "nothing is started after that failure" test -z "$(grep 'up -d' "$LOG")"
reset; d="$(newdir ctrl-open)"; FAKE_CTRL_CODE=200 inst "$d" --apply --no-tailscale-serve
check "a control server that answers 200 unauthenticated fails --apply" test "$rc" -ne 0
check "the failure names the control server" has 'control server next to .* answered 200'
reset; d="$(newdir plex-unset)"; sed -i 's#^PLEX_HOST_ADDRESS=.*#PLEX_HOST_ADDRESS=#' "$d/.env"; inst "$d"
check "an empty PLEX_HOST_ADDRESS stops the installer, even in a dry run" test "$rc" -ne 0
check "the failure names PLEX_HOST_ADDRESS and where to set it" has 'PLEX_HOST_ADDRESS is .<unset>.*docs/setup\.md'
reset; d="$(newdir plex-junk)"; sed -i 's#^PLEX_HOST_ADDRESS=.*#PLEX_HOST_ADDRESS=not-an-ip#' "$d/.env"; inst "$d"
check "a PLEX_HOST_ADDRESS that is not an IPv4 address stops the installer" test "$rc" -ne 0
reset; d="$(newdir pw-apply2)"; inst "$d" --apply --no-tailscale-serve
check "gluetun-music and the apps are started with the other services" has 'up -d .*gluetun-music prowlarr radarr sonarr flaresolverr'
check "no proxy password is generated any more" test ! -e "$d/secrets/httpproxy_password"
reset; d="$(newdir nokey-apply)"; rm "$d/secrets/wireguard_music_private_key"
inst "$d" --apply --no-tailscale-serve
check "--apply without the music key fails" test "$rc" -ne 0
check "the failure names the key file and why" has 'wireguard_music_private_key: Prowlarr, Radarr, Sonarr and FlareSolverr run inside the gluetun-music tunnel'
check "the failure comes before any change" test ! -e "$d/compose.yaml"
check "nothing was started" test -z "$(grep 'up -d' "$LOG")"
reset; d="$(newdir nokey-dry)"; rm "$d/secrets/wireguard_music_private_key"; inst "$d"
check "a dry run without the music key still exits 0" test "$rc" -eq 0
check "a dry run without the music key warns that --apply will stop" has 'no .*wireguard_music_private_key: --apply will stop here'
check "gluetun-music is not in the start list without its key" nothas 'up -d .*gluetun-music'
check "flaresolverr is not in the start list without the key either" nothas 'up -d .*flaresolverr'
reset; d="$(newdir emptykey-apply)"; : > "$d/secrets/wireguard_music_private_key"
inst "$d" --apply --no-tailscale-serve
check "an empty music key counts as missing: --apply fails" test "$rc" -ne 0

echo
echo "== docker waits for the share =="
DROP='media-storage.conf'
reset; d="$(newdir dropin-dry)"; rm -rf "$T/units"; inst "$d"
check "dry run prints the drop-in install under docker.service.d" has "install -m 0644 .*media-storage\\.conf $T/units/docker\\.service\\.d/$DROP\$"
check "the drop-in is installed before the systemd reload" bash -c '[[ "$(grep -n "media-storage.conf" "$1" | tail -1 | cut -d: -f1)" -lt "$(grep -n "systemctl daemon-reload" "$1" | head -1 | cut -d: -f1)" ]]' _ "$out"
check "dry run writes no drop-in" test ! -e "$T/units/docker.service.d/$DROP"
reset; d="$(newdir dropin-apply)"; inst "$d" --apply --no-tailscale-serve
drop="$T/units/docker.service.d/$DROP"
printf '%s\n' '[Unit]' "WantsMountsFor=$T/share" > "$T/expected-dropin"
check "the drop-in never uses the Requires form" bash -c '! grep -q "RequiresMountsFor" "$1"' _ "$drop"
check "--apply writes the drop-in with WantsMountsFor=MEDIA_ROOT and nothing else" cmp -s "$drop" "$T/expected-dropin"
check "the drop-in is mode 0644" test "$(stat -c %a "$drop")" = 644
check "--apply reloads systemd after the drop-in" grep -q '^systemctl daemon-reload' "$LOG"
cp "$drop" "$T/dropin-first"
reset; inst "$d" --apply --no-tailscale-serve
check "a second --apply leaves the drop-in identical" cmp -s "$drop" "$T/dropin-first"
check "a second --apply succeeds" test "$rc" -eq 0
echo "stale" > "$drop"
reset; inst "$d" --apply --no-tailscale-serve
check "a stale drop-in is rewritten" cmp -s "$drop" "$T/expected-dropin"

# musicdir <name>: like newdir, with sockseek.conf in place.
musicdir() {
  local d; d="$(newdir "$1")"
  mkdir -p "$d/config/sockseek"; echo 'username = x' > "$d/config/sockseek/sockseek.conf"
  printf '%s' "$d"
}

echo
echo "== music: not set up =="
reset; d="$(newdir music-none)"; rm -rf "$T/share/Music"; inst "$d"
check "dry run creates config/sockseek" has "install -d -m 0750 -o 100000 -g 100000 .*/config/sockseek\$"
check "dry run creates Music on the share without owner or mode" has "mkdir -p $T/share/Music\$"
check "dry run installs walkman.py" has 'install -m 0644 .*/music/walkman\.py .*/music/walkman\.py'
check "dry run installs the Dockerfile" has 'install -m 0644 .*/music/Dockerfile .*/music/Dockerfile'
check "dry run installs music-sync executable" has 'install -m 0755 .*/music/music-sync .*/music-sync$'
check "dry run installs both systemd units" has "install -m 0644 .*media-music\.timer $T/units/media-music\.timer"
check "dry run reloads systemd" has 'systemctl daemon-reload'
check "without sockseek.conf nothing is built" nothas 'build walkman sockseek'
check "without sockseek.conf the timer is not enabled" nothas 'enable --now media-music\.timer'
check "the missing conf is named" has 'no .*sockseek\.conf'
check "the timer is disabled when music is not set up" has 'systemctl disable --now media-music\.timer'
check "gluetun-music is still started: the arr apps need it" has 'up -d .*gluetun-music'
reset; d="$(newdir music-emptykey)"; : > "$d/secrets/wireguard_music_private_key"
mkdir -p "$d/config/sockseek"; echo x > "$d/config/sockseek/sockseek.conf"; inst "$d"
check "an empty key counts as missing" has 'no .*wireguard_music_private_key'
check "an empty key leaves gluetun-music out of the start list" nothas 'up -d .*gluetun-music'
check "an empty key leaves the timer off" nothas 'enable --now media-music\.timer'

echo
echo "== music: set up =="
reset; d="$(musicdir music-ready)"; rm -rf "$T/units"; inst "$d"
check "dry run exits 0" test "$rc" -eq 0
check "the compose file is also validated with the music profile" grep -q -- '--profile music config -q' "$LOG"
check "dry run builds walkman and sockseek with the music profile" has 'profile music build walkman sockseek'
check "dry run no longer starts gluetun-music through the music profile" nothas 'profile music up -d gluetun-music'
check "dry run starts gluetun-music with the main services" has 'up -d .*gluetun-music prowlarr radarr sonarr flaresolverr$'
check "dry run enables the timer" has 'systemctl enable --now media-music\.timer'
check "dry run does not disable the timer" nothas 'systemctl disable'
main_start_plain() { grep -E 'up -d .*flaresolverr$' "$out" | grep -vqE 'sockseek|walkman'; }
check "the main start line does not include the one-shot music services" main_start_plain
check "dry run touches no unit" test ! -e "$T/units/media-music.timer"
reset; d="$(musicdir music-apply)"
inst "$d" --apply --no-tailscale-serve
check "--apply succeeds with music set up" test "$rc" -eq 0
check "--apply installed walkman.py" test -f "$d/music/walkman.py"
check "--apply installed music-sync as 0755" test "$(stat -c %a "$d/music-sync")" = 755
check "--apply installed the units" test -f "$T/units/media-music.service" -a -f "$T/units/media-music.timer"
check "--apply reloaded systemd" grep -q '^systemctl daemon-reload' "$LOG"
check "--apply enabled the timer" grep -q '^systemctl enable --now media-music.timer' "$LOG"
check "verify waits for gluetun-music" grep -q 'docker inspect -f .* gluetun-music' "$LOG"
check "verify reports the gluetun-music exit address" has 'gluetun-music .*exits via the VPN'
check "--apply kept sockseek.conf" test "$(cat "$d/config/sockseek/sockseek.conf")" = 'username = x'
reset; d="$(musicdir music-sameip)"
FAKE_MUSIC_IP=203.0.113.5 inst "$d" --apply --no-tailscale-serve
check "a music exit address equal to the host's fails" test "$rc" -ne 0
check "the failure names gluetun-music" has 'gluetun-music has no VPN exit address'
reset; d="$(newdir music-apply-none)"
inst "$d" --apply --no-tailscale-serve
check "--apply without sockseek.conf succeeds" test "$rc" -eq 0
check "--apply without sockseek.conf disables the timer" grep -q '^systemctl disable --now media-music.timer' "$LOG"
check "--apply without sockseek.conf still checks the gluetun-music exit address" has 'gluetun-music .*exits via the VPN'

echo
echo "== MEDIA_DIR must match the installed .env =="
reset; d="$(newdir mismatch)"
sed -i "s#^MEDIA_DIR=.*#MEDIA_DIR=/somewhere/else#" "$d/.env"
inst "$d"
check "a different MEDIA_DIR in an existing .env fails" test "$rc" -ne 0
check "the failure names MEDIA_DIR and both values" has "MEDIA_DIR is '$d' but .*says '/somewhere/else'"
check "nothing else runs after the failure" nothas '^directories'
reset; d="$(newdir nounset)"; sed -i '/^MEDIA_DIR=/d' "$d/.env"; inst "$d"
check "an existing .env without a MEDIA_DIR line fails" test "$rc" -ne 0

echo
echo "== --apply against fakes =="
reset; d="$(newdir apply)"
FAKE_WEBUI_REFUSALS=3 inst "$d" --apply --no-tailscale-serve
check "--apply succeeds when the WebUI refuses at first and tailscale serve off fails" test "$rc" -eq 0
check "the compose file was installed" test -f "$d/compose.yaml"
conf="$d/config/qbittorrent/qBittorrent/qBittorrent.conf"
printf '%s\n' '[Preferences]' 'WebUI\Port=8081' 'WebUI\LocalHostAuth=false' > "$T/expected.conf"
check "qBittorrent.conf was seeded with exactly the three lines" cmp -s "$conf" "$T/expected.conf"
check "qBittorrent.conf is mode 0640" test "$(stat -c %a "$conf")" = 640
check "the WebUI poll retried past three refusals" test "$(cat "$T/state/webui" 2>/dev/null || echo 0)" -ge 4
check "a failing tailscale serve off is reported, not fatal" has 'ignored: command failed'
echo custom > "$conf"
reset; inst "$d" --apply
check "a second --apply leaves an existing qBittorrent.conf alone" test "$(cat "$conf")" = custom
check "a second --apply succeeds" test "$rc" -eq 0

reset; d="$(newdir noip)"
FAKE_HOST_IP_EMPTY=1 inst "$d" --apply
check "an unknown host address fails the VPN check" test "$rc" -ne 0
check "the failure says the host's IPv4 address is unknown" has "cannot determine the host's public IPv4"
reset; d="$(newdir sameip)"
FAKE_VPN_IP=203.0.113.5 inst "$d" --apply
check "an exit address equal to the host's fails" test "$rc" -ne 0
reset; d="$(newdir spaces)"
FAKE_VPN_IP='203.0.113.5  ' inst "$d" --apply
check "addresses are compared trimmed" test "$rc" -ne 0

echo
printf '%d passed, %d failed\n' "$PASS" "$FAIL"
(( FAIL == 0 ))
