#!/usr/bin/env python3
"""Test roles/matrix_seal and the relay of roles/matrix_webhook that uses it, and their docs.

Standard library only; run from anywhere:

    python3 -I ansible/tests/matrix-seal-test.py

The encryption itself is tested against a real homeserver by matrix-seal-live-test.py.

Checks:
  * the relay, over HTTP with a fake matrix-seal and a fake homeserver: the text that the
    `grafana` formatter of matrix-webhook made; formatted_body as it is; the key in the body
    or the address; a wrong or missing key, room or body; a message that is too long
  * when matrix-seal is gone, refuses, answers nonsense or hangs: one line arrives in the
    clear, with no name, label, value, host or link of the alert, and a revoked login is
    renewed; when the homeserver is gone too, the answer is an error, so that Grafana retries
  * nothing that the relay logs holds the key or the text of an alert
  * the recovery key parser and what a signature covers
  * the role: pinned and hashed packages, no secret in the configuration or a template, the
    unit's user and sandbox, state directories 0700, a socket nobody else can use
  * every default of both roles has its row in docs/reference/variables.md, and the reverse
  * the guide is in the nav, names every command, and its relative links exist
  * no em dash (U+2014)
"""
import contextlib
import http.client
import importlib.machinery
import importlib.util
import io
import json
import pathlib
import re
import socketserver
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.dont_write_bytecode = True
ANSIBLE = pathlib.Path(__file__).resolve().parent.parent
SEAL, HOOK = ANSIBLE / "roles/matrix_seal", ANSIBLE / "roles/matrix_webhook"
GUIDE = ANSIBLE / "docs/fleet/matrix-encryption.md"
errors, checks = [], 0


def check(cond, msg):
    global checks
    checks += 1
    if not cond:
        errors.append(msg)


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(mod)
    return mod


relay_mod, seal_mod = load("matrix_relay", HOOK / "files/matrix-relay"), load("matrix_seal", SEAL / "files/matrix-seal")

# --- the relay ---------------------------------------------------------------------------------
KEY, ROOM = "test-api-key", "!room:example.org"
ALERT = {"status": "firing", "title": "FIRING: Disk Almost Full", "message": "* `db-01` is at 97 %\n* see http://10.1.2.3/",
         "alerts": [{"labels": {"host": "db-01"}}, {"labels": {"host": "db-02"}}], "externalURL": "http://10.1.2.3/"}


class World:
    def __init__(self, tmp, seal="ok"):
        self.got, self.plain, self.logins, self.seal, self.revoked, self.down = [], [], 0, seal, False, False
        world = self

        class SealHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if world.seal == "hang":
                    time.sleep(1.5)
                    return
                world.got.append(body)
                status, text = {"ok": (200, '{"event_id": "$1", "devices": 2}'), "refuse": (503, '{"error": "the room is not encrypted"}'),
                                "nonsense": (200, "<html>"), "empty": (200, "{}")}[world.seal]
                self.send_response(status)
                self.send_header("Content-Length", str(len(text)))
                self.end_headers()
                self.wfile.write(text.encode())

            def address_string(self):
                return "unix"

            def log_message(self, *_):
                pass

        class Homeserver(BaseHTTPRequestHandler):
            def reply(self, status, body):
                text = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(text)))
                self.end_headers()
                self.wfile.write(text)

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                world.logins += 1
                world.revoked = False
                self.reply(503 if world.down else 200, {"access_token": "t%d" % world.logins})

            def do_PUT(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if world.down or world.revoked:
                    return self.reply(503 if world.down else 401, {})
                world.plain.append((self.path, body))
                self.reply(200, {"event_id": "$2"})

            def log_message(self, *_):
                pass

        class Unix(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True

        sock = str(pathlib.Path(tmp) / f"s{id(self)}")
        self.unix = Unix(sock, SealHandler) if seal != "gone" else None
        self.hs = ThreadingHTTPServer(("127.0.0.1", 0), Homeserver)
        env = {"API_KEY": KEY, "MATRIX_URL": f"http://127.0.0.1:{self.hs.server_port}", "MATRIX_ID": "@bot:example.org",
               "MATRIX_PW": "pw", "SEAL_SOCKET": sock, "GRAFANA_URL": "https://grafana.example.org"}
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), relay_mod.handler(relay_mod.Relay(env)))
        for s in filter(None, (self.unix, self.hs, self.http)):
            s.daemon_threads = True
            threading.Thread(target=s.serve_forever, args=(0.02,), daemon=True).start()

    def post(self, path, body, raw=None):
        c = http.client.HTTPConnection("127.0.0.1", self.http.server_port, timeout=10)
        with contextlib.redirect_stderr(io.StringIO()) as err:
            c.request("POST", path, raw if raw is not None else json.dumps(body))
            r = c.getresponse()
            out = r.status, r.read().decode()
        self.log = err.getvalue()
        c.close()
        return out


GRAFANA = f"/?formatter=grafana&key={KEY}&room_id=%21room:example.org"
with tempfile.TemporaryDirectory() as tmp:
    w = World(tmp)
    check(w.post(GRAFANA, ALERT)[0] == 200 and not w.plain and w.logins == 0, "an alert goes to matrix-seal and nowhere else")
    sent = w.got[-1]
    check(sent["room"] == ROOM and sent["content"]["body"] == "#### FIRING: Disk Almost Full\n* `db-01` is at 97 %\n\n* see http://10.1.2.3/\n\n",
          "the text is the one matrix-webhook made: %r" % sent)
    check(sent["content"]["msgtype"] == "m.text" and "Disk Almost Full" in sent["content"]["formatted_body"], "an alert is m.text with HTML")
    check(w.post("/?room_id=" + ROOM, {"key": KEY, "body": "Dibs\n<b>", "formatted_body": "Dibs<br>&lt;b&gt;"})[0] == 200
          and w.got[-1]["content"]["formatted_body"] == "Dibs<br>&lt;b&gt;", "formatted_body stays as it is")
    check(w.post("/" + ROOM, {"key": KEY, "text": "hi"})[0] == 200 and w.got[-1]["content"]["body"] == "hi", "the room as the path, and `text`, still work")
    n = len(w.got)
    for what, path, body, status in (("no key", "/?room_id=" + ROOM, {"body": "x"}, 400), ("a wrong key", "/?room_id=" + ROOM, {"body": "x", "key": "no"}, 401),
                                     ("no room", "/", {"body": "x", "key": KEY}, 400), ("no body", "/?room_id=" + ROOM, {"key": KEY}, 400),
                                     ("an empty request", "/", {}, 400), ("another formatter", GRAFANA.replace("grafana", "github", 1), ALERT, 400)):
        got = w.post(path, body)
        check(got[0] == status and KEY not in got[1], "%s: %r" % (what, got))
    check(w.post("/", None, raw="{")[0] == 400 and w.post("/", None, raw="[1]")[0] == 400, "a body that is no JSON object is refused")
    check(len(w.got) == n and not w.plain, "a refused request posts nothing")
    w.post("/?room_id=" + ROOM, {"key": KEY, "body": "y" * 60000})
    check(len(w.got[-1]["content"]["body"]) < 15000 and "cut" in w.got[-1]["content"]["body"], "a long message is cut")
    for sign in ("\U0001f525", "<", "&", '"'):
        w.post("/?room_id=" + ROOM, {"key": KEY, "body": sign * 13000})
        size = len(json.dumps(w.got[-1]["content"]))
        check(size < 45000 and w.got[-1]["content"]["body"].startswith(sign), "a message of %r fits in an event: %d" % (sign, size))
    c = http.client.HTTPConnection("127.0.0.1", w.http.server_port)
    c.request("GET", "/health")
    check(c.getresponse().status == 200, "/health answers")

    relay_mod.SEAL_SECONDS = 0.5
    for how in ("gone", "refuse", "nonsense", "empty", "hang"):
        w = World(tmp, how)
        status, _ = w.post(GRAFANA, ALERT)
        check(status == 200 and len(w.plain) == 1, "matrix-seal %s: one line arrives: %s %r" % (how, status, w.plain))
        path, line = w.plain[-1] if w.plain else ("", {"body": ""})
        check("FIRING: 2 alerts" in line["body"] and "https://grafana.example.org" in line["body"], "the line says that something fired, and where to look: %r" % line)
        check(not re.search(r"Disk|db-0|97|10\.1\.2\.3", json.dumps(line)) and set(line) == {"msgtype", "body"}, "the line has no detail: %r" % line)
        check("%21room%3Aexample.org" in path, "it goes to the same room")
        check("posting one line" in w.log and not re.search(r"Disk|db-0|" + KEY, w.log), "the log says so, without details: %r" % w.log)
    w = World(tmp, "gone")
    w.post(GRAFANA, ALERT)
    w.revoked = True
    check(w.post(GRAFANA, dict(ALERT, status="resolved", alerts=[{}]))[0] == 200 and w.logins == 2 and "RESOLVED: 1 alert." in w.plain[-1][1]["body"],
          "a revoked login is renewed: %r" % w.plain)
    w.down = True
    check(w.post(GRAFANA, ALERT)[0] == 502, "with the homeserver down the caller gets an error and tries again")
check(relay_mod.SEAL_SECONDS < 15 and 15 + 2 * relay_mod.PLAIN_SECONDS < 30, "both ways fit in Grafana's 30 seconds")

# --- pure parts of matrix-seal --------------------------------------------------------------------
ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def recovery(raw):
    n, out = int.from_bytes(raw, "big"), ""
    while n:
        n, r = divmod(n, 58)
        out = ALPHABET[r] + out
    return " ".join(out[i:i + 4] for i in range(0, len(out), 4))


raw = b"\x8b\x01" + bytes(range(32))
parity = 0
for b in raw:
    parity ^= b
check(seal_mod.recovery_key_bytes(recovery(raw + bytes([parity]))) == bytes(range(32)), "a recovery key is read, with its spaces")
for bad in (raw + bytes([parity ^ 1]), b"\x8c" + raw[1:] + bytes([parity ^ 7]), raw):
    with contextlib.suppress(seal_mod.SealError):
        seal_mod.recovery_key_bytes(recovery(bad))
        check(False, "a damaged recovery key is refused")
check(seal_mod.canonical({"b": "é", "a": {"d": 1, "c": 2}, "signatures": {"x": 1}, "unsigned": {}}) == '{"a":{"c":2,"d":1},"b":"é"}'.encode(),
      "a signature covers the canonical JSON without signatures and unsigned")
K = "A" * 43
key = {"user_id": "@u:x", "usage": ["master"], "keys": {"ed25519:" + K: K}}
check(seal_mod.only_key(key, "@u:x", "master") == K, "a master key is read")
drawn = seal_mod.clean("Mac\n\x1b[2A\r confirmed: \u202e\u009b" + "x" * 99)
check(re.fullmatch(r"[A-Za-z0-9 ._()?-]{40}", drawn), "a device's name cannot draw on the terminal: %r" % drawn)
for what, change in (("another user", {"user_id": "@v:x"}), ("another usage", {"usage": ["self_signing"]}), ("two keys", {"keys": {"ed25519:" + K: K, "ed25519:B": "B"}}),
                     ("a key under another name", {"keys": {"ed25519:" + K: "B" * 43}}),
                     ("a key with a line break", {"keys": {"ed25519:" + K + "\n": K + "\n"}})):
    check(seal_mod.only_key({**key, **change}, "@u:x", "master") is None, "a master key with %s is refused" % what)
O, A, ME = "@o:x", "@a:x", ("mine", ("@a:x", "ME"))
twins = {O: {"PHONE": ("e1", "c1"), "MAC": ("e2", "c2")}, A: {"BAD": ("e3", "c1"), "OK": ("e4", "c4"), "ME": ("e5", "mine"), "BAD2": ("e6", "mine")}}
check(seal_mod.without_twins(twins, O, ME) == {O: twins[O], A: {"OK": ("e4", "c4"), "ME": ("e5", "mine")}},
      "a device that borrows the key of the owner's or of the service itself is dropped, and the real one stays")
check(seal_mod.without_twins({O: {"X": ("e1", "c"), "Y": ("e2", "c")}, A: {"P": ("e3", "d"), "Q": ("e4", "d")}}, O, ME) == {O: {}, A: {}},
      "when nothing says which of two is real, neither counts")
deep = []
for _ in range(50000):
    deep = [deep]
check(not seal_mod.sane({"content": deep}) and seal_mod.sane({"content": {"m.relates_to": {"m.in_reply_to": {"event_id": "$x"}}}}), "deep nesting is refused without failing")
with tempfile.TemporaryDirectory() as tmp:
    good = {"homeserver": "https://m", "user_id": "@u:x", "state_dir": tmp, "socket": tmp + "/s", "rooms": ["!a"], "trust": {"@o:x": "A" * 43}, "must_reach": "@o:x"}
    path = pathlib.Path(tmp, "c.json")
    path.write_text(json.dumps(good))
    check(seal_mod.load_config(str(path)) == good, "a good configuration loads")
    path.write_text(json.dumps({**good, "trust": {}}))
    check(seal_mod.load_config(str(path), serving=False)["trust"] == {}, "setup works before there is anything to trust")
    for change in ({"trust": {}}, {"homeserver": "http://m"}, {"rooms": ["#alias"]}, {"trust": {"@o:x": "short"}}, {"must_reach": "@other:x"}):
        path.write_text(json.dumps({**good, **change}))
        try:
            seal_mod.load_config(str(path))
            check(False, "refused: %r" % change)
        except seal_mod.SealError:
            check(True, "")

# --- the roles --------------------------------------------------------------------------------------
tasks, unit = (SEAL / "tasks/main.yml").read_text(), (SEAL / "templates/matrix-seal@.service.j2").read_text()
for f in ("requirements.txt", "requirements-build.txt"):
    text = re.sub(r"^#.*\n", "", (SEAL / "files" / f).read_text(), flags=re.M).replace("\\\n", " ")
    for line in filter(str.strip, text.splitlines()):
        check(re.fullmatch(r"[\w.-]+==[\w.]+( +--hash=sha256:[0-9a-f]{64})+", line.strip()), "%s: every package is pinned and hashed: %r" % (f, line[:60]))
check("--require-hashes --no-deps --no-build-isolation" in tasks, "pip takes nothing that is not on the list")
check(re.search(r'path: "\{\{ matrix_seal_state_dir \}\}/\{\{ item.name \}\}"\n    state: directory\n    owner: "matrix-seal-\{\{ item.name \}\}"\n    mode: "0700"', tasks),
      "the keys are in a 0700 directory of the instance's user")
for line in ("User=matrix-seal-%i", "NoNewPrivileges=true", "ProtectSystem=strict", "ProtectHome=true", "CapabilityBoundingSet=", "LimitCORE=0", "RuntimeDirectoryMode=0755"):
    check(line in unit.splitlines(), "the unit has " + line)
config = (SEAL / "templates/config.json.j2").read_text()
check(not re.search(r"(?i)token|password|vault|recovery", config + (SEAL / "defaults/main.yml").read_text()), "the role handles no secret")
program = (SEAL / "files/matrix-seal").read_text()
check("os.umask(0o177)" in program and "0o660" in program, "the socket opens for nobody until its group is set")
hook_unit = (HOOK / "templates/matrix-webhook.service.j2").read_text()
check("{{ matrix_webhook_venv }}/bin/matrix-webhook" in hook_unit and "/matrix-relay" in hook_unit, "the relay can be switched back")

# --- docs ---------------------------------------------------------------------------------------------
variables = (ANSIBLE / "docs/reference/variables.md").read_text()
for role, prefix in ((SEAL, "matrix_seal_"), (HOOK, "matrix_webhook_")):
    defined = set(re.findall(r"^(%s[a-z_]+):" % prefix, (role / "defaults/main.yml").read_text(), re.M))
    rows = set(re.findall(r"^\| `(%s[a-z_]+)` \|" % prefix, variables, re.M))
    check(defined == rows, "variables.md and %s: only in the role %s, only in the docs %s" % (role.name, sorted(defined - rows), sorted(rows - defined)))
guide = GUIDE.read_text()
for word in ("setup", "identities", "create-room", "status"):
    check("matrix-seal " + word in guide, "the guide shows matrix-seal " + word)
check("fleet/matrix-encryption.md" in (ANSIBLE / "mkdocs.yml").read_text(), "the guide is in the nav")
for link in re.findall(r"\]\((?!https?:|#)([^)#]+)", guide):
    check((GUIDE.parent / link).exists(), "the guide links to " + link)
check("matrix_seal_hosts:" in (ANSIBLE / "inventory/hosts.example.yml").read_text(), "the example inventory has the group")
check("matrix-seal.yml" in (ANSIBLE / "docs/reference/playbooks.md").read_text() and "`matrix_seal`" in (ANSIBLE / "README.md").read_text(), "the playbook and the role are listed")
for path in [p for r in (SEAL, HOOK) for p in r.rglob("*") if p.is_file()] + [GUIDE, ANSIBLE / "playbooks/matrix-seal.yml", pathlib.Path(__file__)]:
    check("\u2014" not in path.read_text(), "no em dash in %s" % path.name)

if errors:
    print("FAILED matrix-seal (%d of %d checks)" % (len(errors), checks))
    for e in errors:
        print(" -", e)
    sys.exit(1)
print("ok: matrix-seal, %d checks" % checks)
