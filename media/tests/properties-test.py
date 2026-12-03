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

  * every service rotates its logs, Plex included. PR #49 exempted Plex from the
    memory-cap check with a `continue` that also skipped its log check in
    tests/compose-test.sh, so a Plex without log rotation passes that test.
  * the set of services without a memory cap is exactly the documented
    exceptions (PR #49), and an old installed .env that sets none of the
    *_MEM_LIMIT variables still gets every cap (PR #44: "the same default in
    compose so an existing installed .env keeps working").
  * every *_MEM_LIMIT variable compose reads is in .env.example and in the
    settings table, with the same default, and none is left over for a service
    that no longer has a cap (PR #49 removed PLEX_MEM_LIMIT).
  * no two things bind the same host port, and the qBittorrent WebUI port never
    collides with a port gluetun's own servers use inside the shared namespace
    (PR #20: 8000 is gluetun's control server; PR #44: cloudflared metrics on the host network).
  * a host-network service listens on loopback only (PR #44: cloudflared's
    metrics were bound to 0.0.0.0:20241 on the host).
  * every host path compose mounts from MEDIA_DIR is created by install.sh, so
    Docker never creates it root-owned; every secret file compose reads is
    named in install.sh and in docs/secrets.md.
  * every container is named like its service (install.sh and the docs address
    them by container name) and restarts unless stopped.
  * every image follows :latest exactly when the nightly updater is not told to
    skip the media project (PR #30).
"""
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest

MOD = pathlib.Path(os.environ.get("MEDIA_DIR_UNDER_TEST", pathlib.Path(__file__).resolve().parents[1])).resolve()
REPO = pathlib.Path(__file__).resolve().parents[2]
COMPOSE = pathlib.Path(os.environ.get("MEDIA_COMPOSE_FILE", MOD / "compose.yaml")).resolve()
ENV_EXAMPLE = pathlib.Path(os.environ.get("MEDIA_ENV_EXAMPLE", MOD / ".env.example")).resolve()

# Services that are documented as having no memory cap, and where.
DOCUMENTED_UNCAPPED = {"plex"}
# Ports gluetun's own servers can use inside the namespace qbittorrent shares
# (control server, HTTP proxy, Shadowsocks, health server, DNS), whether or
# not they are enabled today.
GLUETUN_PORTS = {8000: "control server", 8888: "HTTP proxy", 8388: "Shadowsocks", 9999: "health server", 53: "DNS"}
# Plex's own listener on the host network; compose.yaml cannot show it.
PLEX_PORT = 32400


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
        for f in ("plex-tunnel.env", "wireguard_private_key"):
            (pathlib.Path(scratch) / "secrets" / f).write_text("")
        env = read_env(ENV_EXAMPLE)
        env["MEDIA_DIR"] = scratch
        for k in drop:
            env.pop(k, None)
        env.update(env_overrides or {})
        envfile = pathlib.Path(scratch) / ".env"
        envfile.write_text("".join(f"{k}={v}\n" for k, v in env.items()))
        p = subprocess.run(
            ["docker", "compose", "--project-directory", scratch, "-f", str(COMPOSE), "--env-file", str(envfile),
             "config", "--format", "json"], capture_output=True, text=True, timeout=120)
        if p.returncode:
            raise AssertionError(f"docker compose config failed: {p.stderr}")
        return json.loads(p.stdout), scratch


CFG, SCRATCH = render()
SERVICES = CFG["services"]
ENV = read_env(ENV_EXAMPLE)
COMPOSE_TEXT = COMPOSE.read_text()
INSTALL = (MOD / "install.sh").read_text()


def doc_text():
    return {f.name: f.read_text() for f in sorted([*(MOD / "docs").glob("*.md"), MOD / "README.md"])}


class Logs(unittest.TestCase):
    def test_every_service_rotates_its_logs(self):
        bad = []
        for name, svc in sorted(SERVICES.items()):
            log = svc.get("logging") or {}
            opts = log.get("options") or {}
            if not (log.get("driver") == "json-file" and opts.get("max-size") and opts.get("max-file")):
                bad.append((name, log))
        self.assertEqual(bad, [], "services without size-capped json-file logs")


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
        m = (SERVICES["plex-tunnel"].get("environment") or {}).get("TUNNEL_METRICS", "0.0.0.0:20241")
        host, port = m.rsplit(":", 1)
        out.append((host, int(port), "plex-tunnel metrics"))
        out.append(("0.0.0.0", PLEX_PORT, "plex"))
        return out

    def test_no_two_listeners_share_a_host_port(self):
        binds = self.host_binds()
        ports = [p for _, p, _ in binds]
        dup = sorted({p for p in ports if ports.count(p) > 1})
        self.assertEqual(dup, [], f"host port bound twice: {[b for b in binds if b[1] in dup]}")

    def test_webui_port_does_not_collide_with_a_gluetun_port(self):
        webui = int(ENV["QBT_WEBUI_PORT"])
        self.assertNotIn(webui, GLUETUN_PORTS, f"QBT_WEBUI_PORT {webui} is gluetun's {GLUETUN_PORTS.get(webui)}")
        self.assertEqual(int(SERVICES["qbittorrent"]["environment"]["WEBUI_PORT"]), webui)

    def test_host_network_services_listen_on_loopback_only(self):
        listen = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d{1,3}){3}):\d+\b")
        bad = []
        for name, svc in SERVICES.items():
            if svc.get("network_mode") != "host":
                continue
            for k, v in (svc.get("environment") or {}).items():
                for addr in listen.findall(str(v)):
                    if not addr.startswith("127."):
                        bad.append((name, k, v))
            for p in svc.get("ports", []):
                bad.append((name, "ports", p))  # a host-network service has no use for published ports
        self.assertEqual(bad, [])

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
        for m in re.finditer(r"for d in ([^;]+); do", INSTALL):
            created |= set(m.group(1).split())
        self.assertTrue(created, "could not find the directory loop in install.sh")
        under = []
        for name, svc in SERVICES.items():
            for v in svc.get("volumes", []):
                src = v.get("source", "")
                if v.get("type") == "bind" and src.startswith(SCRATCH + "/"):
                    under.append((name, src[len(SCRATCH) + 1:]))
        self.assertTrue(under)
        missing = [(n, rel) for n, rel in under if rel not in created and not rel.startswith("secrets")]
        self.assertEqual(missing, [], "compose bind-mounts MEDIA_DIR paths install.sh never creates (Docker would create them as root)")

    def test_every_secret_file_is_installed_checked_and_documented(self):
        # `compose config` inlines env_file contents, so env_file paths come from the source text
        files = set(re.findall(r"\$\{MEDIA_DIR\}/secrets/([A-Za-z0-9._-]+)", COMPOSE_TEXT))
        for sec in CFG.get("secrets", {}).values():
            files.add(pathlib.PurePosixPath(sec["file"]).name)
        self.assertEqual(files, {"plex-tunnel.env", "wireguard_private_key"})
        secrets_doc = (MOD / "docs" / "secrets.md").read_text()
        for f in files:
            self.assertIn(f'"$SECRETS/{f}"', INSTALL, f"install.sh never checks {f}")
            self.assertIn(f"`{f}`", secrets_doc, f"docs/secrets.md does not describe {f}")
            self.assertIn(f, (MOD / "docs" / "setup.md").read_text() + (MOD / "README.md").read_text())


class Services(unittest.TestCase):
    def test_container_names_restart_and_privileges(self):
        for name, svc in SERVICES.items():
            self.assertEqual(svc.get("container_name"), name, "install.sh and the docs address containers by service name")
            self.assertEqual(svc.get("restart"), "unless-stopped", name)
            self.assertFalse(svc.get("privileged"), name)
            for v in svc.get("volumes", []):
                self.assertNotIn("docker.sock", v.get("source", ""), name)
        caps = {n: s.get("cap_add") for n, s in SERVICES.items() if s.get("cap_add")}
        self.assertEqual(caps, {"gluetun": ["NET_ADMIN"]})

    def test_service_names_used_by_install_sh_exist(self):
        for m in re.finditer(r"SERVICES(?:\+=|=)\(([^)]*)\)", INSTALL):
            for s in m.group(1).split():
                self.assertIn(s, SERVICES)

    def test_images_follow_latest_exactly_when_the_nightly_updater_covers_media(self):
        """PR #30: media follows :latest and is not in docker_update_skip_projects. Either both or neither."""
        skip = []
        for f in sorted((REPO / "ansible" / "inventory").rglob("*.yml")):
            text = f.read_text()
            for m in re.finditer(r"^docker_update_skip_projects:\s*(\[[^\]]*\]|\n(?:\s+-\s*\S+\n?)+)", text, re.M):
                skip += re.findall(r"[\w.-]+", re.sub(r"^docker_update_skip_projects:", "", m.group(0)))
        images = {n: s["image"] for n, s in SERVICES.items()}
        latest = all(i.endswith(":latest") for i in images.values())
        covered = "media" not in skip
        self.assertEqual(latest, covered,
                         f"images {images} but docker_update_skip_projects={skip}: pinned images must be skipped, :latest ones must not")


if __name__ == "__main__":
    unittest.main(verbosity=2)
