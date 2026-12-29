#!/usr/bin/env python3
"""Test roles/lease_history: what the collector takes from the logs, the database it fills, and the role itself.

    python3 -I ansible/tests/lease-history-test.py

Needs jinja2 and pyyaml (both come with ansible-core). The database checks need Docker (a throwaway
postgres:16-alpine on 127.0.0.1) and the pure-python pg8000; without either they are SKIPPED and the output says
so. LEASE_HISTORY_TEST_PYLIB=<dir> names a directory that has pg8000.
"""
import contextlib
import datetime
import http.server
import importlib.util
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse

import jinja2
import yaml

sys.dont_write_bytecode = True
ANSIBLE = pathlib.Path(__file__).resolve().parent.parent
ROLE = ANSIBLE / "roles/lease_history"
if os.environ.get("LEASE_HISTORY_TEST_PYLIB"):
    sys.path.insert(0, os.environ["LEASE_HISTORY_TEST_PYLIB"])
spec = importlib.util.spec_from_file_location("lease_history", ROLE / "files/lease-history.py")
lh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lh)

FAILED = []


def check(what, good):
    print(("  ok    " if good else "  FAIL  ") + what)
    if not good:
        FAILED.append(what)


def line(**facts):
    return "gpu-lease " + json.dumps(facts)


NOW = int(time.time())
PERSON = {"id": 2, "name": "ann@example.com", "plan": "beta", "admin": 0, "approved": 1, "disabled": 0, "vouched_by": 1, "asked_at": NOW - 9000}
LEASE = {"id": 5, "person": 2, "kind": "vm", "state": "ended", "booked_at": NOW - 8000, "starts": NOW - 7200, "began": NOW - 7140,
         "ends": NOW - 3600, "ended_at": NOW - 3590, "why": ""}

print("what is read")
check("a person", lh.portal_record(1.5, line(event="row", table="person", row=PERSON))[0] == "person")
check("a lease", lh.portal_record(1.5, line(event="row", table="lease", row=LEASE))[1][:4] == (5, 2, "vm", "ended"))
check("a booking that has not begun", lh.portal_record(1, line(event="row", table="lease", row={**LEASE, "began": None, "ended_at": None}))[1][6] is None)
check("an SSH login", lh.host_record(1, "login 1798270000 u7 fd7a:115c::9") == ("ssh_login", (1798270000.0, 7, "fd7a:115c::9")))
for name, text in (
        ("a request line that a stranger wrote", '127.0.0.1 GET /gpu-lease {"event": "sign_in", "person": 1} 404'),
        ("half a line", 'gpu-lease {"event": "row", "table": "per'), ("another event", line(event="mail", what="given up")),
        ("a person without a name", line(event="row", table="person", row={"id": 2})),
        ("a number that is text", line(event="sign_in", person="2; DROP TABLE x")),
        ("a time that makes no sense", line(event="row", table="lease", row={**LEASE, "starts": 5})),
        ("another table", line(event="row", table="users", row=PERSON)), ("a list", "gpu-lease [1]")):
    check("not " + name, lh.portal_record(1, text) is None)
check("the use of a lease", lh.host_record(1, "usage u7 1798270000 58 91 97 22000 210 12 9000 4100 6200 80")
      == ("usage", (7, 1798270000.0, 58, 91, 97, 22000, 210, 12, 9000, 4100, 6200, 80)))
for text in ("usage u7 1798270000 58 91 97", "usage u7 1798270000 58 91 97 22000 210 12 9000 4100 6200 80 1", "usage root 1798270000 1 1 1 1 1 1 1 1 1 1", "login 1798270000 u7 999.1.1.1", "login 1 u7 1.2.3.4", "login 1798270000 root 1.2.3.4", "xlogin 1798270000 u7 1.2.3.4"):
    check("not " + text, lh.host_record(1, text) is None)

print("the role")
defaults = yaml.safe_load((ROLE / "defaults/main.yml").read_text())
check("it is off by default", defaults["lease_history_enabled"] is False)
values = {**defaults, "lease_history_db_address": "db", "lease_history_textfile": "/t/x.prom", "lease_history_writer_password": "WPW",
          "lease_history_reader_password": "RPW", "ansible_managed": ""}
env = jinja2.Environment(undefined=jinja2.StrictUndefined, keep_trailing_newline=True)
env.filters["quote"] = __import__("shlex").quote
env.filters["to_json"] = json.dumps
env.filters["dirname"] = os.path.dirname
env.filters["bool"] = bool
sql = env.from_string((ROLE / "templates/db-provision.sql.j2").read_text()).render(values)
unit = env.from_string((ROLE / "templates/lease-history.service.j2").read_text()).render(values)
source = yaml.safe_load(env.from_string((ROLE / "templates/lease-history-datasource.yml.j2").read_text()).render(values))["datasources"][0]
check("the SQL names no other database's objects", "net_history" not in sql and "SCHEMA net" not in sql)
check("the reader cannot write", "lease_history_reader SET default_transaction_read_only = on" in sql)
check("the unit has no password in it", "WPW" not in unit and "writer.password" in unit)
check("Grafana uses the reader", source["user"] == "lease_history_reader" and source["uid"] == "lease-history")
documented = (ANSIBLE / "docs/reference/variables.md").read_text()
check("nothing goes to Matrix unless asked", defaults["lease_history_matrix_enabled"] is False and "--matrix" not in unit)
posting = env.from_string((ROLE / "templates/lease-history.service.j2").read_text()).render(
    {**values, "lease_history_matrix_enabled": True, "lease_history_matrix_url": "http://127.0.0.1:4785/",
     "lease_history_matrix_env_file": "/etc/default/grafana-monitoring"})
check("then the unit names the relay and the file with the key, not the key",
      "--matrix-url http://127.0.0.1:4785/" in posting and "--matrix-env /etc/default/grafana-monitoring" in posting and "API_KEY" not in posting)
elsewhere = env.from_string((ROLE / "templates/lease-history.service.j2").read_text()).render(
    {**values, "lease_history_matrix_enabled": True, "lease_history_matrix_url": "u", "lease_history_matrix_env_file": "f",
     "lease_history_matrix_room": "!other:example.com"})
check("another room only when one is set", "--matrix-room" not in posting and "--matrix-env f \\\n  --matrix-room !other:example.com\n" in elsewhere)
for name in defaults:
    check(name + " is in variables.md", "| `%s` |" % name in documented)

def matrix(ask, run, folder, logs):
    """The messages to the room, against a fake relay."""
    print("the room")
    got, answer = [], [200]

    class Relay(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            got.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            self.send_response(answer[0])
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass
    relay = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Relay)
    threading.Thread(target=relay.serve_forever, daemon=True).start()
    secrets = pathlib.Path(folder, "grafana-env")
    secrets.write_text('OTHER="no"\nMATRIX_WEBHOOK_API_KEY="SECRETKEY"\nMATRIX_ALERT_ROOM_ID="!room:example.com"\n')
    post = run + ["--matrix-url", "http://127.0.0.1:%d/" % relay.server_port, "--matrix-env", str(secrets)]

    def go(at=None):
        out, err, clock = io.StringIO(), io.StringIO(), lh.time.time
        if at:
            lh.time.time = lambda: at
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = lh.main(post)
        finally:
            lh.time.time = clock
        return code, out.getvalue() + err.getvalue()

    # A fresh start: what earlier runs left is older than the news by now, or removed.
    con = pg8000.dbapi.connect(user="lease_history_writer", password="WPW", host="127.0.0.1", port=int(run[run.index("--db-port") + 1]),
                               database="lease_history")

    def do(query, values=()):
        con.cursor().execute(query, values)
        con.commit()
    do("DELETE FROM lease.action")
    logs["portal"].clear()
    logs["host"].clear()
    lh.PAGE = 5000
    do("INSERT INTO lease.action VALUES (now() - interval '150 minutes', 'ann@example.com', 'asked for help')")  # too old to be news
    now = int(time.time())
    eve = {**PERSON, "id": 3, "name": "eve@example.com", "full_name": "Eve <img src=x>\n@room", "referred_by": 2}
    logs["portal"] += [
        (now - 600, line(event="row", table="person", row={**PERSON, "full_name": "Ann Lee"})),
        (now - 600, line(event="row", table="person", row=eve)),
        (now - 600, line(event="row", table="person", row={**PERSON, "id": 1, "name": "owner", "admin": 1})),
        (now - 600, line(event="row", table="lease", row={**LEASE, "id": 7, "state": "ended", "began": now - 4000, "starts": now - 4000,
                                                          "ends": now - 300, "ended_at": now - 400})),
        (now - 600, line(event="row", table="lease", row={**LEASE, "id": 8, "person": 1}))]
    logs["host"].append((now - 401, "usage u2 %d 118 60 75 22000 200 12 9000 4100 6200 80" % (now - 4000)))
    said = [(500, "new@example.com", "asked for access"),
            (490, "ann@example.com", "booked the VM for 1 h, extra time (lease 7)"), (480, "ann@example.com", "lease 7 started"),
            (470, "ann@example.com", "set an SSH key"), (460, "owner", "approved eve@example.com, owner vouches"),
            (450, "owner", "booked the VM for 1 h (lease 8)"), (440, "owner", "lease 8 started"),
            (420, "ann@example.com", "ended lease 7"), (400, "ann@example.com", "lease 7 ended, the card is back"),
            (390, "owner", "turned off access for eve@example.com after misuse"),
            (380, "eve@example.com", "lease 9 ended: no card")]
    logs["portal"] += [(now - ago, line(event="lease", who=who, what=what)) for ago, who, what in said]

    answer[0] = 500
    code, out = go()
    check("a relay that is down does not fail the run", code == 0 and "matrix success=0 error=HTTPError 500" in out and "run success=1" in out)
    check("and neither key nor room is printed", "SECRETKEY" not in out and "room" not in out)
    check("the records are kept all the same", ask("SELECT count(*) FROM lease.action") == [[len(said) + 1]])
    answer[0] = 200
    got.clear()
    code, out = go()
    check("the next run posts it, in one message", code == 0 and len(got) == 1 and "lines=6" in out)
    path, sent = got[0] if got else ("", {"body": "", "formatted_body": "", "key": ""})
    print("    " + sent["body"].replace("\n", "\n    "))
    check("to the alert room, the key in the body and not in the address",
          sent["key"] == "SECRETKEY" and "room_id=%21room%3Aexample.com" in path and "SECRETKEY" not in path)
    lh.post("http://127.0.0.1:%d/" % relay.server_port, str(secrets), "x", "!other:example.com")
    check("or to the room it is given", "room_id=%21other%3Aexample.com" in got[-1][0] and got[-1][1]["key"] == "SECRETKEY")
    starts = lh.clock(now - 4000)
    check("saying what happened", sent["body"].split("\n") == [
        "Dibs",
        "new@example.com asked for access",
        "Ann Lee (ann@example.com) booked the VM for 1 h, extra time, from %s (lease 7)" % starts,
        "Ann Lee (ann@example.com): lease 7 started",
        "Ann Lee (ann@example.com): lease 7 ended after 1.0 h, GPU busy 75%",
        "Access turned off for Eve <img src=x> @\u200broom (eve@example.com) after misuse",
        "Eve <img src=x> @\u200broom (eve@example.com): lease 9 could not start: no card"])
    check("what people typed stays text", "<img" not in sent["formatted_body"] and "&lt;img src=x&gt;" in sent["formatted_body"]
          and "@room" not in sent["body"] and sent["formatted_body"].count("<br>") == sent["body"].count("\n"))
    got.clear()
    check("and only once", go()[0] == 0 and not got)
    check("who sent somebody is kept", ask("SELECT full_name, referred_by FROM lease.person WHERE id=3") == [[eve["full_name"], 2]])
    logs["portal"].append((now - 100, line(event="row", table="person", row={**PERSON, "plan": "friend"})))
    check("a line without the new fields keeps them", go()[0] == 0 and ask(
        "SELECT plan, full_name FROM lease.person WHERE id=2") == [["friend", "Ann Lee"]])
    check("the views show the full name", ask("SELECT name, account, person FROM lease.report WHERE id=7") == [["Ann Lee", "ann@example.com", 2]]
          and ["Ann Lee"] in ask("SELECT name FROM lease.per_person"))
    board = json.loads((ANSIBLE.parent / "monitoring/grafana/dashboards/fleet/gpu-leases.json").read_text())
    rows = {}
    for panel in board["panels"]:
        query = re.sub(r"\$__timeFilter\(([a-z.]+)\)", r"\1 > now() - interval '30 days'", panel["targets"][0]["rawSql"])
        rows[panel["title"]] = ask(query.replace("$owner", "false").replace("$price", "30"))
    check("the dashboard shows names and who referred", any(row[:2] == [eve["full_name"], "Ann Lee"] for row in rows["Everybody"])
          and any(row[1] == "Ann Lee" for row in rows["What happened"]))

    # Monday 09:00 in India, in the week after the one with the leases.
    india = datetime.datetime.fromtimestamp(now, lh.INDIA)
    monday = (india - datetime.timedelta(days=india.weekday())).replace(hour=9, minute=1, second=0, microsecond=0)
    monday = int((monday + datetime.timedelta(days=7)).timestamp())
    got.clear()
    check("no summary before 09:00", go(monday - 120)[0] == 0 and not got)
    check("a summary on Monday", go(monday)[0] == 0 and len(got) == 1)
    text = got[0][1]["body"] if got else ""
    print("    " + text.replace("\n", "\n    "))
    check("with people, leases, hours, GPU busy and the top users", all(part in text for part in (
        "Week of ", "People: 1 (", "Leases: ", "Hours: ", "GPU busy: 75% (", "Most hours: Ann Lee ")))
    check("once a week", go(monday + 300)[0] == 0 and len(got) == 1)
    check("none without a lease in both weeks", go(monday + 21 * 86400)[0] == 0 and len(got) == 1)
    con.close()
    relay.shutdown()
    relay.server_close()


print("the database")
try:
    import pg8000.dbapi  # noqa: F401
    have = shutil.which("docker") and subprocess.run(["docker", "info"], capture_output=True).returncode == 0
except ImportError:
    have = False
if not have:
    print("  SKIPPED: needs docker and pg8000")
else:
    name = "lease-history-test-%d" % os.getpid()
    subprocess.run(["docker", "run", "-d", "--rm", "--name", name, "-e", "POSTGRES_USER=jarvis", "-e", "POSTGRES_PASSWORD=x",
                    "-p", "127.0.0.1::5432", "postgres:16-alpine"], check=True, capture_output=True)
    try:
        port = int(subprocess.run(["docker", "port", name, "5432"], check=True, capture_output=True, text=True).stdout.split(":")[-1])
        for _ in range(60):
            if subprocess.run(["docker", "exec", name, "psql", "-h", "127.0.0.1", "-U", "jarvis", "-d", "postgres", "-c", "select 1"],
                              capture_output=True).returncode == 0:
                break
            time.sleep(.5)

        def provision():
            return subprocess.run(["docker", "exec", "-i", name, "psql", "-U", "jarvis", "-d", "postgres", "-v", "ON_ERROR_STOP=1", "-X", "-f", "-"],
                                  input=sql, capture_output=True, text=True)
        first, again = provision(), provision()
        check("the setup runs", first.returncode == 0 and "lease_history: created database" in first.stdout)
        check("and again without a change", again.returncode == 0 and "created" not in again.stdout)

        logs = {"portal": [], "host": []}

        class Loki(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                ask = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).items()}
                lines = sorted(logs["host" if ask["query"].startswith("{h") else "portal"])
                found = [[str(int(at * 1e9)), text] for at, text in lines if int(ask["start"]) <= int(at * 1e9) < int(ask["end"])]
                body = json.dumps({"data": {"result": [{"stream": {}, "values": found[:int(ask["limit"])]}]}}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Loki)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        with tempfile.TemporaryDirectory() as folder:
            for who in ("writer", "reader"):
                pathlib.Path(folder, who).write_text({"writer": "WPW", "reader": "RPW"}[who] + "\n")
            base = ["--loki", "http://127.0.0.1:%d" % server.server_port, "--portal", "{p}", "--host", "{h}", "--db-host", "127.0.0.1",
                    "--db-port", str(port), "--db-name", "lease_history"]
            run = base + ["--db-user", "lease_history_writer", "--password-file", folder + "/writer", "--textfile", folder + "/x.prom"]

            def ask(query, user="reader"):
                con = pg8000.dbapi.connect(user="lease_history_" + user, password={"writer": "WPW", "reader": "RPW"}[user], host="127.0.0.1",
                                           port=port, database="lease_history")
                try:
                    cur = con.cursor()
                    cur.execute(query)
                    return [list(r) for r in cur.fetchall()]
                finally:
                    con.close()
            logs["portal"] += [
                (NOW - 9000, line(event="row", table="person", row={**PERSON, "id": 1, "name": "owner", "admin": 1, "vouched_by": None, "asked_at": None})),
                (NOW - 9000, line(event="row", table="person", row={**PERSON, "approved": 0})), (NOW - 8900, line(event="row", table="person", row=PERSON)),
                (NOW - 8000, line(event="row", table="lease", row={**LEASE, "state": "booked", "began": None, "ended_at": None})),
                (NOW - 7990, line(event="lease", who="ann@example.com", what="booked the VM for 1 h (lease 5)")),
                (NOW - 7980, line(event="lease", who="owner", what="approved ann@example.com")),
                (NOW - 3580, line(event="row", table="lease", row=LEASE)), (NOW - 7000, line(event="sign_in", person=2)),
                (NOW - 100, line(event="row", table="lease", row={**LEASE, "id": 6, "person": 1})),
                (NOW - 50, '127.0.0.1 GET /gpu-lease {"event": "sign_in", "person": 1} 404')]
            logs["host"].append((NOW - 3590, "login %d u2 100.64.0.9" % (NOW - 7100)))
            logs["host"].append((NOW - 3589, "usage u2 %d 118 60 75 22000 200 12 9000 4100 6200 80" % (NOW - 7139)))
            check("a run works", lh.main(run) == 0)
            check("and says so to monitoring", 0 <= int(pathlib.Path(folder, "x.prom").read_text().split()[-1]) - NOW < 300)
            check("the newest record of a person counts", ask("SELECT approved, plan FROM lease.person WHERE id=2") == [[True, "beta"]])
            check("the newest record of a lease counts", ask("SELECT state, began IS NOT NULL FROM lease.lease WHERE id=5") == [["ended", True]])
            before = ask("SELECT (SELECT count(*) FROM lease.action), (SELECT count(*) FROM lease.sign_in), (SELECT count(*) FROM lease.ssh_login)")
            check("actions, sign-ins and logins are there", before == [[2, 1, 1]])
            check("totals leave the admin out", ask("SELECT people, leases, hours, percent_ended_on_time FROM lease.totals")[0][:2] == [1, 1])
            hours = ask("SELECT leases, hours, usual_wait_seconds FROM lease.per_week")[0]
            check("a week adds up", (hours[0], float(hours[1]), int(hours[2])) == (1, 1.0, 60))
            check("the list of people has the login", ask("SELECT name, ssh_logins, leases FROM lease.per_person") == [["ann@example.com", 1, 1]])
            check("a lease has its use", ask("SELECT name, gpu_busy_percent, gpu_memory_mib FROM lease.report WHERE id=5") == [["ann@example.com", 75, 22000]])
            check("and one without has none", ask("SELECT gpu_busy_percent FROM lease.report WHERE id=6") == [[None]])
            board = json.loads((ANSIBLE.parent / "monitoring/grafana/dashboards/fleet/gpu-leases.json").read_text())
            got = {}
            for panel in board["panels"]:
                query = re.sub(r"\$__timeFilter\(([a-z.]+)\)", r"\1 > now() - interval '30 days'", panel["targets"][0]["rawSql"])
                got[panel["title"]] = ask(query.replace("$owner", "false").replace("$price", "30"))
            check("every panel of the dashboard gets an answer", len(got) == len(board["panels"]) and all(got.values()) or print(got))
            check("the dashboard adds up", (got["People"][0][0], got["Leases"][0][0], *(round(float(got[t][0][0]), 1) for t in (
                "Hours used", "GPU busy", "Worth at the price per hour"))) == (1, 1, 1.0, 75.0, 29.5) and got["Everybody"][0][0] == "ann@example.com")
            check("a second run changes nothing", lh.main(run) == 0 and before == ask(
                "SELECT (SELECT count(*) FROM lease.action), (SELECT count(*) FROM lease.sign_in), (SELECT count(*) FROM lease.ssh_login)"))
            lh.PAGE = 3
            check("many lines come in parts", lh.main(run) == 0 and before[0][0] == ask("SELECT count(*) FROM lease.action")[0][0])
            try:
                ask("DELETE FROM lease.person RETURNING id")
                check("the reader cannot delete", False)
            except Exception:
                check("the reader cannot delete", True)
            con = pg8000.dbapi.connect(user="lease_history_writer", password="WPW", host="127.0.0.1", port=port, database="lease_history")
            for days, who, number in ((31, "stranger@example.com", 9), (29, "stranger@example.com", 9), (31, "ann@example.com", 2)):
                con.cursor().execute("INSERT INTO lease.action VALUES (to_timestamp(%s), %s, 'asked')", (NOW - days * 86400, who))
                con.cursor().execute("INSERT INTO lease.sign_in VALUES (to_timestamp(%s), %s)", (NOW - days * 86400, number))
            con.commit()
            con.close()
            check("somebody who was never let in goes after 30 days, others stay", lh.main(run) == 0 and ask(
                "SELECT who, count(*) FROM lease.action WHERE what='asked' GROUP BY who ORDER BY who") == [["ann@example.com", 1], ["stranger@example.com", 1]]
                and ask("SELECT count(*) FROM lease.sign_in WHERE at < now() - interval '20 days'") == [[2]])
            check("forgetting somebody", lh.main(run + ["--forget", "2"]) == 0 and ask(
                "SELECT (SELECT count(*) FROM lease.person WHERE id=2), (SELECT count(*) FROM lease.lease WHERE person=2), (SELECT count(*) FROM lease.action WHERE who<>'stranger@example.com'), "
                "(SELECT count(*) FROM lease.ssh_login) + (SELECT count(*) FROM lease.usage)") == [[0, 0, 0, 0]])
            matrix(ask, run, folder, logs)
            server.shutdown()
            server.server_close()
            check("without Loki the run fails", lh.main(run) == 1)
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)

print("%d failed" % len(FAILED))
sys.exit(1 if FAILED else 0)
