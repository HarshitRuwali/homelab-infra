#!/usr/bin/env python3
"""lease-history: copy the records of the GPU lease portal from Loki into PostgreSQL.

The portal is reachable from the internet, so it has no password for the database. It
writes each person and each lease to its journal as JSON whenever one changes; Alloy
ships the journal to Loki; this reads it there. Run by lease-history.timer. Safe to
repeat: every record has a key, and an older record never replaces a newer one.

Lines it reads (anything else is ignored):
  portal  gpu-lease {"event": "row", "table": "person"|"lease", "row": {...}}
          gpu-lease {"event": "sign_in", "person": 7}
          gpu-lease {"event": "lease", "who": "...", "what": "..."}     what somebody did
          gpu-lease {"event": "inference", "lease": 3, ...}             one model request
  host    login 1798270000 u7 100.64.0.9                                one SSH login
          usage u7 1798270000 58 91 97 22000 210 12 9000 4100 6200 80   what one lease used, see lease.usage

Tables (schema lease): person, lease, usage, sign_in, ssh_login, action, model_request, meta.
Views: report has every lease with its person and its use; per_week, per_person and totals leave the admins out.

  lease-history.py --forget 7 ...    delete person 7 and everything about them

With --matrix-url and --matrix-env it also posts to a Matrix room through the matrix-webhook relay: at most one
message a run, with what is new of the last 2 hours (a request for access or help, a booking, a start, an end, access
turned off, a start that failed), and on a Monday after 09:00 in India how the last week went. The relay's key and
the room come from Grafana's environment file. What is already in the room stays there after --forget.
"""
import argparse
import datetime
import hashlib
import html
import ipaddress
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

PAGE = 5000            # lines of one Loki answer
OVERLAP = 2 * 3600     # read again on each run: lines can arrive late
STRANGER = 30          # days: then what somebody did who was never let in is deleted. They have no row in lease.person
NEWS = 2 * 3600        # nothing older is posted: a first run or a long outage must not flood the room
MOST_NEWS = 30         # lines of one message, the rest is counted
INDIA = datetime.timezone(datetime.timedelta(hours=5, minutes=30))

DDL = """
CREATE TABLE IF NOT EXISTS lease.meta (key text PRIMARY KEY, value text NOT NULL);
CREATE TABLE IF NOT EXISTS lease.person (
  id integer PRIMARY KEY, name text NOT NULL, plan text, admin boolean NOT NULL, approved boolean NOT NULL,
  disabled boolean NOT NULL, vouched_by integer, asked_at timestamptz, first_seen timestamptz NOT NULL, seen timestamptz NOT NULL);
CREATE TABLE IF NOT EXISTS lease.lease (
  id integer PRIMARY KEY, person integer NOT NULL, kind text NOT NULL, state text NOT NULL, booked_at timestamptz,
  starts timestamptz NOT NULL, began timestamptz, ends timestamptz NOT NULL, ended_at timestamptz, why text, seen timestamptz NOT NULL);
CREATE TABLE IF NOT EXISTS lease.sign_in (at timestamptz, person integer, PRIMARY KEY (at, person));
CREATE TABLE IF NOT EXISTS lease.ssh_login (at timestamptz, person integer, address inet, PRIMARY KEY (at, person, address));
CREATE TABLE IF NOT EXISTS lease.action (at timestamptz, who text, what text, PRIMARY KEY (at, who, what));
CREATE TABLE IF NOT EXISTS lease.model_request (
  at timestamptz, lease integer, path text, status integer, bytes_in bigint, bytes_out bigint, seconds real,
  PRIMARY KEY (at, lease, path));
CREATE TABLE IF NOT EXISTS lease.usage (
  person integer, started timestamptz, samples integer, gpu_percent integer, gpu_busy_percent integer, gpu_memory_mib integer, watt integer,
  cpu_percent integer, memory_mib integer, files_mib integer, in_mib integer, out_mib integer, PRIMARY KEY (person, started));
COMMENT ON TABLE lease.usage IS 'Measured in the leased VM every 30 seconds, noted when a lease ends. Percent and watt are averages, gpu_busy_percent is the share of the time in which the GPU did anything, memory is the peak, files is the home folder at the end';
CREATE INDEX IF NOT EXISTS lease_by_person ON lease.lease (person, starts);
ALTER TABLE lease.person ADD COLUMN IF NOT EXISTS full_name text;
ALTER TABLE lease.person ADD COLUMN IF NOT EXISTS referred_by integer;
COMMENT ON TABLE lease.person IS 'Everybody who ever signed in. name is the address of their Google account, referred_by the person they say sent them';
COMMENT ON TABLE lease.lease IS 'Every lease and booking. began: when the person could log in. ended_at: when it was over';
COMMENT ON TABLE lease.ssh_login IS 'Logins to the leased VM, noted when a lease ends. address is on the tailnet';
COMMENT ON TABLE lease.action IS 'What people and admins did, as the portal words it';
CREATE OR REPLACE VIEW lease.used AS
  SELECT l.*, p.plan, least(coalesce(l.ended_at, now()), l.ends) AS until,
         greatest(0, extract(epoch FROM least(coalesce(l.ended_at, now()), l.ends) - l.began)) / 3600 AS hours
  FROM lease.lease l JOIN lease.person p ON p.id = l.person WHERE l.began IS NOT NULL AND NOT p.admin;
CREATE OR REPLACE VIEW lease.report AS
  SELECT l.id, coalesce(nullif(p.full_name, ''), p.name) AS name, p.plan, p.admin, l.state, l.booked_at, l.starts, l.began, l.ends, l.ended_at, l.why,
         greatest(0, extract(epoch FROM least(coalesce(l.ended_at, now()), l.ends) - l.began)) / 3600 AS hours,
         u.samples, u.gpu_percent, u.gpu_busy_percent, u.gpu_memory_mib, u.watt, u.cpu_percent, u.memory_mib, u.files_mib, u.in_mib, u.out_mib, p.id AS person, p.name AS account
  FROM lease.lease l JOIN lease.person p ON p.id = l.person
  LEFT JOIN LATERAL (SELECT * FROM lease.usage x WHERE x.person = l.person AND x.started >= l.began - interval '15 minutes'
                     AND x.started <= coalesce(l.ended_at, now()) ORDER BY x.started DESC LIMIT 1) u ON l.began IS NOT NULL
  WHERE l.kind = 'vm';
CREATE OR REPLACE VIEW lease.per_week AS
  SELECT date_trunc('week', began AT TIME ZONE 'Asia/Kolkata')::date AS week, count(DISTINCT person) AS people, count(*) AS leases,
         round(sum(hours)::numeric, 1) AS hours,
         round(percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM began - starts))::numeric) AS usual_wait_seconds
  FROM lease.used WHERE kind = 'vm' GROUP BY 1 ORDER BY 1;
CREATE OR REPLACE VIEW lease.per_person AS
  SELECT p.id, coalesce(nullif(p.full_name, ''), p.name) AS name, p.plan, count(u.id) AS leases, round(coalesce(sum(u.hours), 0)::numeric, 1) AS hours, max(u.began) AS last_lease,
         (SELECT max(at) FROM lease.sign_in s WHERE s.person = p.id) AS last_sign_in,
         (SELECT count(*) FROM lease.ssh_login g WHERE g.person = p.id) AS ssh_logins
  FROM lease.person p LEFT JOIN lease.used u ON u.person = p.id WHERE NOT p.admin GROUP BY p.id ORDER BY hours DESC, p.id;
CREATE OR REPLACE VIEW lease.totals AS
  SELECT count(DISTINCT person) AS people, count(*) AS leases, round(coalesce(sum(hours), 0)::numeric, 1) AS hours,
         round(100.0 * count(*) FILTER (WHERE ended_at <= ends + interval '5 minutes')
               / nullif(count(*) FILTER (WHERE ended_at IS NOT NULL), 0), 1) AS percent_ended_on_time
  FROM lease.used WHERE kind = 'vm';
"""


class Bad(Exception):
    """The run cannot go on."""


def whole(value, least=0, most=2**31 - 1):
    if isinstance(value, bool) or not isinstance(value, int) or not least <= value <= most:
        raise ValueError("not a number in range: %r" % (value,))
    return value


def when(value, needed=False):
    """A time of the portal, or None. 0 is how it says never."""
    if not value and not needed:
        return None
    return float(whole(value, 1_500_000_000, 4_000_000_000))


def word(value, most):
    return str(value or "").replace("\x00", "")[:most]


def portal_record(at, line):
    """(table, values) of one line of the portal, or None. `at` is the time of the line."""
    if not line.startswith("gpu-lease {"):
        return None  # a request line: a stranger can choose what is in those
    try:
        facts = json.loads(line[len("gpu-lease "):])
        event = facts.get("event")
        if event == "row":
            row = facts["row"]
            if facts["table"] == "person":
                return "person", (whole(row["id"], 1), word(row["name"], 200), word(row.get("plan"), 20), bool(row["admin"]),
                                  bool(row["approved"]), bool(row["disabled"]),
                                  whole(row["vouched_by"], 1) if row.get("vouched_by") else None, when(row.get("asked_at")), at, at,
                                  # None and False: a line from before these fields, which leaves what is there
                                  word(row["full_name"], 80) if "full_name" in row else None,
                                  whole(row["referred_by"], 1) if row.get("referred_by") else None, "referred_by" in row)
            if facts["table"] == "lease":
                return "lease", (whole(row["id"], 1), whole(row["person"], 1), word(row["kind"], 20), word(row["state"], 20),
                                 when(row.get("booked_at")), when(row["starts"], True), when(row.get("began")), when(row["ends"], True),
                                 when(row.get("ended_at")), word(row.get("why"), 400), at)
        elif event == "sign_in":
            return "sign_in", (at, whole(facts["person"], 1))
        elif event == "lease":
            return "action", (at, word(facts["who"], 200), word(facts["what"], 500))
        elif event == "inference":
            return "model_request", (at, whole(facts["lease"], 1), word(facts["path"], 100), whole(facts["status"]),
                                     whole(facts["bytes_in"], 0, 2**53), whole(facts["bytes_out"], 0, 2**53), float(facts["seconds"]))
    except (ValueError, KeyError, TypeError, AttributeError):
        pass
    return None


def host_record(at, line):
    found = re.fullmatch(r"usage u(\d{1,6}) (\d{10})((?: \d{1,9}){10})", line.strip(), re.A)
    if found:
        return "usage", (int(found[1]), float(found[2]), *map(int, found[3].split()))
    found = re.fullmatch(r"login (\d{10}) u(\d{1,6}) ([0-9A-Fa-f.:]+)", line.strip(), re.A)
    if not found:
        return None
    try:
        return "ssh_login", (float(found[1]), int(found[2]), str(ipaddress.ip_address(found[3])))
    except ValueError:
        return None


T = "to_timestamp(%s)"
INSERT = {
    "person": "INSERT INTO lease.person (id,name,plan,admin,approved,disabled,vouched_by,asked_at,first_seen,seen,full_name,referred_by) "
              "VALUES (%s,%s,%s,%s,%s,%s,%s," + ",".join([T] * 3) + ",%s,%s) ON CONFLICT (id) DO UPDATE SET "
              "full_name=coalesce(excluded.full_name, lease.person.full_name), "
              "referred_by=CASE WHEN %s THEN excluded.referred_by ELSE lease.person.referred_by END, "
              "name=excluded.name, plan=excluded.plan, admin=excluded.admin, approved=excluded.approved, disabled=excluded.disabled, "
              "vouched_by=excluded.vouched_by, asked_at=excluded.asked_at, seen=excluded.seen WHERE lease.person.seen <= excluded.seen",
    "lease": "INSERT INTO lease.lease VALUES (%s,%s,%s,%s," + ",".join([T] * 5) + ",%s," + T + ") ON CONFLICT (id) DO UPDATE SET "
             "state=excluded.state, starts=excluded.starts, began=excluded.began, ends=excluded.ends, ended_at=excluded.ended_at, "
             "why=excluded.why, seen=excluded.seen WHERE lease.lease.seen <= excluded.seen",
    "sign_in": "INSERT INTO lease.sign_in VALUES (" + T + ",%s) ON CONFLICT DO NOTHING",
    "ssh_login": "INSERT INTO lease.ssh_login VALUES (" + T + ",%s,cast(%s AS inet)) ON CONFLICT DO NOTHING",
    "usage": "INSERT INTO lease.usage VALUES (%s," + T + ",%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
    "action": "INSERT INTO lease.action VALUES (" + T + ",%s,%s) ON CONFLICT DO NOTHING",
    "model_request": "INSERT INTO lease.model_request VALUES (" + T + ",%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
}


def loki(base, query, start, end):
    """(time, line) from start to end, oldest first."""
    since = int(start * 1e9)
    while True:
        url = base + "/loki/api/v1/query_range?" + urllib.parse.urlencode(
            {"query": query, "start": since, "end": int(end * 1e9), "limit": PAGE, "direction": "forward"})
        with urllib.request.urlopen(url, timeout=60) as reply:
            streams = json.load(reply)["data"]["result"]
        lines = sorted((int(at), line) for stream in streams for at, line in stream["values"])
        for at, line in lines:
            yield at / 1e9, line
        if len(lines) < PAGE:
            return
        # On from the last moment, which may hold more lines. The inserts take repeats.
        since = lines[-1][0] if lines[-1][0] > since else since + 1


def connect(args):
    import pg8000.dbapi
    with open(args.password_file) as file:
        password = file.read().strip()
    return pg8000.dbapi.connect(user=args.db_user, password=password, host=args.db_host, port=args.db_port, database=args.db_name,
                                timeout=30, application_name="lease-history")


def statements(text):
    return [part for part in (piece.strip() for piece in text.split(";\n")) if part]


def collect(con, args, now):
    cur = con.cursor()
    for statement in statements(DDL):
        cur.execute(statement)
    cur.execute("SELECT value FROM lease.meta WHERE key='until'")
    row = cur.fetchone()
    start = max(float(row[0]) - OVERLAP, now - args.first_days * 86400) if row else now - args.first_days * 86400
    counts = dict.fromkeys(INSERT, 0)
    for query, parse in ((args.portal + ' |= "gpu-lease {"', portal_record), (args.host + ' |~ "^(login [0-9]{10} u|usage u)[0-9]"', host_record)):
        for at, line in loki(args.loki, query, start, now):
            record = parse(at, line)
            if record:
                cur.execute(INSERT[record[0]], record[1])
                counts[record[0]] += max(0, cur.rowcount)
    for table, known in (("action", "who IN (SELECT name FROM lease.person)"), ("sign_in", "person IN (SELECT id FROM lease.person)")):
        cur.execute("DELETE FROM lease.%s WHERE at < to_timestamp(%%s) AND NOT %s" % (table, known), (now - STRANGER * 86400,))
    cur.execute("INSERT INTO lease.meta VALUES ('until', %s) ON CONFLICT (key) DO UPDATE SET value=excluded.value", (repr(now),))
    con.commit()
    return counts


def clean(text):
    """One line of what somebody typed, so that it cannot pass for a line of ours or ring the whole room."""
    text = " ".join("".join(c if c.isprintable() else " " for c in text).split())[:120]
    return text.replace("@room", "@\u200broom")


def shown(cur, account):
    cur.execute("SELECT full_name FROM lease.person WHERE name=%s AND full_name <> '' ORDER BY id LIMIT 1", (account,))
    row = cur.fetchone()
    return "%s (%s)" % (clean(row[0]), clean(account)) if row else clean(account)


def admin(cur, account):
    cur.execute("SELECT 1 FROM lease.person WHERE name=%s AND admin", (account,))
    return cur.fetchone() is not None


def clock(at):
    return datetime.datetime.fromtimestamp(at, INDIA).strftime("%a %d %b %H:%M")


def news_line(cur, at, who, what):
    """What to say about one action, or None. The words are those of the portal."""
    off = re.fullmatch(r"turned off access for (.+?)( after misuse)?", what)
    if off:  # only an admin can, and it is news all the same
        return "Access turned off for %s%s" % (shown(cur, off[1]), off[2] or "")
    failed = re.fullmatch(r"lease (\d{1,9}) ended: (.*)", what, re.S)
    if failed:  # a fault, also when the lease is an admin's
        return "%s: lease %s could not start: %s" % (shown(cur, who), failed[1], clean(failed[2]))
    booked = re.fullmatch(r"booked the VM for ([0-9.]+) h(, extra time)? \(lease (\d{1,9})\)", what)
    if what in ("asked for access", "asked for help"):
        return None if admin(cur, who) else "%s %s" % (shown(cur, who), what)
    if booked:
        if admin(cur, who):
            return None
        cur.execute("SELECT extract(epoch FROM starts) FROM lease.lease WHERE id=%s", (int(booked[3]),))
        row = cur.fetchone()
        return "%s booked the VM for %s h%s%s (lease %s)" % (
            shown(cur, who), booked[1], booked[2] or "", ", from " + clock(float(row[0])) if row else "", booked[3])
    found = re.fullmatch(r"lease (\d{1,9}) (started|ended|ended, the card is back)|ended lease (\d{1,9})", what)
    if not found:
        return None
    lease = int(found[1] or found[3])
    cur.execute("SELECT r.gpu_busy_percent, l.kind, extract(epoch FROM l.began), p.admin, p.name FROM lease.lease l "
                "JOIN lease.person p ON p.id = l.person LEFT JOIN lease.report r ON r.id = l.id WHERE l.id=%s", (lease,))
    row = cur.fetchone()
    busy, kind, began, own, account = row or (None, None, None, admin(cur, who), who)
    # "ended lease 5" is somebody's click. A VM then still has to stop, and says so itself.
    if own or (found[3] and kind != "inference"):
        return None
    if found[2] == "started":
        return "%s: lease %d started" % (shown(cur, account), lease)
    text = "%s: lease %d ended" % (shown(cur, account), lease)
    if began is not None and at >= float(began):
        text += " after %.1f h" % ((at - float(began)) / 3600)
    return text + (", GPU busy %d%%" % busy if busy is not None else "")


def news(cur, now):
    """(lines, what to remember) of the actions that the room has not had."""
    cur.execute("SELECT value FROM lease.meta WHERE key='announced'")
    row = cur.fetchone()
    done = {key: at for key, at in json.loads(row[0] if row else "{}").items() if at > now - NEWS}
    cur.execute("SELECT extract(epoch FROM at), who, what FROM lease.action WHERE at > to_timestamp(%s) ORDER BY at, who, what",
                (now - NEWS,))
    lines = []
    for at, who, what in cur.fetchall():
        # A digest: who and what hold addresses, which --forget would not find in here.
        key = hashlib.sha256(json.dumps([str(at), who, what]).encode()).hexdigest()[:24]
        if key in done:
            continue
        text = news_line(cur, float(at), who, what)
        if text:
            lines.append(text)
            done[key] = float(at)
    if len(lines) > MOST_NEWS:
        lines[MOST_NEWS:] = ["and %d more" % (len(lines) - MOST_NEWS)]
    return lines, done


def week(cur, start, end):
    """The leases that began in one week, without the admins'."""
    where = " FROM lease.report WHERE NOT admin AND began >= to_timestamp(%s) AND began < to_timestamp(%s)"
    cur.execute("SELECT count(DISTINCT person), count(*), coalesce(sum(hours), 0), "
                "sum(gpu_busy_percent * hours) / nullif(sum(hours) FILTER (WHERE gpu_busy_percent IS NOT NULL), 0)" + where, (start, end))
    people, leases, hours, busy = cur.fetchone()
    cur.execute("SELECT max(name), sum(hours)" + where + " GROUP BY person ORDER BY 2 DESC, person LIMIT 3", (start, end))
    return {"people": people, "leases": leases, "hours": float(hours), "busy": None if busy is None else float(busy),
            "top": [(name, float(used)) for name, used in cur.fetchall()]}


def weekly(cur, now):
    """(lines, the week's Monday) when the summary is due, else ([], None)."""
    today = datetime.datetime.fromtimestamp(now, INDIA)
    if today.weekday() != 0 or today.hour < 9:
        return [], None
    monday = today.replace(hour=0, minute=0, second=0, microsecond=0)
    cur.execute("SELECT value FROM lease.meta WHERE key='weekly'")
    row = cur.fetchone()
    if row and row[0] == str(monday.date()):
        return [], None
    end = monday.timestamp()
    last, before = week(cur, end - 7 * 86400, end), week(cur, end - 14 * 86400, end - 7 * 86400)
    if not last["leases"] and not before["leases"]:
        return [], str(monday.date())

    def busy(one):
        return "not measured" if one["busy"] is None else "%.0f%%" % one["busy"]
    lines = ["Week of %s (the week before in brackets)" % (monday - datetime.timedelta(days=7)).strftime("%d %b"),
             "People: %d (%d)" % (last["people"], before["people"]),
             "Leases: %d (%d)" % (last["leases"], before["leases"]),
             "Hours: %.1f (%.1f)" % (last["hours"], before["hours"]),
             "GPU busy: %s (%s)" % (busy(last), busy(before))]
    if last["top"]:
        lines.append("Most hours: " + ", ".join("%s %.1f h" % (clean(name), used) for name, used in last["top"]))
    return lines, str(monday.date())


def matrix_secrets(path):
    """The relay's key and the room, from the file that Grafana's contact point takes them from."""
    found = {}
    with open(path) as file:
        for line in file:
            name, sep, value = line.strip().partition("=")
            if sep and name in ("MATRIX_WEBHOOK_API_KEY", "MATRIX_ALERT_ROOM_ID"):
                found[name] = value.strip("\"'")
    return found["MATRIX_WEBHOOK_API_KEY"], found["MATRIX_ALERT_ROOM_ID"]


def post(url, env_file, text, room=""):
    key, alert_room = matrix_secrets(env_file)
    # With formatted_body the relay renders nothing itself: what people typed stays text. The key goes in the
    # body, which the relay does not log as it does the address of a request.
    body = json.dumps({"key": key, "body": text, "formatted_body": html.escape(text).replace("\n", "<br>")}).encode()
    request = urllib.request.Request(url + "?" + urllib.parse.urlencode({"room_id": room or alert_room}), data=body,
                                     headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=30) as reply:
        reply.read()


def remember(cur, key, value):
    cur.execute("INSERT INTO lease.meta VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value=excluded.value", (key, value))


def announce(con, args, now):
    """One message with what is new, remembered only once the relay has taken it. Never fails the run."""
    try:
        cur = con.cursor()
        lines, done = news(cur, now)
        summary, monday = weekly(cur, now)
        parts = ["\n".join(part) for part in (["Dibs"] + lines if lines else [], ["Dibs"] + summary if summary else []) if part]
        if parts:
            post(args.matrix_url, args.matrix_env, "\n\n".join(parts), args.matrix_room)
            print("matrix success=1 lines=%d weekly=%d" % (len(lines), bool(summary)))
        remember(cur, "announced", json.dumps(done))
        if monday:
            remember(cur, "weekly", monday)
        con.commit()
    except Exception as err:  # not the text of it, which may hold the address of the request
        print("matrix success=0 error=%s%s" % (type(err).__name__, " %d" % err.code if isinstance(err, urllib.error.HTTPError) else ""),
              file=sys.stderr)
        try:
            con.rollback()
        except Exception:
            pass


def forget(con, person):
    """Everything about one person. The portal and Loki have to forget them too, or the next run brings them back."""
    cur = con.cursor()
    cur.execute("SELECT name FROM lease.person WHERE id=%s", (person,))
    row = cur.fetchone()
    if not row:
        raise Bad("person %d is not in the database" % person)
    for statement, value in (("DELETE FROM lease.model_request WHERE lease IN (SELECT id FROM lease.lease WHERE person=%s)", person),
                             ("DELETE FROM lease.lease WHERE person=%s", person), ("DELETE FROM lease.sign_in WHERE person=%s", person),
                             ("DELETE FROM lease.usage WHERE person=%s", person),
                             ("DELETE FROM lease.ssh_login WHERE person=%s", person), ("DELETE FROM lease.action WHERE who=%s", row[0]),
                             ("DELETE FROM lease.action WHERE position(%s IN what) > 0", row[0]),
                             ("DELETE FROM lease.person WHERE id=%s", person)):
        cur.execute(statement, (value,))
    con.commit()


def write_metrics(path, now):
    text = ("# HELP lease_history_last_success_timestamp_seconds Unix time of the last run that reached Loki and the database.\n"
            "# TYPE lease_history_last_success_timestamp_seconds gauge\n"
            "lease_history_last_success_timestamp_seconds %d\n" % now)
    with open(path + ".tmp", "w") as file:
        file.write(text)
    os.chmod(path + ".tmp", 0o644)
    os.replace(path + ".tmp", path)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--loki", default="http://127.0.0.1:3100")
    parser.add_argument("--portal", default='{unit="gpu-lease-portal.service"}')
    parser.add_argument("--host", default='{job="systemd-journal"}')
    parser.add_argument("--first-days", type=int, default=29)
    parser.add_argument("--db-host", required=True)
    parser.add_argument("--db-port", type=int, default=5432)
    parser.add_argument("--db-name", required=True)
    parser.add_argument("--db-user", required=True)
    parser.add_argument("--password-file", required=True)
    parser.add_argument("--textfile", default="")
    parser.add_argument("--forget", type=int, metavar="PERSON")
    parser.add_argument("--matrix-url", default="", help="the matrix-webhook relay; without it nothing is posted")
    parser.add_argument("--matrix-env", default="/etc/default/grafana-monitoring",
                        help="file with MATRIX_WEBHOOK_API_KEY and MATRIX_ALERT_ROOM_ID")
    parser.add_argument("--matrix-room", default="", help="internal id of the room to post to, instead of MATRIX_ALERT_ROOM_ID")
    args = parser.parse_args(argv)
    now = time.time()
    try:
        con = connect(args)
        try:
            if args.forget:
                forget(con, args.forget)
                print("forgot person=%d" % args.forget)
                return 0
            counts = collect(con, args, now)
            if args.matrix_url:
                announce(con, args, now)
        finally:
            con.close()
        if args.textfile:
            write_metrics(args.textfile, now)
    except Exception as err:  # a line in the journal, and the unit fails
        print("run success=0 error=%s" % json.dumps("%s: %s" % (type(err).__name__, err)), file=sys.stderr)
        return 1
    print("run success=1 " + " ".join("%s=%d" % pair for pair in counts.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
