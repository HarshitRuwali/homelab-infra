#!/usr/bin/env python3
"""Hypothesis properties for ansible code with generatable inputs.

Run from anywhere (needs docker; nothing is installed on the host):

    python3 -I ansible/tests/fix-properties-hypothesis-test.py

The host has no hypothesis, so on a missing import this script re-runs itself
in python:3.12-slim (as the calling user, no bytecode, deps in /tmp), mounting
the repository read-only. Inside the container it needs network for pip.

Properties:
  * prune_bytes (roles/docker_updates, bug #48: the first parser truncated, so
    "3.427GB" became 3426999999, and did not know TB or the `Total:` form):
    for every size Docker prints (`%.4g` of the value: 1.5GB, 12.35MB, 123.4kB,
    and whole numbers), in every unit and both summary-line formats, the parsed
    byte count is the exact decimal value; any line that does not end in B
    parses to 0. A fixed grid of every unit x prefix x mantissa runs as one
    explicit example (one bash call), then Hypothesis adds random lists. It
    does NOT cover prune_total_line (picking the summary out of a multi-line
    prune output) or the sum of both prunes: docker-updates-prune-test.py runs
    the whole rendered script for those.
  * the Alloy memory limit (roles/alloy_collector, perf #39): the role defaults
    keep the documented [96, 256] MiB bounds; for any host memory the auto limit
    is percent of it clamped to [min, max]; a fixed limit is used verbatim; the
    MemoryHigh drop-in is never below GOMEMLIMIT nor above twice it, never sets
    MemoryMax, and is written exactly when the limit is above zero.

Each property is also run against a deliberately broken variant (a mutation) and
must fail on it. A failure prints Hypothesis's falsifying example; runs are
derandomized, so the same input fails every time.
"""
import collections
import os
import pathlib
import re
import subprocess
import sys
import traceback

ANSIBLE = pathlib.Path(__file__).resolve().parent.parent
REPO = ANSIBLE.parent

try:
    import hypothesis  # noqa: F401
    import jinja2
    import yaml
except ImportError:
    if os.environ.get("FIXPROP_IN_CONTAINER"):
        sys.exit("hypothesis, jinja2 and pyyaml are missing even inside the container")
    cmd = [
        "docker", "run", "--rm", "--user", "%d:%d" % (os.getuid(), os.getgid()),
        "-e", "HOME=/tmp", "-e", "PYTHONDONTWRITEBYTECODE=1", "-e", "FIXPROP_IN_CONTAINER=1",
        "-e", "PYTHONPATH=/tmp/deps", "-e", "HYPOTHESIS_STORAGE_DIRECTORY=/tmp/hyp",
        "-v", "%s:/repo:ro" % REPO, "-w", "/repo", "python:3.12-slim", "sh", "-c",
        "pip install -q --disable-pip-version-check --target /tmp/deps hypothesis==6.170.32 pyyaml==6.0.4 jinja2==3.1.6 "
        "|| { echo 'could not install hypothesis, pyyaml and jinja2 in python:3.12-slim (is there network?)' >&2; exit 1; }; "
        "python3 -B ansible/tests/fix-properties-hypothesis-test.py",
    ]
    sys.exit(subprocess.call(cmd))

from decimal import Decimal  # noqa: E402

from hypothesis import HealthCheck, example, given, settings, strategies as st  # noqa: E402

failures = []
# derandomize: the same inputs every run. print_blob + a single reported bug: a failure prints
# the falsifying example and a blob that replays it.
SETTINGS = dict(max_examples=150, deadline=None, derandomize=True, print_blob=True, report_multiple_bugs=False,
                suppress_health_check=[HealthCheck.too_slow], database=None)
# The prune properties start one bash process per generated line, so they draw fewer lists;
# the explicit grid example below carries the exhaustive part.
PRUNE_SETTINGS = dict(SETTINGS, max_examples=15)


def env():
    e = jinja2.Environment(undefined=jinja2.StrictUndefined, keep_trailing_newline=True)
    e.filters["ternary"] = lambda c, a, b=None: a if c else b
    return e


def load_defaults(role):
    values = yaml.safe_load((ANSIBLE / "roles" / role / "defaults" / "main.yml").read_text())
    values["alloy_textfile_dir"] = "/tmp/textfile"
    e = env()
    for _ in range(3):
        for k, v in list(values.items()):
            if isinstance(v, str) and "{{" in v:
                try:
                    values[k] = e.from_string(v).render(**values)
                except jinja2.UndefinedError:
                    pass
    return values


def prop(name, fn):
    try:
        fn()
        print("ok   ", name)
    except Exception as ex:  # the traceback carries Hypothesis's falsifying example (an exception note)
        failures.append(name)
        print("FAIL ", name, "\n", "".join(traceback.format_exception(type(ex), ex, ex.__traceback__))[-2500:])


# --------------------------------------------------------------------------
# prune_bytes
# --------------------------------------------------------------------------
def prune_bytes_def(mutate=None):
    text = env().from_string((ANSIBLE / "roles/docker_updates/templates/fleet-docker-update.sh.j2").read_text()).render(
        inventory_hostname="h", **load_defaults("docker_updates"))
    m = re.search(r"^prune_bytes\(\) \{\n.*?^\}\n", text, re.S | re.M)
    assert m, "prune_bytes() not found in the rendered script"
    body = m.group(0)
    return mutate(body) if mutate else body


def parse_all(func, lines):
    script = func + '\nwhile IFS= read -r l; do printf "%s\\n" "$(prune_bytes "$l")"; done\n'
    out = subprocess.run(["bash", "-c", script], input="\n".join(lines) + "\n", capture_output=True, text=True,
                         check=True).stdout
    got = out.split("\n")[:-1]
    assert len(got) == len(lines), "prune_bytes produced %d outputs for %d lines" % (len(got), len(lines))
    return got


UNITS = {"B": 1, "kB": 10**3, "MB": 10**6, "GB": 10**9, "TB": 10**12}
PREFIXES = ["Total reclaimed space: ", "Total:\t", "Total: ", ""]
PREFIX = st.sampled_from(PREFIXES)
# Docker prints "%.4g" of the scaled value: the mantissas below are what it prints, not what a
# generator that only knows integers and three decimals would produce.
DOCKER_MANTISSAS = ["0", "1", "1.5", "7.1", "10", "12.35", "99.99", "100", "123.4", "3.427", "999", "999.9", "1.001", "2.5"]
GRID = [(pre, m, u) for u in UNITS for pre in PREFIXES
        for m in (["0", "1", "12", "123", "999"] if u == "B" else DOCKER_MANTISSAS)]
CLASSES = collections.Counter()


def size_class(unit, text):
    if unit == "B":
        return "B"
    return {0: "whole", 1: "1 decimal", 2: "2 decimals", 3: "3 decimals"}[len(text.partition(".")[2])]


@st.composite
def sizes(draw):
    unit = draw(st.sampled_from(sorted(UNITS)))
    if unit == "B":
        text = str(draw(st.integers(0, 999)))
    else:
        kind = draw(st.sampled_from(["whole", "docker", "padded"]))
        if kind == "whole":
            text = str(draw(st.integers(0, 999)))
        elif kind == "docker":  # %.4g, as Docker's HumanSize prints it
            text = "%.4g" % draw(st.floats(1, 999.9, allow_nan=False))
        else:  # exactly three decimals, which an earlier generator produced
            text = "%d.%03d" % (draw(st.integers(0, 999)), draw(st.integers(0, 999)))
    CLASSES[size_class(unit, text)] += 1
    CLASSES["unit " + unit] += 1
    return draw(PREFIX), text, unit


def make_parse_property(func):
    @settings(**PRUNE_SETTINGS)
    @example(GRID)
    @given(st.lists(sizes(), min_size=1, max_size=30))
    def p(cases):
        lines = [pre + t + u for pre, t, u in cases]
        got = parse_all(func, lines)
        for (pre, t, u), line, out in zip(cases, lines, got):
            want = int(Decimal(t) * UNITS[u])
            assert out == str(want), "prune_bytes(%r) = %r, want %d" % (line, out, want)
    return p


GARBAGE = ["", " ", "garbage", "Total reclaimed space: ", "Total:", "3 bytes", "12.5 kb", "1.5 GiBx", "TB ", "kB5",
           "Total reclaimed space: 12", "-"]


def make_garbage_property(func):
    @settings(**PRUNE_SETTINGS)
    @example(GARBAGE)
    @given(st.lists(st.text(alphabet=st.characters(min_codepoint=32, max_codepoint=126), max_size=30)
                    .filter(lambda s: not s.endswith("B")), min_size=1, max_size=20))
    def p(lines):
        for line, out in zip(lines, parse_all(func, lines)):
            assert out == "0", "prune_bytes(%r) = %r, want 0" % (line, out)
    return p


def three_decimals_only(body):
    """A parser that reads the digits after the point as thousandths: exact for 3.427GB, 1005000000 for 1.5GB."""
    body = body.replace("awk '", "awk 'function v(s, a, f) { split(s, a, \".\"); f = a[2] + 0; return a[1] * 1000 + f }\n", 1)
    return re.sub(r"\$0 \* (\d+)", lambda m: "v($0) * %d" % (int(m.group(1)) // 1000), body)


good = prune_bytes_def()
prop("prune_bytes is exact for every unit and both summary formats", make_parse_property(good))
prop("prune_bytes is 0 for a line that is not a size", make_garbage_property(good))

# The generator must reach every class (a property over inputs it never draws proves nothing).
missing = [] if failures else [c for c in ("B", "whole", "1 decimal", "2 decimals", "3 decimals") + tuple("unit " + u for u in UNITS)
           if CLASSES[c] == 0]
if missing:
    failures.append("generator never produced: %s" % missing)
    print("FAIL  generator never produced", missing)
else:
    print("ok    generator produced every size class:", dict(sorted(CLASSES.items())))

# The properties must be able to fail: each mutant is a parser with a bug the grid must expose.
MUTANTS = {
    "printf %d (truncation, the pre-fix parser)": prune_bytes_def(lambda b: b.replace('"%.0f"', '"%d"')),
    "no TB branch": prune_bytes_def(lambda b: re.sub(r"\n\s*/TB\$/.*", "", b)),
    "exact only for three decimals (1.5GB read as 1005000000)": prune_bytes_def(three_decimals_only),
    "kB read as 1024": prune_bytes_def(lambda b: re.sub(r"(/kB\$/ \{printf \"%\.0f\", \$0 \* )1000", r"\g<1>1024", b)),
}
for label, body in MUTANTS.items():
    assert body != good, "mutation %r changed nothing" % label
    try:
        make_parse_property(body)()
        failures.append("mutation not caught: " + label)
        print("FAIL  mutation not caught:", label)
    except AssertionError:
        print("ok    mutation caught:", label)
try:
    make_garbage_property(prune_bytes_def(lambda b: b.replace("{print 0}", "{print 1}")))()
    failures.append("mutation not caught: garbage parses to 1")
    print("FAIL  mutation not caught: garbage parses to 1")
except AssertionError:
    print("ok    mutation caught: garbage parses to 1")


# --------------------------------------------------------------------------
# Alloy memory limit
# --------------------------------------------------------------------------
tasks = yaml.safe_load((ANSIBLE / "roles/alloy_collector/tasks/main.yml").read_text())
EXPR = next(t for t in tasks if t.get("name") == "Resolve the Alloy memory limit")[
    "ansible.builtin.set_fact"]["alloy_gomemlimit_effective_mib"]
DROPIN_TASK = next(t for t in tasks if t.get("name") == "Cap Alloy memory softly with MemoryHigh")
DROPIN = DROPIN_TASK["ansible.builtin.copy"]["content"]
WHEN = DROPIN_TASK["when"]
BASE = load_defaults("alloy_collector")
DOCUMENTED_BOUNDS = (96, 256)  # MiB, as the role's docs and perf #39 state them


def effective(memtotal, **over):
    v = dict(BASE)
    v.update(over)
    v["alloy_memtotal"] = {"stdout": str(memtotal)}
    return int(env().from_string(EXPR).render(**v).strip())


def dropin_text(limit):
    v = dict(BASE, alloy_gomemlimit_effective_mib=limit, alloy_env_path="/etc/default/alloy")
    return env().from_string(DROPIN).render(**v)


def memory_high(limit):
    return int(re.search(r"MemoryHigh=(\d+)M", dropin_text(limit)).group(1))


def bounds_are_documented():
    got = (BASE["alloy_gomemlimit_min_mib"], BASE["alloy_gomemlimit_max_mib"])
    assert got == DOCUMENTED_BOUNDS, "role bounds are %r MiB, documented %r" % (got, DOCUMENTED_BOUNDS)


@settings(**SETTINGS)
@example(0)
@example(1)
@example(799)
@example(800)
@example(2141)
@example(2142)
@given(st.integers(0, 4_000_000))
def auto_limit_is_clamped_percent(mem):
    got = effective(mem)
    want = min(max(mem * BASE["alloy_gomemlimit_percent"] // 100, BASE["alloy_gomemlimit_min_mib"]),
               BASE["alloy_gomemlimit_max_mib"])
    assert got == want, "auto limit for %d MiB = %d, want %d" % (mem, got, want)
    assert BASE["alloy_gomemlimit_min_mib"] <= got <= BASE["alloy_gomemlimit_max_mib"]


@settings(**SETTINGS)
@example(0, 0)
@example(160, 4096)
@given(st.integers(0, 100_000), st.integers(0, 4_000_000))
def fixed_limit_is_verbatim(n, mem):
    assert effective(mem, alloy_gomemlimit_mib=n) == n


@settings(**SETTINGS)
@example(1)
@example(96)
@example(256)
@given(st.integers(1, 100_000))
def memory_high_never_below_gomemlimit(limit):
    text = dropin_text(limit)
    high = memory_high(limit)
    assert high >= limit, "MemoryHigh=%dM is below GOMEMLIMIT=%dMiB" % (high, limit)
    assert high <= 2 * limit, "MemoryHigh=%dM is not a soft ceiling just above %dMiB" % (high, limit)
    assert "MemoryMax" not in text, "the drop-in sets MemoryMax, which would kill Alloy instead of throttling it"


@settings(**SETTINGS)
@example(0)
@example(1)
@given(st.integers(0, 100_000))
def dropin_written_only_above_zero(limit):
    got = env().from_string("{{ %s }}" % WHEN).render(alloy_gomemlimit_effective_mib=limit)
    assert got == str(limit > 0), "drop-in `when: %s` is %s for a limit of %d" % (WHEN, got, limit)


prop("the role keeps the documented memory bounds", bounds_are_documented)
prop("auto limit is percent of memory clamped to [min, max]", auto_limit_is_clamped_percent)
prop("a fixed limit is used verbatim, 0 included", fixed_limit_is_verbatim)
prop("MemoryHigh is at least GOMEMLIMIT, at most twice it, and there is no MemoryMax", memory_high_never_below_gomemlimit)
prop("the MemoryHigh drop-in is written exactly when the limit is above zero", dropin_written_only_above_zero)


def mutate_global(name, new, target, label):
    """Run `target` with module global `name` replaced; it must fail."""
    old = globals()[name]
    assert new != old, "mutation %r changed nothing" % label
    globals()[name] = new
    try:
        target()
        failures.append("mutation not caught: " + label)
        print("FAIL  mutation not caught:", label)
    except AssertionError:
        print("ok    mutation caught:", label)
    finally:
        globals()[name] = old


mutate_global("EXPR", EXPR.replace("alloy_gomemlimit_max_mib | int] | min", "99999999] | min"), auto_limit_is_clamped_percent, "auto limit without the max clamp")
mutate_global("EXPR", EXPR.replace("alloy_gomemlimit_min_mib | int] | max", "0] | max"), auto_limit_is_clamped_percent, "auto limit without the min clamp")
mutate_global("DROPIN", DROPIN + "      MemoryMax={{ alloy_gomemlimit_effective_mib }}M\n", memory_high_never_below_gomemlimit, "drop-in sets MemoryMax")
mutate_global("WHEN", WHEN.replace("> 0", ">= 0"), dropin_written_only_above_zero, "drop-in written for a limit of 0")
mutate_global("WHEN", WHEN.replace("> 0", "> 1"), dropin_written_only_above_zero, "drop-in not written for a limit of 1")
mutate_global("BASE", dict(BASE, alloy_memory_high_percent=90), memory_high_never_below_gomemlimit, "MemoryHigh below GOMEMLIMIT")
mutate_global("BASE", dict(BASE, alloy_memory_high_percent=250), memory_high_never_below_gomemlimit, "MemoryHigh above twice GOMEMLIMIT")
mutate_global("BASE", dict(BASE, alloy_gomemlimit_max_mib=4096), bounds_are_documented, "max bound raised to 4096")
mutate_global("BASE", dict(BASE, alloy_gomemlimit_min_mib=1), bounds_are_documented, "min bound lowered to 1")

if failures:
    print("FAIL:", failures)
    sys.exit(1)
print("ok: fix-properties-hypothesis-test")
