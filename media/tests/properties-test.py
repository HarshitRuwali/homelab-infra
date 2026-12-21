#!/usr/bin/env python3
"""Exhaustive property checks for the media module's configuration.

The input space is finite (every compose service, every volume, every setting,
every secret, every doc), so each property is checked over all of it, which is a
proof for the files as they stand. Standard library only; needs docker with the
Compose plugin (it renders compose.yaml, starts nothing) and python3.

    python3 -I media/tests/properties-test.py        # or ./tests/run.sh

MEDIA_COMPOSE_FILE and MEDIA_ENV_EXAMPLE point the test at another compose
file or .env.example (used to run it against the code before a fix);
MEDIA_DIR_UNDER_TEST points it at another copy of the module for the docs.

Properties, and the change each one guards:

  * log rotation (every service, Plex included) is asserted by
    tests/compose-test.sh; PR #49's `continue` for Plex used to skip it there
    and is fixed, so this file does not repeat it.
  * the set of services without a memory cap is exactly the documented
    exceptions (PR #49), and an old installed .env that sets none of the
    *_MEM_LIMIT variables still gets every cap (PR #44: "the same default in
    compose so an existing installed .env keeps working").
  * every *_MEM_LIMIT variable compose reads is in .env.example and in the
    settings table, with the same default, and none is left over for a service
    that no longer has a cap (PR #49 removed PLEX_MEM_LIMIT).
  * no two things bind the same host port, and no app that shares a gluetun
    namespace (the qBittorrent WebUI, the arr WebUIs, FlareSolverr) listens on a
    port that gluetun's own servers use there
    (PR #20: 8000 is gluetun's control server; PR #44: cloudflared metrics on the host network).
  * a host-network service listens on loopback only, whether the address comes
    from its environment, its command or its entrypoint (PR #44: cloudflared's
    metrics were bound to 0.0.0.0:20241 on the host); a `--metrics` flag must
    be 127.0.0.1:<port>.
  * every host path compose mounts from MEDIA_DIR is created by install.sh, so
    Docker never creates it root-owned; every secret file compose reads is
    named in install.sh and in docs/secrets.md, lives exactly at
    MEDIA_DIR/secrets/<name>, and any bind of that folder is one file, read-only.
  * install.sh starts every compose service outside a profile (the union of its
    SERVICES assignments), and music-sync runs every service of the music profile.
  * every long-running container is named like its service (install.sh and the
    docs address them by container name) and restarts unless stopped; the
    one-shot profile services have neither.
  * every pulled image follows a rolling tag (:latest, or gluetun's :v3 release
    line) exactly when the nightly updater is not told to skip the media project
    (PR #30). Images built here (`build:`) are not pulled. The skip list is read, with PyYAML, from the
    role default and every inventory file; a file that names the variable but
    yields no list fails the test instead of counting as "not skipped".
"""
import json
import os
import pathlib
import re
import subprocess
import sys
import shlex
import tempfile
import unittest

try:
    import yaml
except ImportError:  # the updater coupling fails closed without it
    yaml = None

MOD = pathlib.Path(os.environ.get("MEDIA_DIR_UNDER_TEST", pathlib.Path(__file__).resolve().parents[1])).resolve()
REPO = pathlib.Path(__file__).resolve().parents[2]
COMPOSE = pathlib.Path(os.environ.get("MEDIA_COMPOSE_FILE", MOD / "compose.yaml")).resolve()
ENV_EXAMPLE = pathlib.Path(os.environ.get("MEDIA_ENV_EXAMPLE", MOD / ".env.example")).resolve()

# Services that are documented as having no memory cap, and where.
DOCUMENTED_UNCAPPED = {"plex"}
# Ports gluetun's own servers can use inside a namespace it owns
# (control server, HTTP proxy, Shadowsocks, health server, DNS), whether or
# not they are enabled today.
GLUETUN_PORTS = {8000: "control server", 8888: "HTTP proxy", 8388: "Shadowsocks", 9999: "health server", 53: "DNS"}
# Plex's own listener on the host network; compose.yaml cannot show it.
PLEX_PORT = 32400
# FlareSolverr's listener inside gluetun-music's namespace; it publishes nothing.
FLARESOLVERR_PORT = 8191
SECRET_FILES = {"plex-tunnel.env", "wireguard_private_key", "wireguard_music_private_key", "gluetun_control_auth.toml"}
# PLEX_HOST_ADDRESS is per host and has no default, so renders supply one.
PLEX_TEST_ADDRESS = "100.64.0.10"
# Environment settings through which gluetun picks the address of a server of its own.
GLUETUN_LISTEN_SETTINGS = ("HTTP_CONTROL_SERVER_ADDRESS", "HTTPPROXY_LISTENING_ADDRESS",
                           "SHADOWSOCKS_LISTENING_ADDRESS", "HEALTH_SERVER_ADDRESS")


def read_env(path):
    out = {}
    for line in pathlib.Path(path).read_text().splitlines():
        m = re.match(r"^([A-Z][A-Z0-9_]*)=(.*)$", line)
        if m:
            out[m.group(1)] = m.group(2)
    return out


def render(env_overrides=None, drop=()):
    """`docker compose config --format json` against a scratch MEDIA_DIR with empty secrets."""
    with tempfile.TemporaryDirectory(prefix="media-prop-") as scratch:
        (pathlib.Path(scratch) / "secrets").mkdir()
        for f in SECRET_FILES:
            (pathlib.Path(scratch) / "secrets" / f).write_text("")
        env = read_env(ENV_EXAMPLE)
        env["MEDIA_DIR"] = scratch
        env["PLEX_HOST_ADDRESS"] = PLEX_TEST_ADDRESS
        for k in drop:
            env.pop(k, None)
        env.update(env_overrides or {})
        envfile = pathlib.Path(scratch) / ".env"
        envfile.write_text("".join(f"{k}={v}\n" for k, v in env.items()))
        p = subprocess.run(
            ["docker", "compose", "--project-directory", scratch, "-f", str(COMPOSE), "--env-file", str(envfile),
             "--profile", "*", "config", "--format", "json"], capture_output=True, text=True, timeout=120)
        if p.returncode:
            raise AssertionError(f"docker compose config failed: {p.stderr}")
        return json.loads(p.stdout), scratch


try:
    CFG, SCRATCH = render()
    RENDER_ERROR = None
except (AssertionError, OSError, subprocess.SubprocessError, ValueError) as exc:
    CFG, SCRATCH, RENDER_ERROR = {"services": {}}, "", exc
SERVICES = CFG["services"]
# Services behind a profile are one-shot jobs that `up -d` leaves alone.
ONE_SHOT = {n for n, s in SERVICES.items() if s.get("profiles")}
ENV = read_env(ENV_EXAMPLE)
COMPOSE_TEXT = COMPOSE.read_text()
INSTALL = (MOD / "install.sh").read_text()


def setUpModule():
    if RENDER_ERROR is not None:
        raise AssertionError(f"compose.yaml does not render: {RENDER_ERROR}")


def argv_of(value):
    """A compose command/entrypoint as a token list (it is a list or one string)."""
    if value is None:
        return []
    return shlex.split(value) if isinstance(value, str) else [str(v) for v in value]


def cloudflared_metrics(svc):
    """The address cloudflared will serve metrics on: the --metrics flag beats TUNNEL_METRICS beats its default."""
    argv = argv_of(svc.get("entrypoint")) + argv_of(svc.get("command"))
    for i, tok in enumerate(argv):
        if tok == "--metrics" and i + 1 < len(argv):
            return argv[i + 1]
        if tok.startswith("--metrics="):
            return tok.split("=", 1)[1]
    return (svc.get("environment") or {}).get("TUNNEL_METRICS", "0.0.0.0:20241")


def log_size_bytes(text):
    m = re.fullmatch(r"(\d+)([kmg]?)b?", str(text).strip().lower())
    return int(m.group(1)) * {"": 1, "k": 1 << 10, "m": 1 << 20, "g": 1 << 30}[m.group(2)] if m else None


def updater_skip_projects():
    """Every project named in docker_update_skip_projects anywhere the updater reads it: the role default and the inventory.

    The union over files, so a project skipped on any host counts as skipped.
    Fails closed: a file that names the variable but yields no list is an error.
    """
    self_files = [REPO / "ansible" / "roles" / "docker_updates" / "defaults" / "main.yml"]
    self_files += sorted((REPO / "ansible" / "inventory").rglob("*.yml"))
    skip, parsed = [], 0

    def walk(node):
        nonlocal parsed
        if isinstance(node, dict):
            for k, v in node.items():
                if k == "docker_update_skip_projects":
                    parsed += 1
                    if not isinstance(v, list):
                        raise AssertionError(f"docker_update_skip_projects is not a list: {v!r}")
                    skip.extend(str(x) for x in v)
                else:
                    walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    for f in self_files:
        text = f.read_text()
        # a mention outside a comment is a use
        mentions = [ln for ln in text.splitlines() if "docker_update_skip_projects" in ln.split("#", 1)[0]]
        if not mentions:
            continue
        if yaml is None:
            raise AssertionError(f"cannot parse {f}: PyYAML is needed to read docker_update_skip_projects")
        before = parsed
        walk(yaml.safe_load(text))
        if parsed == before:
            raise AssertionError(f"cannot parse docker_update_skip_projects out of {f}")
    return skip


def doc_text():
    return {f.name: f.read_text() for f in sorted([*(MOD / "docs").glob("*.md"), MOD / "README.md"])}


class MemoryCaps(unittest.TestCase):
    def test_uncapped_services_are_exactly_the_documented_exceptions(self):
        uncapped = {n for n, s in SERVICES.items() if not s.get("mem_limit") or str(s["mem_limit"]) in ("0", "0b")}
        self.assertEqual(uncapped, DOCUMENTED_UNCAPPED)
        ops = (MOD / "docs" / "operations.md").read_text()
        for name in DOCUMENTED_UNCAPPED:
            self.assertRegex(ops, rf"(?i)({name}[^.]*uncapped|{name}[^.]*no (memory )?cap)",
                             f"docs/operations.md must say {name} has no memory cap")

    def test_an_old_installed_env_still_gets_every_cap(self):
        """The installed .env is never overwritten, so one written before a *_MEM_LIMIT existed must still work."""
        limit_vars = [k for k in ENV if k.endswith("_MEM_LIMIT")]
        self.assertTrue(limit_vars)
        cfg, _ = render(drop=limit_vars + ["PLEX_TUNNEL_METRICS_PORT"])
        for name, svc in cfg["services"].items():
            if name in DOCUMENTED_UNCAPPED:
                continue
            self.assertTrue(svc.get("mem_limit"), f"{name} loses its cap without the *_MEM_LIMIT settings")
        # and the defaults compose carries are the ones .env.example documents
        with_env = {n: s.get("mem_limit") for n, s in SERVICES.items()}
        without = {n: s.get("mem_limit") for n, s in cfg["services"].items()}
        self.assertEqual(with_env, without, "compose default differs from .env.example")
        metrics = cfg["services"]["plex-tunnel"]["environment"]["TUNNEL_METRICS"]
        self.assertEqual(metrics, f"127.0.0.1:{ENV['PLEX_TUNNEL_METRICS_PORT']}")

    def test_every_limit_variable_is_defined_documented_and_used(self):
        used = set(re.findall(r"\$\{([A-Z0-9_]+_MEM_LIMIT)", COMPOSE_TEXT))
        in_env = {k for k in ENV if k.endswith("_MEM_LIMIT")}
        self.assertEqual(used, in_env, "compose.yaml and .env.example disagree on the *_MEM_LIMIT settings")
        setup = (MOD / "docs" / "setup.md").read_text()
        documented = set(re.findall(r"`([A-Z0-9_]+_MEM_LIMIT)`", setup))
        self.assertEqual(used, documented, "compose.yaml and docs/setup.md disagree on the *_MEM_LIMIT settings")
        for var in used:
            self.assertRegex(setup, rf"`{var}` \| `{re.escape(ENV[var])}`", f"docs/setup.md default for {var} differs from .env.example")
        # nothing anywhere names a limit variable that compose does not read
        stale = {}
        for fname, text in doc_text().items():
            for var in re.findall(r"\b([A-Z0-9_]+_MEM_LIMIT)\b", text):
                if var not in used:
                    stale.setdefault(fname, set()).add(var)
        self.assertEqual(stale, {}, "docs name *_MEM_LIMIT settings compose does not read")


class Ports(unittest.TestCase):
    def host_binds(self):
        """(address, port, who) for everything that listens on the host's network namespace."""
        out = []
        for name, svc in SERVICES.items():
            for p in svc.get("ports", []):
                out.append((p.get("host_ip") or "0.0.0.0", int(p["published"]), name))
        # cloudflared's default, when TUNNEL_METRICS is not set, is 0.0.0.0:20241
        m = cloudflared_metrics(SERVICES["plex-tunnel"])
        host, port = m.rsplit(":", 1)
        host = host or "0.0.0.0"
        out.append((host, int(port), "plex-tunnel metrics"))
        out.append(("0.0.0.0", PLEX_PORT, "plex"))
        return out

    def test_no_two_listeners_share_a_host_port(self):
        binds = self.host_binds()
        ports = [p for _, p, _ in binds]
        dup = sorted({p for p in ports if ports.count(p) > 1})
        self.assertEqual(dup, [], f"host port bound twice: {[b for b in binds if b[1] in dup]}")

    def gluetun_ports(self, owner):
        """Ports gluetun's servers can use: the defaults, plus whatever its environment configures."""
        ports = dict(GLUETUN_PORTS)
        env = SERVICES[owner].get("environment") or {}
        for key in GLUETUN_LISTEN_SETTINGS:
            m = re.search(r":(\d+)$", str(env.get(key, "")))
            if m:
                ports[int(m.group(1))] = key
        return ports

    def test_apps_in_a_gluetun_namespace_do_not_collide_with_a_gluetun_port(self):
        webui = int(ENV["QBT_WEBUI_PORT"])
        self.assertEqual(int(SERVICES["qbittorrent"]["environment"]["WEBUI_PORT"]), webui)
        music = [int(p["target"]) for p in SERVICES["gluetun-music"].get("ports", [])] + [FLARESOLVERR_PORT]
        self.assertEqual(len(music), len(set(music)), f"two apps in gluetun-music's namespace share a port: {music}")
        for owner, listeners in (("gluetun", [webui]), ("gluetun-music", music)):
            ports = self.gluetun_ports(owner)
            for port in listeners:
                self.assertNotIn(port, ports, f"port {port} in {owner}'s namespace is gluetun's {ports.get(port)}")

    def test_host_network_services_listen_on_loopback_only(self):
        """Environment values, command and entrypoint are all scanned; a --metrics flag must be loopback."""
        wildcard = re.compile(r"(?<![\w.])(?:(\d{1,3}(?:\.\d{1,3}){3})|\[([0-9a-f:]*)\])?:(\d+)\b", re.I)
        bad = []
        for name, svc in SERVICES.items():
            if svc.get("network_mode") != "host":
                continue
            texts = [(f"environment.{k}", str(v)) for k, v in (svc.get("environment") or {}).items()]
            texts += [(f"{key}[{i}]", tok) for key in ("command", "entrypoint") for i, tok in enumerate(argv_of(svc.get(key)))]
            for where, text in texts:
                for m in wildcard.finditer(text):
                    host = m.group(1) or m.group(2) or ""  # "" is a bare ":port", which is every address
                    if host not in ("127.0.0.1", "::1"):
                        bad.append((name, where, text))
            for p in svc.get("ports", []):
                bad.append((name, "ports", p))  # a host-network service has no use for published ports
        self.assertEqual(bad, [])
        metrics = cloudflared_metrics(SERVICES["plex-tunnel"])
        self.assertRegex(metrics, r"^127\.0\.0\.1:\d+$", "cloudflared metrics must be 127.0.0.1:<port>")

    def test_nothing_on_the_host_network_listens_beyond_loopback_except_plex(self):
        """PR #44: with no TUNNEL_METRICS cloudflared listens on 0.0.0.0:20241 of the host."""
        non_loopback = [b for b in self.host_binds() if not b[0].startswith("127.")]
        self.assertEqual(non_loopback, [("0.0.0.0", PLEX_PORT, "plex")])

    def test_every_published_port_is_loopback(self):
        bad = [(n, p) for n, s in SERVICES.items() for p in s.get("ports", []) if p.get("host_ip") != "127.0.0.1"]
        self.assertEqual(bad, [])


class Mounts(unittest.TestCase):
    def test_every_mounted_host_directory_is_created_by_install_sh(self):
        created = set()
        # only the loop that creates under MEDIA_DIR, not the one for the share
        for m in re.finditer(r'for d in ([^;]+); do\n[^\n]*"\$MEDIA_DIR/\$d"', INSTALL):
            created |= set(m.group(1).split())
        self.assertTrue(created, "could not find the directory loop in install.sh")
        under = []
        for name, svc in SERVICES.items():
            for v in svc.get("volumes", []):
                src = v.get("source", "")
                if v.get("type") == "bind" and src.startswith(SCRATCH + "/") and not src.startswith(SCRATCH + "/secrets/"):
                    under.append((name, src[len(SCRATCH) + 1:]))
        self.assertTrue(under)
        missing = [(n, rel) for n, rel in under if rel not in created]
        self.assertEqual(missing, [], "compose bind-mounts MEDIA_DIR paths install.sh never creates (Docker would create them as root)")

    def test_secrets_come_from_the_secrets_folder_and_are_never_mounted_writable(self):
        # every compose secret is exactly MEDIA_DIR/secrets/<its name>, the root-only folder install.sh keeps
        for key, sec in CFG.get("secrets", {}).items():
            name = {"gluetun_control_auth": "gluetun_control_auth.toml"}.get(key, key)
            self.assertEqual(sec["file"], f"{SCRATCH}/secrets/{name}", f"secret {key} must be read from MEDIA_DIR/secrets/{name}")
        # env_file entries (compose config inlines them, so read the source)
        env_files = []
        for block in re.findall(r"^\s+env_file:\s*\n((?:\s+-\s*\S+.*\n)+)", COMPOSE_TEXT, re.M):
            env_files += [re.sub(r"\s*#.*", "", ln).strip()[1:].strip() for ln in block.splitlines()]
        self.assertTrue(env_files, "no env_file found in compose.yaml")
        for f in env_files:
            self.assertRegex(f, r"^\$\{MEDIA_DIR\}/secrets/[A-Za-z0-9._-]+$", "env_file must come from MEDIA_DIR/secrets")
        # a bind of anything in the secrets folder is one listed file, read-only; never the folder itself
        folder = f"{SCRATCH}/secrets"
        binds = [(n, v) for n, s in SERVICES.items() for v in s.get("volumes", [])
                 if v.get("source") == folder or str(v.get("source", "")).startswith(folder + "/")
                 or pathlib.PurePosixPath(str(v.get("source", ""))).name in SECRET_FILES]
        for name, v in binds:
            self.assertEqual(v.get("type"), "bind", (name, v))
            self.assertIn(pathlib.PurePosixPath(v["source"]).name, SECRET_FILES,
                          f"{name} binds {v['source']}: only single secret files may be mounted")
            self.assertTrue(v.get("source", "").startswith(folder + "/"), f"{name} binds a secret from outside MEDIA_DIR/secrets: {v}")
            self.assertTrue((v.get("read_only") is True), f"{name} mounts {v['source']} writable")

    def test_every_secret_file_is_installed_checked_and_documented(self):
        # `compose config` inlines env_file contents, so env_file paths come from the source text
        files = set(re.findall(r"\$\{MEDIA_DIR\}/secrets/([A-Za-z0-9._-]+)", COMPOSE_TEXT))
        for sec in CFG.get("secrets", {}).values():
            files.add(pathlib.PurePosixPath(sec["file"]).name)
        self.assertEqual(files, SECRET_FILES)
        secrets_doc = (MOD / "docs" / "secrets.md").read_text()
        for f in files:
            self.assertIn(f'"$SECRETS/{f}"', INSTALL, f"install.sh never checks {f}")
            self.assertIn(f"`{f}`", secrets_doc, f"docs/secrets.md does not describe {f}")
            self.assertIn(f, (MOD / "docs" / "setup.md").read_text() + (MOD / "README.md").read_text())


class Services(unittest.TestCase):
    def test_container_names_restart_and_privileges(self):
        for name, svc in SERVICES.items():
            if name in ONE_SHOT:  # `compose run --rm` names and removes these itself
                self.assertIsNone(svc.get("container_name"), name)
                self.assertIn(svc.get("restart"), (None, "no"), name)
            else:
                self.assertEqual(svc.get("container_name"), name, "install.sh and the docs address containers by service name")
                self.assertEqual(svc.get("restart"), "unless-stopped", name)
            self.assertFalse(svc.get("privileged"), name)
            for key in ("pid", "ipc", "userns_mode", "uts", "cgroup"):
                self.assertNotEqual(svc.get(key), "host", f"{name} shares the host's {key} namespace")
            for opt in svc.get("security_opt") or []:
                self.assertNotIn("unconfined", str(opt), f"{name} turns off a confinement: {opt}")
            for v in svc.get("volumes", []):
                self.assertNotIn("docker.sock", v.get("source", ""), name)
        caps = {n: s.get("cap_add") for n, s in SERVICES.items() if s.get("cap_add")}
        self.assertEqual(caps, {"gluetun": ["NET_ADMIN"], "gluetun-music": ["NET_ADMIN"]})
        devices = {n: [(d["source"], d["target"]) for d in s["devices"]] for n, s in SERVICES.items() if s.get("devices")}
        tun = [("/dev/net/tun", "/dev/net/tun")]
        self.assertEqual(devices, {"gluetun": tun, "gluetun-music": tun})

    def test_service_names_used_by_install_sh_exist_and_cover_every_service(self):
        started = set()
        for m in re.finditer(r"SERVICES(?:\+=|=)\(([^)]*)\)", INSTALL):
            started |= set(m.group(1).split())
        self.assertEqual(started, set(SERVICES) - ONE_SHOT,
                         "install.sh must start exactly the services compose.yaml defines outside a profile")
        sync = (MOD / "music" / "music-sync").read_text()
        run = set(re.findall(r"compose run --rm -T ([a-z][a-z0-9-]*)", sync))
        self.assertEqual(run, ONE_SHOT, "music-sync must run exactly the profile services")

    def test_images_follow_latest_exactly_when_the_nightly_updater_covers_media(self):
        """PR #30: media follows :latest and is not in docker_update_skip_projects. Either both or neither."""
        skip = updater_skip_projects()
        images = {n: s["image"] for n, s in SERVICES.items() if not s.get("build")}
        rolling = all(i.endswith(":latest") or i == "qmcgaw/gluetun:v3" for i in images.values())
        covered = "media" not in skip
        self.assertEqual(rolling, covered,
                         f"images {images} but docker_update_skip_projects={skip}: pinned images must be skipped, rolling ones must not")


if __name__ == "__main__":
    unittest.main(verbosity=2)
