"""install.sh keeps an installed unit's bind and engine and probes every bound address.

Run:  python tests/test_install.py
Exit 0 = all pass. Needs bash and sed; uses a temp HOME, a fake systemctl, a fake curl and a fake
sleep (the probe loop retries 20 times, one second apart, so a real sleep makes a failing probe take 20 s).
"""
import os
import pathlib
import stat
import subprocess
import tempfile

HERE = pathlib.Path(__file__).resolve().parent.parent
FAILS = []


def check(cond, label):
    print(("  [ ok ] " if cond else "  [FAIL] ") + label)
    if not cond:
        FAILS.append(label)


def run(home, env_extra, curl_ok_for=None, script=HERE / "install.sh"):
    bindir = home / "bin"
    bindir.mkdir(exist_ok=True)
    (bindir / "systemctl").write_text(
        '#!/bin/sh\ncase "$*" in *status*) echo "the unit log"; exit "${FAKE_STATUS_RC:-0}";; esac\nexit 0\n')
    # Fake sleep: records the call and returns at once, so the retry loop costs no wall time.
    (bindir / "sleep").write_text("#!/bin/sh\necho \"$*\" >> \"$HOME/sleeps.log\"\nexit 0\n")
    # Fake curl: answers 200 for the status URL unless the host is not in curl_ok_for.
    ok = curl_ok_for if curl_ok_for is not None else ["*"]
    (bindir / "curl").write_text(
        "#!/bin/sh\nfor a; do u=\"$a\"; done\n"
        "echo \"$u\" >> \"$HOME/probes.log\"\n"
        "case \"$*\" in *'%{http_code}'*) "
        + "".join(f"case \"$u\" in *{h}*) printf 200; exit 0;; esac; " for h in ok)
        + "printf 000; exit 0;; esac\necho '{}'\n")
    for f in bindir.iterdir():
        f.chmod(f.stat().st_mode | stat.S_IEXEC)
    py = bindir / "py"
    py.write_text("#!/bin/sh\nexit 0\n")
    py.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MODEL_PROXY_", "MODEL_QUEUE_", "XDG_"))}
    env.update(HOME=str(home), PATH=f"{bindir}:{os.environ['PATH']}",
               MODEL_QUEUE_PYTHON=str(py), MODEL_QUEUE_INSTALL_DIR=str(home / "inst"))
    env.update(env_extra)
    return subprocess.run(["bash", str(script)], env=env, capture_output=True,
                          text=True, timeout=60)


def unit_text(home):
    return (home / ".config/systemd/user/hermes-model-queue.service").read_text()


def seed_unit(home, host, port):
    d = home / ".config/systemd/user"
    d.mkdir(parents=True)
    (d / "hermes-model-queue.service").write_text(
        f"[Service]\nEnvironment=MODEL_PROXY_UPSTREAM=http://x:1\n"
        f"Environment=MODEL_PROXY_HOST={host}\nEnvironment=MODEL_PROXY_PORT={port}\n")


with tempfile.TemporaryDirectory() as t:
    home = pathlib.Path(t)
    r = run(home, {})
    check(r.returncode == 0, "fresh install succeeds")
    u = unit_text(home)
    check("MODEL_PROXY_HOST=127.0.0.1\n" in u and "MODEL_PROXY_PORT=8099\n" in u,
          "fresh install defaults to 127.0.0.1:8099")

with tempfile.TemporaryDirectory() as t:
    home = pathlib.Path(t)
    seed_unit(home, "127.0.0.1,100.88.214.113", "8123")
    r = run(home, {})
    u = unit_text(home)
    check(r.returncode == 0, "re-run over an existing unit succeeds")
    check("MODEL_PROXY_HOST=127.0.0.1,100.88.214.113\n" in u, "re-run keeps the installed bind list")
    check("MODEL_PROXY_PORT=8123\n" in u, "re-run keeps the installed port")
    check("127.0.0.1,100.88.214.113 port 8123" in r.stdout, "ok line prints the effective bind list and port")
    probes = (home / "probes.log").read_text()
    check("100.88.214.113:8123" in probes and "127.0.0.1:8123" in probes,
          "every bound address is probed")

with tempfile.TemporaryDirectory() as t:
    home = pathlib.Path(t)
    seed_unit(home, "127.0.0.1,100.88.214.113", "8123")
    r = run(home, {"MODEL_PROXY_HOST": "10.0.0.5", "MODEL_PROXY_PORT": "9000"})
    u = unit_text(home)
    check("MODEL_PROXY_HOST=10.0.0.5\n" in u and "MODEL_PROXY_PORT=9000\n" in u,
          "explicit environment values override the installed unit")

with tempfile.TemporaryDirectory() as t:
    home = pathlib.Path(t)
    seed_unit(home, "127.0.0.1,100.88.214.113", "8099")
    # `systemctl status` exits 3 for a unit that is not running, as it is after a failed start.
    r = run(home, {"FAKE_STATUS_RC": "3"}, curl_ok_for=["127.0.0.1"])
    check("the unit log" in r.stderr, "the unit's status is shown")
    check(r.returncode == 1 and "100.88.214.113" in r.stderr,
          "a bound address that does not answer fails the install and is named")
    sleeps = (home / "sleeps.log").read_text().split()
    check(sleeps == ["1"] * 20 and "after 20s" in r.stderr,
          "a failing probe retries 20 times, one second apart, then gives up (sleeps are faked)")

# Engine choice. The fake binary is only copied and named in the unit, never run.
with tempfile.TemporaryDirectory() as t:
    home = pathlib.Path(t)
    built = home / "built"
    built.write_text("#!/bin/sh\nexit 0\n# v1\n")
    built.chmod(0o755)
    inst = home / "inst"
    rust_line = f"ExecStart={inst}/model-queue\n"
    no_python = {"MODEL_QUEUE_PYTHON": "/nonexistent/python"}

    r = run(home, {})
    check(f"ExecStart={home}/bin/py {inst}/proxy.py\n" in unit_text(home)
          and "python engine" in r.stdout, "a fresh install uses the python engine")

    r = run(home, {"MODEL_QUEUE_ENGINE": "rust", "MODEL_QUEUE_BINARY": str(built), **no_python})
    check(r.returncode == 0 and "rust engine" in r.stdout,
          f"rust engine installs without python ({r.stderr.strip()})")
    check(rust_line in unit_text(home) and "__" not in unit_text(home), "the unit runs the binary")
    check((inst / "model-queue").read_text() == built.read_text()
          and os.access(inst / "model-queue", os.X_OK), "the binary is copied, executable")
    check("MODEL_PROXY_PORT=8099\n" in unit_text(home), "the unit keeps its settings")

    built.write_text("#!/bin/sh\nexit 0\n# v2\n")
    r = run(home, {"MODEL_QUEUE_BINARY": str(built), **no_python})
    check(r.returncode == 0 and rust_line in unit_text(home)
          and (inst / "model-queue").read_text() == built.read_text(),
          "a re-run keeps the rust engine and updates the binary")

    before = unit_text(home)
    r = run(home, {"MODEL_QUEUE_BINARY": str(home / "missing")})
    check(r.returncode == 1 and "gateway/build.sh" in r.stderr and unit_text(home) == before,
          "a missing binary fails the install and leaves the unit alone")

    r = run(home, {"MODEL_QUEUE_ENGINE": "go"})
    check(r.returncode == 2 and unit_text(home) == before, "an unknown engine is refused")

    r = run(home, {"MODEL_QUEUE_ENGINE": "python"})
    check(r.returncode == 0 and f" {inst}/proxy.py\n" in unit_text(home)
          and "/model-queue\n" not in unit_text(home), "MODEL_QUEUE_ENGINE=python switches back")
    r = run(home, {})
    check(f" {inst}/proxy.py\n" in unit_text(home), "and the next re-run stays on python")

def copy_checkout(where):
    """The files install.sh reads, without a built binary."""
    (where / "systemd").mkdir(parents=True)
    for name in ("install.sh", "proxy.py", "__init__.py", "plugin.yaml",
                 "systemd/hermes-model-queue.service"):
        (where / name).write_bytes((HERE / name).read_bytes())


# A plain re-run from a checkout that was never built keeps the installed binary.
with tempfile.TemporaryDirectory() as t:
    home = pathlib.Path(t)
    inst = home / "inst"
    built = home / "built"
    built.write_text("#!/bin/sh\nexit 0\n")
    built.chmod(0o755)
    run(home, {"MODEL_QUEUE_ENGINE": "rust", "MODEL_QUEUE_BINARY": str(built)})
    checkout = home / "checkout"
    copy_checkout(checkout)
    r = run(home, {}, script=checkout / "install.sh")
    check(r.returncode == 0 and f"ExecStart={inst}/model-queue\n" in unit_text(home)
          and f"keeping the installed binary {inst}/model-queue" in r.stdout,
          f"a re-run without a build keeps the installed binary and says so ({r.stderr.strip()})")
    check((inst / "model-queue").read_text() == built.read_text(), "which stays as it was")
    r = run(home, {"MODEL_QUEUE_ENGINE": "rust"}, script=checkout / "install.sh")
    check(r.returncode == 1 and "gateway/build.sh" in r.stderr,
          "asking for the rust engine without a build still fails")

# The upstream follows the installed unit, like host and port.
with tempfile.TemporaryDirectory() as t:
    home = pathlib.Path(t)
    custom = "http://gpu.example:9000/a&b|c%2Fd"
    # systemd reads "%%" as "%"; a re-run must not double it again
    line = f"Environment=MODEL_PROXY_UPSTREAM={custom.replace('%', '%%')}\n"
    built = home / "built"
    built.write_text("#!/bin/sh\nexit 0\n")
    built.chmod(0o755)
    run(home, {"MODEL_PROXY_UPSTREAM": custom})
    check(line in unit_text(home), "an explicit upstream is written to the unit")
    for engine in ("rust", "python"):
        run(home, {"MODEL_QUEUE_ENGINE": engine, "MODEL_QUEUE_BINARY": str(built)})
        check(line in unit_text(home), f"switching to {engine} keeps the installed upstream")
    run(home, {})
    check(line in unit_text(home), "a plain re-run keeps it")
    run(home, {"MODEL_PROXY_UPSTREAM": "http://other:1"})
    check("MODEL_PROXY_UPSTREAM=http://other:1\n" in unit_text(home), "the variable still wins")

# A checkout that is itself the install directory re-runs with the binary it installed.
with tempfile.TemporaryDirectory() as t:
    home = pathlib.Path(t)
    inst = home / "inst"
    (inst / "systemd").mkdir(parents=True)
    for name in ("install.sh", "systemd/hermes-model-queue.service"):
        (inst / name).write_text((HERE / name).read_text())
    (inst / "model-queue").write_text("#!/bin/sh\nexit 0\n")
    (inst / "model-queue").chmod(0o755)
    r = run(home, {"MODEL_QUEUE_ENGINE": "rust"}, script=inst / "install.sh")
    check(r.returncode == 0 and f"ExecStart={inst}/model-queue\n" in unit_text(home),
          f"re-run inside the install directory keeps its binary ({r.stderr.strip()})")

print()
if FAILS:
    print(f"{len(FAILS)} FAILED")
    raise SystemExit(1)
print("all install tests passed")
