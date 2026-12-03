#!/usr/bin/env python3
"""Property and exhaustive checks for s3-backup.

Each check encodes the general property that a fixed bug violated, or an
invariant the module relies on without stating it:

  - restic retention (bug: `forget` grouped by host and tags, every snapshot
    carries a unique date tag, so nothing was ever deleted): the exact `forget`
    arguments restic_retention builds are run by a REAL restic against a real
    repository holding snapshots from several path sets, hosts and tags.
  - RCLONE_COMPARE (bug: one HEAD per object per night): every accepted value
    maps to its own rclone comparison flag, and every other string is refused
    at config load.
  - dump completeness (bug: a truncated dump is valid gzip and valid SQL):
    every proper prefix of a dump, plain and gzipped, is rejected; a complete
    dump is accepted whatever trailer the dump tool appends within the last 20
    lines; verify_dump removes whatever it rejects.
  - prune_staging (bug: plain and legacy .gz dumps must age out together):
    against a model over random file sets and modification times.
  - docker rm -v (bug: scratch database volumes survived the drill): every
    docker rm in bin/ carries -v and every container the drill starts is
    registered for that cleanup.
  - cross-file invariants: the S3 lifecycle prefixes are the prefixes the code
    writes, every default in load_config is in the config template, every
    systemd ExecStart exists, every command runs under pipefail.

Needs python3, bash and (for the retention check) docker with the restic image
the runner is built from. Nothing is installed on the host and nothing outside
a temporary directory is written.

    python3 -I tests/properties-test.py        # from s3-backup/

S3_BACKUP_DIR=<dir> tests another copy of the module, which is how the checks
were tried against deliberate breakage. NO_DOCKER=1 skips the restic check.
"""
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

PASS = FAIL = 0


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

KEEP = {"daily": 7, "weekly": 4, "monthly": 6, "yearly": 1}


def restic_image():
    m = re.search(r"^ARG RESTIC_VERSION=(\S+)", read("docker", "Dockerfile"), re.M)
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
    print("  skipped (NO_DOCKER)")
else:
    img = restic_image()
    if subprocess.run(["docker", "image", "inspect", img], capture_output=True).returncode != 0:
        subprocess.run(["docker", "pull", "-q", img], capture_output=True)
    # Snapshot times, newest first. 10 daily, 8 daily a few weeks back, one a
    # month for 5 months, then two from earlier years. Everything older than 15
    # days was taken before Nextcloud was enabled, so it covers a different path
    # set: grouping by paths would keep that group on its own policy.
    base_days = list(range(0, 10)) + list(range(20, 28)) + [30 * m for m in range(3, 8)] + [500, 900]
    scen = []
    for i, days in enumerate(base_days):
        t = "%s 01:30:00" % (__import__("datetime").date(2026, 12, 3) - __import__("datetime").timedelta(days=days)).isoformat()
        paths = "/w/data/a /w/data/b" if days < 15 else "/w/data/a"
        scen.append((t, "host1", "s3-backup-automation,run-%d" % days, paths, "own"))
    scen.append(("2026-01-05 01:30:00", "other-host", "s3-backup-automation,run-x", "/w/data/a", "foreign-host"))
    scen.append(("2026-01-06 01:30:00", "host1", "manual", "/w/data/a", "foreign-tag"))
    with tempfile.TemporaryDirectory() as d:
        os.chmod(d, 0o777)
        with open(os.path.join(d, "scenario"), "w") as fh:
            for t, host, tags, paths, _ in scen:
                fh.write("%s|%s|%s|%s\n" % (t, host, tags, paths))
        with open(os.path.join(d, "args"), "wb") as fh:
            fh.write(retention_args())
        inner = r"""
set -eu
export RESTIC_REPOSITORY=/w/repo RESTIC_PASSWORD=property-test-only RESTIC_CACHE_DIR=/tmp/c HOME=/tmp
mkdir -p /w/data/a /w/data/b; echo a > /w/data/a/f; echo b > /w/data/b/f
restic init -q >/dev/null
while IFS='|' read -r t host tags paths; do
  # shellcheck disable=SC2086
  restic backup -q --time "$t" --host "$host" --tag "$tags" $paths >/dev/null
done < /w/scenario
restic snapshots --json > /w/before.json
xargs -0 restic < /w/args > /w/forget.out 2>&1
restic snapshots --json > /w/after.json
"""
        p = subprocess.run(["docker", "run", "--rm", "--user", "%d:%d" % (os.getuid(), os.getgid()),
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
            ob, oa = [s for s in before if own(s)], [s for s in after if own(s)]
            limit = sum(KEEP.values())
            check("the scenario has more own snapshots than the policy keeps (%d > %d)" % (len(ob), limit), len(ob) > limit)
            check("retention removed some (%d -> %d)" % (len(ob), len(oa)), len(oa) < len(ob))
            check("and keeps at most daily+weekly+monthly+yearly = %d" % limit, len(oa) <= limit, "kept %d" % len(oa))
            newest7 = sorted(ob, key=lambda s: s["time"], reverse=True)[:7]
            kept_ids = {s["id"] for s in oa}
            check("the 7 newest snapshots are all kept", all(s["id"] in kept_ids for s in newest7))
            after_ids = {s["id"] for s in after}
            check("another host's snapshot is untouched",
                  all(s["id"] in after_ids for s in before if s.get("hostname") == "other-host"))
            check("a snapshot without the s3-backup-automation tag is untouched",
                  all(s["id"] in after_ids for s in before if "s3-backup-automation" not in (s.get("tags") or [])))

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

# ---------------------------------------------------------------------------
print("== dump completeness: no truncated dump is accepted, no complete one refused ==", flush=True)

PG_MARK = "-- PostgreSQL database cluster dump complete"
MY_MARK = "-- Dump completed on 2026-12-03  1:30:00"
rnd = random.Random(20261203)


def body_lines(n):
    return ["INSERT INTO t VALUES (%d, '%s');" % (i, "".join(rnd.choice("abcdef") for _ in range(20))) for i in range(n)]


def trailers(k):
    pool = ["", "\\unrestrict AbC123", "--", "", "SET x = 1;"]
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
    def complete(path):
        rc, out, err = bash('source "$LIB/common.sh"; dump_complete "$F" && echo yes || echo no', {"F": path})
        return out.strip() == "yes"

    # trailer length: the marker must be within the last 20 lines
    wrong = []
    for mark in (PG_MARK, MY_MARK):
        for k in range(0, 26):
            for ext in (".sql", ".sql.gz"):
                p = os.path.join(d, "t%d%s" % (k, ext))
                write_dump(p, ["-- header"] + body_lines(60) + [mark] + trailers(k))
                if complete(p) != (k <= 19):
                    wrong.append("%s, %d trailing lines, %s: got %s" % (mark[:22], k, ext, not (k <= 19)))
    check("a complete dump is accepted iff its marker is within the last 20 lines (0..25 trailing lines, both formats, both tools)",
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

bins = [p for p in sorted(glob.glob(os.path.join(ROOT, "bin", "*")) + glob.glob(os.path.join(LIB, "*"))) if os.path.isfile(p)]
rm_bad, run_bad = [], []
for p in bins:
    lines = open(p, encoding="utf-8").read().splitlines()
    for n, line in enumerate(lines):
        code = line.split("#")[0]
        if re.search(r"\bdocker rm\b", code) and not re.search(r"docker rm +-[a-z]*v", code):
            rm_bad.append("%s:%d: %s" % (os.path.basename(p), n + 1, line.strip()))
        if re.search(r"\bdocker run\b", code) and "--rm" not in code:
            prev = next((lines[i] for i in range(n - 1, -1, -1) if lines[i].strip() and not lines[i].lstrip().startswith("#")), "")
            if "SCRATCH+=(" not in prev:
                run_bad.append("%s:%d: %s" % (os.path.basename(p), n + 1, line.strip()))
check("every `docker rm` in bin/ passes -v (no anonymous volume left behind)", not rm_bad, "\n".join(rm_bad))
check("every `docker run` without --rm is registered in SCRATCH on the line before, so the EXIT cleanup removes it", not run_bad, "\n".join(run_bad))
drill = read("bin", "s3-backup-restore-drill")
check("the drill's cleanup is an EXIT trap that loops over SCRATCH with rm -fv",
      re.search(r'for c in "\$\{SCRATCH\[@\]:-\}"; do .*docker rm -fv "\$c"', drill) and "trap cleanup EXIT" in drill)

# ---------------------------------------------------------------------------
print("== cross-file invariants ==", flush=True)

lifecycle = json.loads(read("aws", "lifecycle.json"))
prefixes = {r["ID"]: r.get("Filter", {}).get("Prefix") for r in lifecycle["Rules"]}
common_src = read("bin", "lib", "common.sh")
immich_src = read("bin", "lib", "immich-sync.sh")
m = re.search(r'--backup-dir "s3:\$\{S3_BUCKET\}/([^/$"]+/)', immich_src)
check("rclone's --backup-dir prefix (%s) is the prefix the lifecycle expires" % (m.group(1) if m else "?"),
      bool(m) and m.group(1) in prefixes.values(), prefixes)
rp = re.search(r':\s+"\$\{RESTIC_PREFIX:=([^}]+)\}"', common_src).group(1)
check("the lifecycle's restic data prefix is the default RESTIC_PREFIX (%s) plus /data/" % rp,
      (rp + "/data/") in prefixes.values(), prefixes)
expired = [r for r in lifecycle["Rules"] if r.get("Filter", {}).get("Prefix") == "restic/"
           and "Expiration" in r]
check("nothing in the lifecycle expires the restic repository itself", not expired)
for r in lifecycle["Rules"]:
    if r.get("Filter", {}).get("Prefix", "").startswith("restic/"):
        check("lifecycle rule %s does not expire current objects under the restic prefix" % r["ID"], "Expiration" not in r)

env_src = read("config", "backup.env.example")
keys = re.findall(r':\s+"\$\{([A-Z0-9_]+):?=', common_src)
documented = set(re.findall(r"^#?\s*([A-Z][A-Z0-9_]+)=", env_src, re.M))
check("each of the %d defaults in load_config is documented in config/backup.env.example" % len(keys),
      not (set(keys) - documented), sorted(set(keys) - documented))

missing = []
for unit in sorted(glob.glob(os.path.join(ROOT, "systemd", "*.service"))):
    for l in open(unit):
        if l.startswith("ExecStart="):
            exe = l.split("=", 1)[1].split()[0]
            local = os.path.join(ROOT, exe.replace("/opt/s3-backup/", "", 1))
            if not (os.path.isfile(local) and os.access(local, os.X_OK)):
                missing.append("%s: %s" % (os.path.basename(unit), exe))
check("every systemd ExecStart is an executable file in this module", not missing, "\n".join(missing))
timers = glob.glob(os.path.join(ROOT, "systemd", "*.timer"))
bad_t = [t for t in timers if not os.path.isfile(os.path.join(ROOT, "systemd", re.search(r"^Unit=(.+)$", open(t).read(), re.M).group(1)))]
check("every timer's Unit= is a unit file here", not bad_t, bad_t)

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


nopipe = [os.path.basename(p) for p in glob.glob(os.path.join(ROOT, "bin", "s3-backup*"))
          if not strict_mode(open(p).read())]
check("every command in bin/ starts with set -e, -u and -o pipefail before running anything", not nopipe, nopipe)

setup = read("bin", "s3-backup-setup-aws")
unsub = []
for f in glob.glob(os.path.join(ROOT, "aws", "*.json")):
    for ph in sorted(set(re.findall(r"\b(BUCKET_NAME|SECRET_ARN)\b", open(f).read()))):
        if not re.search(r"sed [\"'][^\"']*%s[^\"']*[\"'][^\n]*%s" % (ph, re.escape(os.path.basename(f))), setup):
            unsub.append("%s: %s" % (os.path.basename(f), ph))
check("every placeholder in aws/*.json is substituted by s3-backup-setup-aws before use", not unsub, "\n".join(unsub))

print("\n%d passed, %d failed" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
