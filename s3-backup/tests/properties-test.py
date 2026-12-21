#!/usr/bin/env python3
"""Property and exhaustive checks for s3-backup.

Each check encodes the general property that a fixed bug violated, or an
invariant the module relies on without stating it:

  - restic retention (bug: `forget` grouped by host and tags, every snapshot
    carries a unique date tag, so nothing was ever deleted): the exact `forget`
    arguments restic_retention builds are run by a REAL restic against a real
    repository holding snapshots from several path sets, hosts and tags; the
    exact set of survivors is asserted, and another host holds as many
    snapshots as this one.
  - RCLONE_COMPARE (bug: one HEAD per object per night): every accepted value
    maps to its own rclone comparison flag, and every other string is refused
    at config load.
  - dump completeness (bug: a truncated dump is valid gzip and valid SQL):
    every cut of generated dumps (random bodies; mysqldump and pg_dump rows
    holding marker-like words; a 3-database pg_dumpall, checked as cluster
    output) is rejected; a complete dump is accepted iff its marker line is
    within the last 20 lines and only the tool's own trailer follows it;
    verify_dump removes whatever it rejects.
  - prune_staging (bug: plain and legacy .gz dumps must age out together):
    against a model over random file sets and modification times.
  - docker rm -v (bug: scratch database volumes survived the drill): every
    docker rm in bin/ carries -v and every container the drill starts is
    registered for that cleanup.
  - cross-file invariants: the S3 lifecycle prefixes are the prefixes the code
    writes and nothing expires the restic repository, every default in
    load_config is in the config template, every systemd ExecStart and timer
    resolves to a real script and argument, no file turns strict mode off, every
    placeholder in aws/*.json is substituted by a sed line that runs.

Needs python3, bash and (for the retention check) docker with the restic image
the runner is built from. Nothing is installed on the host and nothing outside
a temporary directory is written.

    python3 -I tests/properties-test.py        # from s3-backup/

S3_BACKUP_DIR=<dir> tests another copy of the module, which is how the checks
were tried against deliberate breakage. NO_DOCKER=1 skips the restic check (reported as skipped).
"""
import datetime
import glob
import gzip
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile

os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.environ.get("S3_BACKUP_DIR") or os.path.join(HERE, ".."))
LIB = os.path.join(ROOT, "bin", "lib")

PASS = FAIL = SKIP = 0


def check(desc, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  PASS " + desc, flush=True)
    else:
        FAIL += 1
        print("  FAIL " + desc, flush=True)
        for line in str(detail).splitlines()[:14]:
            print("        | " + line, flush=True)


def skip(what):
    global SKIP
    SKIP += 1
    print("  SKIP " + what, flush=True)


def read(*p):
    with open(os.path.join(ROOT, *p), encoding="utf-8") as fh:
        return fh.read()


def bash(body, env=None, timeout=120):
    e = {"PATH": os.environ["PATH"], "LC_ALL": "C", "HOME": "/nonexistent", "LIB": LIB}
    e.update(env or {})
    p = subprocess.run(["bash", "-c", "set -uo pipefail\n" + body], env=e,
                       capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout, p.stderr


# ---------------------------------------------------------------------------
print("== restic retention deletes old snapshots (real restic) ==", flush=True)

# Every rule contributes a snapshot of its own: yearly 3 keeps the two old
# yearly snapshots (days 500 and 900), so keep-yearly 0, 1 or 2 is told apart.
KEEP = {"daily": 7, "weekly": 4, "monthly": 6, "yearly": 3}
# The kept set for the scenario below, measured against the real restic with
# the policy above: days 0-6 (daily), 20 and 25 (weekly), 90, 120, 150, 180
# (monthly), 500 and 900 (yearly).
WANT_KEPT_DAYS = {0, 1, 2, 3, 4, 5, 6, 20, 25, 90, 120, 150, 180, 500, 900}
BASE_DATE = datetime.date(2026, 12, 3)


def restic_image():
    m = re.search(r"^ARG RESTIC_VERSION=(\S+)", read("docker", "Dockerfile"), re.M)
    if not m:
        sys.exit("no ARG RESTIC_VERSION in docker/Dockerfile")
    return "restic/restic:" + m.group(1)


def retention_args(extra_env=None):
    """The argument vector restic_retention hands to restic, captured."""
    with tempfile.TemporaryDirectory() as d:
        out = os.path.join(d, "args")
        env = {"ARGS": out, "RESTIC_HOST": "host1", "RESTIC_PRUNE_DAY": "",
               "RESTIC_KEEP_DAILY": str(KEEP["daily"]), "RESTIC_KEEP_WEEKLY": str(KEEP["weekly"]),
               "RESTIC_KEEP_MONTHLY": str(KEEP["monthly"]), "RESTIC_KEEP_YEARLY": str(KEEP["yearly"])}
        env.update(extra_env or {})
        rc, so, se = bash('source "$LIB/common.sh"; source "$LIB/restic-repo.sh"; '
                          'restic_run() { printf "%s\\0" "$@" > "$ARGS"; }; restic_retention', env)
        if rc != 0:
            sys.exit("restic_retention failed: " + se)
        with open(out, "rb") as fh:
            return fh.read()


if os.environ.get("NO_DOCKER"):
    skip("restic retention (NO_DOCKER)")
elif shutil.which("docker") is None:
    skip("restic retention (no docker on PATH)")
else:
    img = restic_image()
    if subprocess.run(["docker", "image", "inspect", img], capture_output=True).returncode != 0:
        subprocess.run(["docker", "pull", "-q", img], capture_output=True)
    # Snapshot days back from BASE_DATE, newest first: 10 daily, 8 daily a few
    # weeks back, one a month for 5 months, then two from earlier years.
    # Everything older than 15 days was taken before Nextcloud was enabled, so
    # it covers a different path set: grouping by paths would keep that group
    # on its own policy. Another host owns the same 25 snapshots, so a forget
    # without --host would delete some of them; a manual-tag snapshot must
    # survive a forget without --tag.
    days = list(range(0, 10)) + list(range(20, 28)) + [30 * m for m in range(3, 8)] + [500, 900]
    scen = []
    for host in ("host1", "other-host"):
        for n in days:
            t = "%s 01:30:00" % (BASE_DATE - datetime.timedelta(days=n)).isoformat()
            scen.append((t, host, "s3-backup-automation,run-%d" % n, "/w/data/a /w/data/b" if n < 15 else "/w/data/a"))
    scen.append(("2026-01-06 01:30:00", "host1", "manual", "/w/data/a"))
    with tempfile.TemporaryDirectory() as d:
        os.chmod(d, 0o777)
        with open(os.path.join(d, "scenario"), "w") as fh:
            for row in scen:
                fh.write("|".join(row) + "\n")
        with open(os.path.join(d, "args"), "wb") as fh:
            fh.write(retention_args())
        # Backups into one repository take shared locks, so they run in
        # parallel: 51 sequential runs took 42 s, ten at a time about 12 s.
        one = ('IFS="|" read -r t host tags paths <<EOF\n$1\nEOF\n'
               'restic backup -q --time "$t" --host "$host" --tag "$tags" $paths >/dev/null')
        inner = ("set -eu\n"
                 "export RESTIC_REPOSITORY=/w/repo RESTIC_PASSWORD=property-test-only RESTIC_CACHE_DIR=/tmp/c HOME=/tmp\n"
                 "mkdir -p /w/data/a /w/data/b; echo a > /w/data/a/f; echo b > /w/data/b/f\n"
                 "restic init -q >/dev/null\n"
                 "tr '\\n' '\\0' < /w/scenario | xargs -0 -P 10 -n 1 sh -c '%s' sh\n"
                 "restic snapshots --json > /w/before.json\n"
                 "xargs -0 restic < /w/args > /w/forget.out 2>&1\n"
                 "restic snapshots --json > /w/after.json\n") % one.replace("'", "'\\''")
        p = subprocess.run(["docker", "run", "--rm", "--network", "none", "--user", "%d:%d" % (os.getuid(), os.getgid()),
                            "-v", d + ":/w", "--entrypoint", "sh", img, "-c", inner],
                           capture_output=True, text=True, timeout=600)
        if p.returncode != 0:
            check("restic ran the scenario", False, p.stdout + p.stderr)
        else:
            def load(n):
                with open(os.path.join(d, n)) as fh:
                    return json.load(fh) or []
            before, after = load("before.json"), load("after.json")

            def own(s):
                return s.get("hostname") == "host1" and "s3-backup-automation" in (s.get("tags") or [])

            def day_of(s):
                return (BASE_DATE - datetime.date.fromisoformat(s["time"][:10])).days
            ob, oa = [s for s in before if own(s)], [s for s in after if own(s)]
            check("the scenario holds %d own snapshots, as many as it was built from" % len(days), len(ob) == len(days), len(ob))
            kept = sorted(day_of(s) for s in oa)
            check("retention keeps exactly the snapshots the policy names (days back %s)" % sorted(WANT_KEPT_DAYS),
                  set(kept) == WANT_KEPT_DAYS and len(kept) == len(WANT_KEPT_DAYS),
                  "kept %s\nwanted %s" % (kept, sorted(WANT_KEPT_DAYS)))
            after_ids = {s["id"] for s in after}
            lost = [s for s in before if not own(s) and s["id"] not in after_ids]
            check("snapshots of another host or without the s3-backup-automation tag are untouched "
                  "(%d of them, another host owns as many as this one)" % sum(1 for s in before if not own(s)),
                  not lost and sum(1 for s in before if not own(s)) > len(days),
                  "%d removed" % len(lost))

# ---------------------------------------------------------------------------
print("== RCLONE_COMPARE: accepted values map to their flag, all else is refused ==", flush=True)

ENV_TMPL = """S3_BUCKET="b"
AWS_DEFAULT_REGION="r"
AWS_ACCESS_KEY_ID="k"
AWS_SECRET_ACCESS_KEY="s"
IMMICH_ENABLED=1
IMMICH_DB_CONTAINER="db"
IMMICH_UPLOAD_LOCATION="{up}"
NEXTCLOUD_ENABLED=0
RESTIC_PASSWORD_FILE="/nonexistent"
"""
with tempfile.TemporaryDirectory() as d:
    up = os.path.join(d, "immich")
    os.makedirs(os.path.join(up, "library"))
    cfg = os.path.join(d, "backup.env")
    with open(cfg, "w") as fh:
        fh.write(ENV_TMPL.format(up=up))
    os.chmod(cfg, 0o600)

    def mode_run(val):
        """(load_config rc, effective RCLONE_COMPARE, rclone args of one sync)"""
        body = r'''
source "$LIB/common.sh"; source "$LIB/immich-sync.sh"
export RCLONE_COMPARE
( load_config >/dev/null 2>&1 ) || { echo REFUSED; exit 0; }
load_config >/dev/null 2>&1
RUN_DATE=2026-12-03; DRY_RUN=
rclone_run() { printf '%s\n' "$*" > "$OUT"; }
immich_sync >/dev/null 2>&1
echo "MODE $RCLONE_COMPARE"; cat "$OUT"
'''
        rc, out, err = bash(body, {"CONFIG_FILE": cfg, "RCLONE_COMPARE": val, "OUT": os.path.join(d, "o"),
                                   "RESTIC_PASSWORD_FILE_HOST": "/x"})
        return out

    want = {"size-only": "--size-only", "checksum": "--checksum", "modtime": None}
    seen_flags = {}
    for val, flag in want.items():
        out = mode_run(val)
        line = out.splitlines()[-1] if out.strip() else ""
        has_cmp = [f for f in ("--size-only", "--checksum") if f in line.split()]
        ok = ("MODE " + val in out and has_cmp == ([flag] if flag else [])
              and "--fast-list" in line and "--backup-dir s3:b/_deleted/2026-12-03/immich/library" in line)
        seen_flags[val] = tuple(has_cmp)
        check("RCLONE_COMPARE=%s -> %s, plus --fast-list and the dated --backup-dir" % (val, flag or "no comparison flag"), ok, out)
    check("the three modes give three different comparison flag sets", len(set(seen_flags.values())) == 3)
    out = mode_run("")
    check("an empty value falls back to size-only, the default", "MODE size-only" in out and "--size-only" in out, out)
    rnd = random.Random(20261203)
    alpha = list("abcsizeonlymdtkh-_ ;$'\"*0\t") + ["é"]
    corpus = {"Size-Only", "SIZE-ONLY", "size_only", "size-only ", " size-only", "checksum;", "none", "size", "mtime",
              "true", "1", "md5", "size-only\nchecksum", "--checksum", "modtime,size-only", "ignore-size"}
    while len(corpus) < 60:
        corpus.add("".join(rnd.choice(alpha) for _ in range(rnd.randint(1, 12))))
    corpus -= set(want) | {""}
    leaked = [v for v in sorted(corpus) if "REFUSED" not in mode_run(v)]
    check("%d other strings (case, spacing, separators, injection attempts) are all refused at load" % len(corpus),
          not leaked, "\n".join(repr(v) for v in leaked))
    # The two case statements, parsed: what load_config accepts must be exactly what immich_sync maps to a flag.
    def case_block(text, subject):
        mm = re.search(r'case "\$%s" in\n(.*?)^\s*esac' % subject, text, re.M | re.S)
        labels = set()
        for l in (mm.group(1) if mm else "").splitlines():
            lm = re.match(r"\s*([^\s()|]+(?:\|[^\s()|]+)*)\)", l)
            if lm:
                labels.update(lm.group(1).split("|"))
        labels.discard("*")
        return labels
    accepted = case_block(read("bin", "lib", "common.sh"), "RCLONE_COMPARE")
    mapped = set()
    for mm in re.finditer(r'case "\$RCLONE_COMPARE" in\n(.*?)^\s*esac', read("bin", "lib", "immich-sync.sh"), re.M | re.S):
        mapped |= case_block(mm.group(0), "RCLONE_COMPARE")
    check("the values load_config accepts (%s) are exactly the ones immich_sync maps to a comparison (%s), and are the documented three"
          % (", ".join(sorted(accepted)), ", ".join(sorted(mapped))),
          accepted == mapped == set(want), (sorted(accepted), sorted(mapped)))

# ---------------------------------------------------------------------------
print("== dump completeness: no truncated dump is accepted, no complete one refused ==", flush=True)

PG_MARK = "-- PostgreSQL database cluster dump complete"
MY_MARK = "-- Dump completed on 2026-12-03  1:30:00"
rnd = random.Random(20261203)


def body_lines(n):
    return ["INSERT INTO t VALUES (%d, '%s');" % (i, "".join(rnd.choice("abcdef") for _ in range(20))) for i in range(n)]


def trailers(k):
    pool = ["", "\\unrestrict AbC123", "--", ""]   # what the dump tools themselves append
    return [pool[i % len(pool)] for i in range(k)]


def write_dump(path, lines):
    data = ("\n".join(lines) + "\n").encode()
    if path.endswith(".gz"):
        with gzip.open(path, "wb") as fh:
            fh.write(data)
    else:
        with open(path, "wb") as fh:
            fh.write(data)
    return data


with tempfile.TemporaryDirectory() as d:
    def complete(path, want=""):
        rc, out, err = bash('source "$LIB/common.sh"; dump_complete "$F" $W && echo yes || echo no', {"F": path, "W": want})
        return out.strip() == "yes"

    # tool trailer length: the marker must be within the last 20 lines
    wrong = []
    for mark in (PG_MARK, MY_MARK):
        for k in range(0, 26):
            for ext in (".sql", ".sql.gz"):
                p = os.path.join(d, "t%d%s" % (k, ext))
                write_dump(p, ["-- header"] + body_lines(60) + [mark] + trailers(k))
                if complete(p) != (k <= 19):
                    wrong.append("%s, %d trailing lines, %s: got %s" % (mark[:22], k, ext, not (k <= 19)))
    check("a complete dump is accepted iff its marker is within the last 20 lines (0..25 lines of tool trailer, both formats, both tools)",
          not wrong, "\n".join(wrong[:6]))

    # any line that is not tool trailer, anywhere after the marker, means the dump went on
    script, n_foreign = ['source "$LIB/common.sh"'], 0
    for foreign in ("SET x = 1;", "\\connect postgres", "x", "-- PostgreSQL database dump", "-- ", " ", "\\unrestrict"):
        for k in (1, 2, 5, 19):
            for at in range(k):
                after = trailers(k)
                after[at] = foreign
                p = os.path.join(d, "f%d.sql" % n_foreign)
                write_dump(p, ["-- header"] + body_lines(30) + [PG_MARK] + after)
                script.append('dump_complete "%s" && echo "ACCEPTED %r at %d of %d"' % (p, foreign.strip("\\"), at, k))
                n_foreign += 1
    rc, out, err = bash("\n".join(script + ["echo DONE"]))
    acc = [l for l in out.splitlines() if l.startswith("ACCEPTED")]
    check("a marker followed by any line that is not tool trailer is refused (%d placements)" % n_foreign,
          not acc and "DONE" in out, "\n".join(acc[:5]) or err)

    # the four marker forms are whole lines; with "cluster" only the cluster marker ends the dump
    forms = {"-- PostgreSQL database dump complete": False, PG_MARK: True, MY_MARK: False, "-- Dump completed": False}
    wrong = []
    p = os.path.join(d, "form.sql")
    for mark, is_cluster in forms.items():
        near = [(mark, True), (" " + mark, False), ("x " + mark, False), (mark.replace("complete", "complet"), False)]
        if mark != MY_MARK:                                 # whatever follows "completed on " is the date
            near.append((mark + "x", False))
        for line, whole in near:
            write_dump(p, ["-- header"] + body_lines(30) + [line])
            for want, expect in (("", whole), ("cluster", whole and is_cluster)):
                if complete(p, want) != expect:
                    wrong.append("%r want=%r: expected %s" % (line, want, expect))
    check("each of the %d marker forms counts only as a whole line, and \"cluster\" accepts only the cluster marker" % len(forms),
          not wrong, "\n".join(wrong[:6]))

    # every proper prefix of a dump, plain and gzipped-after-cutting, is refused
    for mark, phrase in ((PG_MARK, "dump complete"), (MY_MARK, "Dump completed on")):
        lines = ["-- header"] + body_lines(40) + [mark, "", "\\unrestrict AbC123"]
        full = "\n".join(lines) + "\n"
        end = full.lower().index("dump complete") + len("dump complete")   # the regex matches this much of either marker
        offsets = sorted(set(range(0, end, 23)) | set(range(max(0, end - 60), end)))
        leaks = []
        script = ['source "$LIB/common.sh"']
        cases = []
        for off in offsets:
            pp, gp = os.path.join(d, "c%d.sql" % off), os.path.join(d, "c%d.sql.gz" % off)
            with open(pp, "wb") as fh:
                fh.write(full.encode()[:off])
            with gzip.open(gp, "wb") as fh:
                fh.write(full.encode()[:off])
            for p in (pp, gp):
                script.append('dump_complete "%s" && echo "ACCEPTED %s"' % (p, os.path.basename(p)))
                cases.append(p)
        rc, out, err = bash("\n".join(script))
        acc = [l for l in out.splitlines() if l.startswith("ACCEPTED")]
        check("%s: all %d proper prefixes of the dump, plain and re-gzipped, are refused" % (phrase, len(cases)), not acc, "\n".join(acc[:5]))
        for off in offsets:
            os.remove(os.path.join(d, "c%d.sql" % off))
            os.remove(os.path.join(d, "c%d.sql.gz" % off))
        # whole file accepted, in both formats
        for ext in (".sql", ".sql.gz"):
            p = os.path.join(d, "whole" + ext)
            write_dump(p, lines)
            check("%s: the whole dump is accepted as %s" % (phrase, ext), complete(p))

    # a byte-truncated .gz fails the container check at every offset
    gp = os.path.join(d, "g.sql.gz")
    write_dump(gp, ["-- header"] + body_lines(40) + [PG_MARK])
    raw = open(gp, "rb").read()
    script = ['source "$LIB/common.sh"']
    for off in range(0, len(raw)):
        tp = os.path.join(d, "g%d.sql.gz" % off)
        with open(tp, "wb") as fh:
            fh.write(raw[:off])
        script.append('dump_integrity_ok "%s" 2>/dev/null && echo "ACCEPTED %d"' % (tp, off))
    rc, out, err = bash("\n".join(script))
    acc = [l for l in out.splitlines() if l.startswith("ACCEPTED")]
    check("a .gz cut at any of its %d proper byte offsets fails the integrity check" % len(raw), not acc, "\n".join(acc[:5]))

    # Realistic dump shapes with marker-like words in data rows, and a pg_dumpall of several databases.
    # Every cut that leaves out the final marker must be refused. pg_dumpall output is checked with
    # "cluster", as dump_immich_db does.
    REAL_MARKER = re.compile(r"^-- (PostgreSQL database (cluster )?dump complete|Dump completed)( on .*)?$")
    LOOSE = re.compile(r"dump complete|Dump completed on", re.I)
    DB_MARK = "-- PostgreSQL database dump complete"
    check("dump_immich_db verifies its pg_dumpall output with \"cluster\"",
          re.search(r"exec pg_dumpall\b(?:(?!^\}).)*^  verify_dump \"\$out\" \d+ cluster$", read("bin", "lib", "dumps.sh"), re.M | re.S) is not None)
    ROW_WORDS = {
        "mysql": ["Nightly DB dump complete.txt", "Dump completed on the 5th", "plain row"],
        "pgcopy": ["screenshot of pg dump complete.png", "report - dump complete", "plain row"],
        "nearmiss": ["task complete", "incomplete", "completed", "dump", "Dump compl", "complete.txt"],
        "pg_dumpall": ["plain row"],
    }

    def shape(name):
        """(lines, index of the final marker line): a whole dump of that tool, ending in its marker and trailers."""
        words = ROW_WORDS[name]
        L = ["-- header", "SET statement_timeout = 0;"]
        if name == "mysql":
            for t in range(3):
                L += ["DROP TABLE IF EXISTS `t%d`;" % t, "CREATE TABLE `t%d` (id int, name text);" % t, "LOCK TABLES `t%d` WRITE;" % t]
                L += ["INSERT INTO `t%d` VALUES (%d,'%s');" % (t, i, words[i % len(words)]) for i in range(8)]
                L += ["UNLOCK TABLES;"]
            L.append("-- Dump completed on 2026-12-03  1:30:00")
            return L + [""], len(L) - 1
        if name in ("pgcopy", "nearmiss"):
            for t in range(3):
                L += ["COPY public.t%d (id, name) FROM stdin;" % t]
                L += ["%d\t%s" % (i, words[i % len(words)]) for i in range(9)] + ["\\.", ""]
            L.append("-- PostgreSQL database dump complete")
            return L + ["", "\\unrestrict AbC123"], len(L) - 1
        L += ["-- PostgreSQL database cluster dump", "CREATE ROLE postgres;", ""]
        for db in ("template1", "immich", "postgres"):
            L += ["\\connect %s" % db, "-- PostgreSQL database dump", "COPY public.t (id, name) FROM stdin;"]
            L += ["%d\tplain row %d" % (i, i) for i in range(6)] + ["\\.", "", "-- PostgreSQL database dump complete", ""]
        L.append("-- PostgreSQL database cluster dump complete")
        return L + ["", "\\unrestrict AbC123"], len(L) - 1

    def classify(name, prefix_lines):
        """The fixed bug this cut would have triggered (a marker look-alike in the tail), or None."""
        tail = prefix_lines[-20:]
        if name == "pg_dumpall":
            return "pg_dumpall-cut-after-database" if DB_MARK in tail else None
        if name in ("mysql", "pgcopy") and any(LOOSE.search(l) and not REAL_MARKER.match(l) for l in tail):
            return "mysqldump-data-row" if name == "mysql" else "pg-copy-data-row"
        return None

    def ends_in_db_marker(lines):
        """The cut ends in a per-database marker with nothing but tool trailer after it."""
        rest = list(lines)
        while rest and (rest[-1] in ("", "--") or rest[-1].startswith("\\unrestrict ")):
            rest.pop()
        return bool(rest) and rest[-1] == DB_MARK

    seen = {"cuts": 0, "row-text in the last 20 lines": 0, "after a per-database marker": 0,
            "right after a per-database marker": 0, "near-miss rows in the last 20 lines": 0}
    sd = os.path.join(d, "shapes")
    os.mkdir(sd)
    cases, script = {}, ['source "$LIB/common.sh"']
    for name in ROW_WORDS:
        lines, fin = shape(name)
        want = "cluster" if name == "pg_dumpall" else ""
        write_dump(os.path.join(sd, name + "-whole.sql"), lines)
        script.append('dump_complete "%s/%s-whole.sql" %s && echo "WHOLE %s"' % (sd, name, want, name))
        for k in range(1, fin + 1):                         # every line boundary before the final marker
            for variant, text in (("line", lines[:k]), ("mid", lines[:k] + [lines[k][:7]])):
                p = os.path.join(sd, "%s-%03d-%s.sql" % (name, k, variant))
                with open(p, "w") as fh:
                    fh.write("\n".join(text) + ("\n" if variant == "line" else ""))
                cases[p] = (name, text)
                script.append('dump_complete "%s" %s && echo "ACCEPTED %s"' % (p, want, p))
                if name == "pg_dumpall":
                    script.append('dump_complete "%s" && echo "PLAIN %s"' % (p, p))
                    seen["right after a per-database marker"] += ends_in_db_marker(text)
                seen["cuts"] += 1
                tail = text[-20:]
                seen["row-text in the last 20 lines"] += any(LOOSE.search(l) and not REAL_MARKER.match(l) for l in tail)
                seen["near-miss rows in the last 20 lines"] += name == "nearmiss" and any(re.search(r"complete|dump", l, re.I) for l in tail)
                seen["after a per-database marker"] += name == "pg_dumpall" and DB_MARK in tail
    rc, out, err = bash("\n".join(script + ["echo DONE"]))
    whole_ok = {l.split()[1] for l in out.splitlines() if l.startswith("WHOLE")}
    accepted = [l.split(" ", 1)[1] for l in out.splitlines() if l.startswith("ACCEPTED")]
    plain = {l.split(" ", 1)[1] for l in out.splitlines() if l.startswith("PLAIN")}
    check("the generator reached every branch: %s" % ", ".join("%s=%d" % kv for kv in seen.items()),
          all(v > 0 for v in seen.values()) and "DONE" in out, "%s\n%s" % (seen, err))
    check("a whole dump of every shape (%s) is accepted" % ", ".join(ROW_WORDS), whole_ok == set(ROW_WORDS), sorted(whole_ok))
    check("%d cuts of mysqldump, pg_dump COPY, near-miss rows and a 3-database pg_dumpall: every one is refused" % seen["cuts"],
          not accepted, "\n".join("%s accepted; last lines: %r" % (os.path.basename(p), cases[p][1][-3:]) for p in accepted[:6]))
    for cls, what in (("mysqldump-data-row", "a mysqldump cut mid-table with 'dump complete' in a data row near the end"),
                      ("pg-copy-data-row", "a COPY block cut after a row holding 'dump complete'"),
                      ("pg_dumpall-cut-after-database", "a pg_dumpall cut after an earlier database's own marker")):
        of_class = [p for p, c in cases.items() if classify(*c) == cls]
        bad = [os.path.basename(p) for p in of_class if p in accepted]
        check("%s is refused (%d cuts)" % (what, len(of_class)), of_class and not bad, bad[:6])
    # Without "cluster" a per-database marker is a real end: only the tool's trailer may follow it.
    want_plain = {p for p, (name, text) in cases.items() if name == "pg_dumpall" and ends_in_db_marker(text)}
    check("without \"cluster\", a pg_dumpall cut is accepted only when it stops right after a database's marker (%d cuts), "
          "which is why dump_immich_db requires the cluster marker" % len(want_plain),
          bool(want_plain) and plain == want_plain,
          "extra %s\nmissing %s" % (sorted(map(os.path.basename, plain - want_plain))[:5],
                                    sorted(map(os.path.basename, want_plain - plain))[:5]))

    # verify_dump removes whatever it refuses and keeps what it accepts
    cases = {
        "empty.sql": (b"", False),
        "small.sql": (b"-- tiny\n" + (PG_MARK + "\n").encode(), False),
        "notrailer.sql": (("\n".join(["-- h"] + body_lines(300)) + "\n").encode(), False),
        "good.sql": (("\n".join(["-- h"] + body_lines(300) + [PG_MARK, "\\unrestrict x"]) + "\n").encode(), True),
    }
    res = []
    for name, (data, good) in cases.items():
        p = os.path.join(d, name)
        with open(p, "wb") as fh:
            fh.write(data)
        rc, out, err = bash('source "$LIB/common.sh"; source "$LIB/dumps.sh"; ( verify_dump "$F" 1024 ) >/dev/null 2>&1; echo $?; [[ -e "$F" ]] && echo kept || echo removed',
                            {"F": p})
        got = out.split()
        if good != (got == ["0", "kept"]) or (not good and got != ["1", "removed"]):
            res.append("%s: %s" % (name, got))
    check("verify_dump keeps a good dump and deletes an empty, a tiny and a truncated one", not res, "\n".join(res))

# ---------------------------------------------------------------------------
print("== prune_staging keeps the newest STAGING_KEEP per kind, plain and legacy together ==", flush=True)

rnd = random.Random(20261203)
bad = []
with tempfile.TemporaryDirectory() as root:
    for case in range(40):
        sd = os.path.join(root, str(case))
        os.makedirs(sd)
        keep = rnd.randint(1, 4)
        want_kept, want_gone, untouched = set(), set(), set()
        for prefix, exts in (("immich-db", (".sql", ".sql.gz")), ("nextcloud-db", (".sql", ".sql.gz")), ("nextcloud-apps", (".txt",))):
            n = rnd.randint(0, 7)
            mt = rnd.sample(range(1_700_000_000, 1_700_900_000), n)
            files = []
            for i, t in enumerate(mt):
                name = "%s-2026%04d-%06d%s" % (prefix, i, rnd.randint(0, 999999), rnd.choice(exts))
                p = os.path.join(sd, name)
                open(p, "w").close()
                os.utime(p, (t, t))
                files.append((t, name))
            files.sort(reverse=True)
            want_kept |= {n_ for _, n_ in files[:keep]}
            want_gone |= {n_ for _, n_ in files[keep:]}
        for name in ("restic-password", "immich-db-x.sql.part", "other-2026.sql", "notes.txt"):
            open(os.path.join(sd, name), "w").close()
            os.utime(os.path.join(sd, name), (1_600_000_000, 1_600_000_000))
            untouched.add(name)
        rc, out, err = bash('source "$LIB/common.sh"; source "$LIB/dumps.sh"; prune_staging >/dev/null 2>&1',
                            {"STAGING_DIR": sd, "STAGING_KEEP": str(keep)})
        left = set(os.listdir(sd))
        if left != want_kept | untouched:
            bad.append("case %d keep=%d: extra %s missing %s" % (case, keep, sorted(left - want_kept - untouched), sorted((want_kept | untouched) - left)))
check("40 random staging directories (mixed .sql, .sql.gz, apps lists, unrelated files): exactly the newest N of each kind remain",
      not bad, "\n".join(bad[:4]))

# ---------------------------------------------------------------------------
print("== scratch containers: every docker rm removes volumes, every drill container is registered ==", flush=True)


def code_lines(text):
    """(number, line) of every line that is not a comment; a trailing ` # ...` is cut off."""
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith("#"):
            continue
        out.append((n, re.sub(r"\s#.*$", "", line)))
    return out


bins = [p for p in sorted(glob.glob(os.path.join(ROOT, "bin", "*")) + glob.glob(os.path.join(LIB, "*"))) if os.path.isfile(p)]
check("bin/ and bin/lib/ were found (%d files)" % len(bins), len(bins) >= 8, bins)
rm_bad, run_bad, registered = [], [], 0


def shell_value(expr, assigns):
    """expr with $var / ${var} replaced by the quoted assignments seen on the same line."""
    for var, val in assigns.items():
        expr = expr.replace("${%s}" % var, val).replace("$%s" % var, val)
    return expr.strip('"')


for p in bins:
    cl = code_lines(open(p, encoding="utf-8").read())
    for i, (n, code) in enumerate(cl):
        if re.search(r"\bdocker (container )?rm\b", code) and not re.search(r"\bdocker (container )?rm +-[a-z]*v", code):
            rm_bad.append("%s:%d: %s" % (os.path.basename(p), n, code.strip()))
        if re.search(r"\bdocker (container )?run\b", code) and "--rm" not in code:
            prev = cl[i - 1][1] if i else ""
            assigns = dict(re.findall(r'\b(\w+)="([^"]*)"', prev))
            reg = re.search(r"SCRATCH\+=\(([^)]*)\)", prev)
            nm = re.search(r'--name +("[^"]*"|\S+)', code)
            if not (reg and nm and shell_value(reg.group(1), assigns) == shell_value(nm.group(1), assigns)):
                run_bad.append("%s:%d: registered %r, started %r" % (
                    os.path.basename(p), n, reg.group(1) if reg else None, nm.group(1) if nm else None))
            else:
                registered += 1
check("every `docker rm` in bin/ passes -v (no anonymous volume left behind)", not rm_bad, "\n".join(rm_bad))
check("every `docker run` without --rm is registered in SCRATCH on the line before, under the very name it starts (%d found)" % registered,
      not run_bad and registered >= 1, "\n".join(run_bad) or "no docker run found")

drill_path = os.path.join(ROOT, "bin", "s3-backup-restore-drill")
drill_code = code_lines(read("bin", "s3-backup-restore-drill"))
traps = [(n, c.strip()) for n, c in drill_code if re.match(r"\s*trap\b", c)]
exit_traps = [t for t in traps if re.search(r"\bEXIT\b", t[1])]
check("the drill sets exactly one EXIT trap, and its handler is cleanup (a later trap would replace it)",
      len(exit_traps) == 1 and re.fullmatch(r"trap +'?cleanup'? +EXIT", exit_traps[0][1]) is not None, traps)
first_run = next((n for n, c in drill_code if re.search(r"\bdocker run\b", c)), None)
check("the EXIT trap is set before the first container is started",
      bool(exit_traps) and first_run is not None and exit_traps[0][0] < first_run, (exit_traps, first_run))
# Run the real cleanup function: it must remove each registered container with -fv and the work directory.
fn = re.search(r"^cleanup\(\) \{\n.*?^\}\n", read("bin", "s3-backup-restore-drill"), re.M | re.S)
check("the drill defines cleanup()", fn is not None)
if fn:
    with tempfile.TemporaryDirectory() as d:
        work = os.path.join(d, "work")
        os.mkdir(work)
        log = os.path.join(d, "log")
        rc, out, err = bash(fn.group(0) + '\ndocker() { echo "$*" >> "$LOG"; }\nshred_runtime_secrets() { echo shred >> "$LOG"; }\n'
                            'SCRATCH=("drill-a-1" "drill-b-2"); cleanup', {"WORK": work, "LOG": log})
        got = open(log).read().split("\n") if os.path.exists(log) else []
        check("cleanup() runs `docker rm -fv` on every registered container, removes the work dir and shreds the secrets",
              "rm -fv drill-a-1" in got and "rm -fv drill-b-2" in got and "shred" in got and not os.path.exists(work),
              "rc=%s log=%s err=%s" % (rc, got, err))

# ---------------------------------------------------------------------------
print("== cross-file invariants ==", flush=True)

lifecycle = json.loads(read("aws", "lifecycle.json"))
check("the lifecycle has rules, each with an ID and a Status", bool(lifecycle.get("Rules"))
      and all("ID" in r and "Status" in r for r in lifecycle["Rules"]), lifecycle)


def rule_prefixes(rule):
    """Every key prefix a lifecycle rule applies to ('' is the whole bucket): Filter.Prefix,
    Filter.And.Prefix, the legacy top-level Prefix; a filter with none of them (empty, tags,
    sizes) covers every key."""
    f = rule.get("Filter")
    if f is None:
        return [rule.get("Prefix", "")]
    out = []
    if "Prefix" in f:
        out.append(f["Prefix"])
    if "And" in f:
        out.append(f["And"].get("Prefix", ""))
    return out or [""]


def expires_restic(rule):
    """True when an active rule could delete current objects at or under restic/."""
    if rule.get("Status") == "Disabled":
        return False
    exp = rule.get("Expiration") or {}
    if "Days" not in exp and "Date" not in exp:
        return False
    return any("restic/".startswith(p) or p.startswith("restic/") for p in rule_prefixes(rule))


# The rule matcher itself, against rules built to get past a naive one.
BAD_RULES = [
    {"Status": "Enabled", "Filter": {}, "Expiration": {"Days": 365}},
    {"Status": "Enabled", "Filter": {"Prefix": ""}, "Expiration": {"Days": 365}},
    {"Status": "Enabled", "Filter": {"Prefix": "re"}, "Expiration": {"Days": 365}},
    {"Status": "Enabled", "Filter": {"And": {"Prefix": "restic/", "Tags": [{"Key": "a", "Value": "b"}]}}, "Expiration": {"Days": 1}},
    {"Status": "Enabled", "Filter": {"Prefix": "restic/data/"}, "Expiration": {"Days": 1}},
    {"Status": "Enabled", "Filter": {"Tag": {"Key": "a", "Value": "b"}}, "Expiration": {"Date": "2030-01-01T00:00:00Z"}},
    {"Status": "Enabled", "Prefix": "", "Expiration": {"Days": 1}},
    {"Status": "Enabled", "Prefix": "restic/", "Expiration": {"Days": 1}},
]
GOOD_RULES = [
    {"Status": "Enabled", "Filter": {"Prefix": "_deleted/"}, "Expiration": {"Days": 90}},
    {"Status": "Disabled", "Filter": {}, "Expiration": {"Days": 1}},
    {"Status": "Enabled", "Filter": {}, "Expiration": {"ExpiredObjectDeleteMarker": True}},
    {"Status": "Enabled", "Filter": {}, "NoncurrentVersionExpiration": {"NoncurrentDays": 30}},
    {"Status": "Enabled", "Filter": {"Prefix": "restic/data/"}, "Transitions": [{"Days": 30, "StorageClass": "STANDARD_IA"}]},
]
check("the restic-expiry matcher flags all %d expiring rules that reach restic/ (empty filter, shorter prefix, And, legacy, tags) "
      "and none of %d harmless ones" % (len(BAD_RULES), len(GOOD_RULES)),
      all(expires_restic(r) for r in BAD_RULES) and not any(expires_restic(r) for r in GOOD_RULES),
      [r for r in BAD_RULES if not expires_restic(r)] + [r for r in GOOD_RULES if expires_restic(r)])
check("nothing in the lifecycle expires the restic repository, through any prefix, filter shape or legacy field",
      not [r["ID"] for r in lifecycle["Rules"] if expires_restic(r)], [r["ID"] for r in lifecycle["Rules"] if expires_restic(r)])

common_src = read("bin", "lib", "common.sh")
immich_src = read("bin", "lib", "immich-sync.sh")
m = re.search(r'--backup-dir "s3:\$\{S3_BUCKET\}/([^/$"]+/)', immich_src)
days_m = re.search(r"Lifecycle expires it after (\d+) days", immich_src)
doc_m = re.search(r"expire (\d+) days later", read("docs", "architecture.md"))
check("the graveyard's expiry in days is stated in immich-sync.sh and docs/architecture.md",
      bool(days_m and doc_m and days_m.group(1) == doc_m.group(1)), (days_m and days_m.group(1), doc_m and doc_m.group(1)))
grave = [r for r in lifecycle["Rules"] if m and m.group(1) in rule_prefixes(r)]
check("rclone's --backup-dir prefix (%s) has an Enabled lifecycle rule that expires after the documented %s days"
      % (m.group(1) if m else "?", days_m.group(1) if days_m else "?"),
      bool(m and days_m and grave) and all(r["Status"] == "Enabled" and str((r.get("Expiration") or {}).get("Days")) == days_m.group(1)
                                           for r in grave), grave)
rp = re.search(r':\s+"\$\{RESTIC_PREFIX:=([^}]+)\}"', common_src)
data_rules = [r for r in lifecycle["Rules"] if rp and (rp.group(1) + "/data/") in rule_prefixes(r)]
check("the lifecycle's restic data prefix is the default RESTIC_PREFIX (%s) plus /data/, in an Enabled rule" % (rp.group(1) if rp else "?"),
      bool(data_rules) and all(r["Status"] == "Enabled" for r in data_rules), lifecycle["Rules"])

env_src = read("config", "backup.env.example")
keys = re.findall(r':\s+"\$\{([A-Z0-9_]+):?=', common_src)
documented = set(re.findall(r"^#?\s*([A-Z][A-Z0-9_]+)=", env_src, re.M))
check("each of the %d defaults in load_config is documented in config/backup.env.example" % len(keys),
      bool(keys) and not (set(keys) - documented), sorted(set(keys) - documented))


def case_labels(text):
    """Every pattern word in a bash `case` arm: `a|b) ...` gives a and b."""
    out = set()
    for l in text.splitlines():
        mm = re.match(r"\s*([^\s()|]+(?:\|[^\s()|]+)*)\)", l)
        if mm:
            out.update(mm.group(1).split("|"))
    out.discard("*")
    return out


problems = []
services = sorted(glob.glob(os.path.join(ROOT, "systemd", "*.service")))
timers = sorted(glob.glob(os.path.join(ROOT, "systemd", "*.timer")))
if len(services) < 2 or len(timers) < 2:
    problems.append("found %d services and %d timers, expected at least 2 of each" % (len(services), len(timers)))
execs = 0
for unit in services:
    for l in open(unit):
        if not l.startswith("ExecStart="):
            continue
        argv = l.split("=", 1)[1].lstrip("-@+!:").split()
        exe, args = argv[0], argv[1:]
        execs += 1
        if not exe.startswith("/opt/s3-backup/"):
            problems.append("%s: %s is not under /opt/s3-backup/" % (os.path.basename(unit), exe))
            continue
        local = os.path.join(ROOT, exe[len("/opt/s3-backup/"):])
        if not (os.path.isfile(local) and os.access(local, os.X_OK)):
            problems.append("%s: %s is not an executable of this module" % (os.path.basename(unit), exe))
            continue
        labels = case_labels(open(local).read())
        for a in args:
            if a not in labels:
                problems.append("%s: argument %s is not accepted by %s (it accepts %s)" % (
                    os.path.basename(unit), a, os.path.basename(local), sorted(labels)))
check("every systemd ExecStart (%d) is an executable of this module under /opt/s3-backup/, and each argument is one the script accepts" % execs,
      not problems and execs >= 2, "\n".join(problems))
bad_t = []
for t in timers:
    stem = os.path.basename(t)[:-len(".timer")]
    um = re.search(r"^Unit=(.+)$", open(t).read(), re.M)
    unit = um.group(1).strip() if um else stem + ".service"
    if unit != stem + ".service":
        bad_t.append("%s triggers %s, not %s.service" % (os.path.basename(t), unit, stem))
    if not os.path.isfile(os.path.join(ROOT, "systemd", unit)):
        bad_t.append("%s: no unit file %s here" % (os.path.basename(t), unit))
check("every timer (%d) triggers the service of its own name, and that unit file exists (Unit= or the default)" % len(timers),
      not bad_t and bool(timers), "\n".join(bad_t))


def strict_mode(text):
    """True when the first set line turns on errexit, nounset and pipefail (in any spelling,
    e.g. set -euo pipefail or set -e -u -o pipefail) and nothing before it runs a command."""
    for line in text.splitlines():
        t = line.strip()
        if not t or t.startswith("#"):
            continue
        if not t.startswith("set "):
            return False  # a command runs before the shell is strict
        words = t.split()[1:]
        flags, opts, i = set(), set(), 0
        while i < len(words):
            w = words[i]
            if not w.startswith("-"):
                return False
            flags.update(w[1:])
            if w.endswith("o") and i + 1 < len(words):
                opts.add(words[i + 1])
                i += 1
            i += 1
        return {"e", "u"} <= flags and "pipefail" in opts
    return False


def strict_off(text):
    """(line number, statement) of every `set` that turns errexit, nounset or pipefail off."""
    out = []
    for n, code in code_lines(text):
        for stmt in re.split(r"[;&|(){}]+|&&|\|\|", code):
            w = stmt.split()
            if not w or w[0] != "set":
                continue
            i = 1
            while i < len(w):
                if w[i].startswith("+") and w[i] != "+o" and set(w[i][1:]) & {"e", "u"}:
                    out.append((n, stmt.strip()))
                if w[i] == "+o" and i + 1 < len(w) and w[i + 1] in ("pipefail", "errexit", "nounset"):
                    out.append((n, stmt.strip()))
                    i += 1
                i += 1
    return out


def toplevel_set(text):
    """(line number, line) of every `set` at column 0, i.e. one that runs when the file is sourced."""
    return [(n, c.strip()) for n, c in code_lines(text) if re.match(r"set\b", c)]


# The matchers against the spellings that slip past a first-line check.
check("the strict-mode matchers flag `set +o pipefail`, `set +eu`, `set +e; ...`, `|| set +u` and a top-level `set -a`, "
      "and accept `set -euo pipefail`",
      all(strict_off(s) for s in ("set +o pipefail", "set +eu +o pipefail", "x; set +e; y", "a || set +u", "  set +o errexit"))
      and not strict_off("set -euo pipefail\nset -a\nset +a") and toplevel_set("a\nset -a\n  set +a") == [(2, "set -a")]
      and strict_mode("set -e -u -o pipefail") and not strict_mode("set -eo pipefail") and not strict_mode("echo hi\nset -euo pipefail"))
# s3-backup's cleanup() turns errexit off on purpose, so that every cleanup step runs.
ALLOWED_OFF = {("s3-backup", "set +e")}
nopipe, turned_off, sourced_set = [], [], []
for p in glob.glob(os.path.join(ROOT, "bin", "s3-backup*")):
    text = open(p).read()
    if not strict_mode(text):
        nopipe.append(os.path.basename(p))
for p in bins:
    text = open(p).read()
    for n, stmt in strict_off(text):
        if (os.path.basename(p), stmt) not in ALLOWED_OFF:
            turned_off.append("%s:%d: %s" % (os.path.basename(p), n, stmt))
    if p.startswith(LIB + os.sep):
        sourced_set += ["%s:%d: %s" % (os.path.basename(p), n, c) for n, c in toplevel_set(text)]
check("every command in bin/ starts with set -e, -u and -o pipefail before running anything", not nopipe and bool(bins), nopipe)
check("no file in bin/ or bin/lib/ turns errexit, nounset or pipefail off again (only s3-backup's cleanup() does, on purpose), "
      "and no library runs `set` when sourced", not turned_off and not sourced_set, "\n".join(turned_off + sourced_set))

setup = read("bin", "s3-backup-setup-aws")
aws_files = sorted(glob.glob(os.path.join(ROOT, "aws", "*.json")))
PH = re.compile(r"\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b")
NOT_PLACEHOLDERS = {"STANDARD_IA"}   # an S3 storage class, not a template field


def json_strings(node):
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for k, v in node.items():
            yield from json_strings(k)
            yield from json_strings(v)
    elif isinstance(node, list):
        for v in node:
            yield from json_strings(v)


def placeholders(text):
    return sorted({m_ for s in json_strings(json.loads(text)) for m_ in PH.findall(s)} - NOT_PLACEHOLDERS)


check("the placeholder finder sees ACCOUNT_ID and BUCKET_NAME inside JSON strings and ignores STANDARD_IA and lower-case text",
      placeholders('{"a": ["arn:aws:s3:::BUCKET_NAME/*", {"aws:ResourceAccount": "ACCOUNT_ID"}], "c": "STANDARD_IA", "d": "s3_x"}') == ["ACCOUNT_ID", "BUCKET_NAME"])
# Run the real sed lines of s3-backup-setup-aws with dummy values and look at what they stage.
sed_lines = re.findall(r'^\s*(sed "s[/|][^"\n]*" "\$AWS_DIR/([\w.-]+)"\s*> "\$WORK/([\w.-]+)")', setup, re.M)
unsub = []
with tempfile.TemporaryDirectory() as d:
    for stmt, src, dst in sed_lines:
        rc, out, err = bash(stmt, {"AWS_DIR": os.path.join(ROOT, "aws"), "WORK": d, "BUCKET": "dummy-bucket", "SECRET_ARN": "arn:dummy"})
        if rc != 0:
            unsub.append("%s: sed failed: %s" % (src, err))
    staged = {src: os.path.join(d, dst) for _, src, dst in sed_lines}
    for f in aws_files:
        name = os.path.basename(f)
        need = placeholders(open(f).read())
        if not need:
            continue
        if name not in staged:
            unsub.append("%s: has %s but no sed line of s3-backup-setup-aws reads it as \"$AWS_DIR/%s\"" % (name, need, name))
        elif os.path.exists(staged[name]):
            left = placeholders(open(staged[name]).read())
            if left:
                unsub.append("%s: still has %s after the sed line" % (name, left))
check("every placeholder in aws/*.json (%s) is substituted by the sed line that reads that very file" %
      ", ".join(sorted({p_ for f in aws_files for p_ in placeholders(open(f).read())})),
      not unsub and len(sed_lines) >= 2, "\n".join(unsub) or "found %d sed lines" % len(sed_lines))


if PASS == 0:
    FAIL += 1
    print("FAIL no check ran")
print("\n%d passed, %d failed, %d skipped" % (PASS, FAIL, SKIP))
sys.exit(1 if FAIL else 0)
