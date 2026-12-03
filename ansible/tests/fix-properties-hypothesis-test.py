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
    for every size Docker can print, in every unit and both summary-line
    formats, the parsed byte count is the exact decimal value; any line that
    does not end in B parses to 0.
  * the Alloy memory limit (roles/alloy_collector, perf #39): for any host
    memory the auto limit is percent of it clamped to [min, max]; it never
    decreases when memory grows; a fixed limit is used verbatim; and the
    MemoryHigh drop-in is never below GOMEMLIMIT and never MemoryMax.
"""
import os
import pathlib
import re
import subprocess
import sys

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
        "pip install -q --disable-pip-version-check --target /tmp/deps hypothesis pyyaml jinja2 >/dev/null 2>&1 "
        "&& python3 -B ansible/tests/fix-properties-hypothesis-test.py",
    ]
    sys.exit(subprocess.call(cmd))

from decimal import Decimal  # noqa: E402

from hypothesis import HealthCheck, given, settings, strategies as st  # noqa: E402

failures = []
SETTINGS = dict(max_examples=150, deadline=None, derandomize=True,
                suppress_health_check=[HealthCheck.too_slow], database=None)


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
    except Exception as ex:  # hypothesis raises the falsifying example
        failures.append(name)
        print("FAIL ", name, "\n", str(ex)[:1500])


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
    return out.split("\n")[:-1]


UNITS = {"B": 1, "kB": 10**3, "MB": 10**6, "GB": 10**9, "TB": 10**12}
PREFIX = st.sampled_from(["Total reclaimed space: ", "Total:\t", "Total: ", ""])


@st.composite
def sizes(draw):
    unit = draw(st.sampled_from(sorted(UNITS)))
    if unit == "B":
        text = str(draw(st.integers(0, 999)))
    else:  # Docker prints at most three decimals below 1000 of a unit
        whole = draw(st.integers(0, 999))
        frac = draw(st.integers(0, 999))
        text = "%d.%03d" % (whole, frac) if draw(st.booleans()) else str(whole)
    return draw(PREFIX), text, unit


def make_parse_property(func):
    @settings(**SETTINGS)
    @given(st.lists(sizes(), min_size=1, max_size=40))
    def p(cases):
        lines = [pre + t + u for pre, t, u in cases]
        got = parse_all(func, lines)
        for (pre, t, u), line, out in zip(cases, lines, got):
            want = int(Decimal(t) * UNITS[u])
            assert out == str(want), "prune_bytes(%r) = %r, want %d" % (line, out, want)
    return p


def make_garbage_property(func):
    @settings(**SETTINGS)
    @given(st.lists(st.text(alphabet=st.characters(min_codepoint=32, max_codepoint=126), max_size=30)
                    .filter(lambda s: not s.endswith("B")), min_size=1, max_size=20))
    def p(lines):
        for line, out in zip(lines, parse_all(func, lines)):
            assert out == "0", "prune_bytes(%r) = %r, want 0" % (line, out)
    return p


good = prune_bytes_def()
prop("prune_bytes is exact for every unit and both summary formats", make_parse_property(good))
prop("prune_bytes is 0 for a line that is not a size", make_garbage_property(good))

# The property must be able to fail: the pre-fix parser truncated with %d.
truncating = prune_bytes_def(lambda b: b.replace('"%.0f"', '"%d"'))
try:
    make_parse_property(truncating)()
    failures.append("mutation: truncating prune_bytes (%d) was NOT caught")
    print("FAIL  mutation %d not caught")
except AssertionError:
    print("ok    mutation caught: printf %d (truncation)")
no_tb = prune_bytes_def(lambda b: re.sub(r"\n\s*/TB\$/.*", "", b))
try:
    make_parse_property(no_tb)()
    failures.append("mutation: prune_bytes without TB was NOT caught")
    print("FAIL  mutation no-TB not caught")
except AssertionError:
    print("ok    mutation caught: no TB branch")


# --------------------------------------------------------------------------
# Alloy memory limit
# --------------------------------------------------------------------------
tasks = yaml.safe_load((ANSIBLE / "roles/alloy_collector/tasks/main.yml").read_text())
EXPR = next(t for t in tasks if t.get("name") == "Resolve the Alloy memory limit")[
    "ansible.builtin.set_fact"]["alloy_gomemlimit_effective_mib"]
DROPIN = next(t for t in tasks if t.get("name") == "Cap Alloy memory softly with MemoryHigh")[
    "ansible.builtin.copy"]["content"]
BASE = load_defaults("alloy_collector")


def effective(memtotal, **over):
    v = dict(BASE)
    v.update(over)
    v["alloy_memtotal"] = {"stdout": str(memtotal)}
    return int(env().from_string(EXPR).render(**v).strip())


def memory_high(limit):
    v = dict(BASE, alloy_gomemlimit_effective_mib=limit, alloy_env_path="/etc/default/alloy")
    return int(re.search(r"MemoryHigh=(\d+)M", env().from_string(DROPIN).render(**v)).group(1))


@settings(**SETTINGS)
@given(st.integers(0, 4_000_000))
def auto_limit_is_clamped_percent(mem):
    got = effective(mem)
    want = min(max(mem * BASE["alloy_gomemlimit_percent"] // 100, BASE["alloy_gomemlimit_min_mib"]),
               BASE["alloy_gomemlimit_max_mib"])
    assert got == want, "auto limit for %d MiB = %d, want %d" % (mem, got, want)
    assert BASE["alloy_gomemlimit_min_mib"] <= got <= BASE["alloy_gomemlimit_max_mib"]


@settings(**SETTINGS)
@given(st.integers(0, 4_000_000), st.integers(0, 4_000_000))
def auto_limit_is_monotonic(a, b):
    lo, hi = sorted((a, b))
    assert effective(lo) <= effective(hi), "limit fell when memory grew from %d to %d MiB" % (lo, hi)


@settings(**SETTINGS)
@given(st.integers(0, 100_000), st.integers(0, 4_000_000))
def fixed_limit_is_verbatim(n, mem):
    assert effective(mem, alloy_gomemlimit_mib=n) == n


@settings(**SETTINGS)
@given(st.integers(1, 100_000))
def memory_high_never_below_gomemlimit(limit):
    high = memory_high(limit)
    assert high >= limit, "MemoryHigh=%dM is below GOMEMLIMIT=%dMiB" % (high, limit)
    assert high <= 2 * limit, "MemoryHigh=%dM is not a soft ceiling just above %dMiB" % (high, limit)


prop("auto limit is percent of memory clamped to [min, max]", auto_limit_is_clamped_percent)
prop("auto limit never decreases as memory grows", auto_limit_is_monotonic)
prop("a fixed limit is used verbatim, 0 included", fixed_limit_is_verbatim)
prop("MemoryHigh is at least GOMEMLIMIT and at most twice it", memory_high_never_below_gomemlimit)
BASE_GOOD = dict(BASE)

# The properties must be able to fail.
for label, patch, target in (
        ("auto limit without the max clamp", lambda: EXPR.replace("alloy_gomemlimit_max_mib | int] | min", "99999999] | min"), auto_limit_is_clamped_percent),
        ("auto limit without the min clamp", lambda: EXPR.replace("alloy_gomemlimit_min_mib | int] | max", "0] | max"), auto_limit_is_clamped_percent),
):
    original = EXPR
    EXPR = patch()
    assert EXPR != original, "mutation %r changed nothing" % label
    try:
        target()
        failures.append("mutation not caught: " + label)
        print("FAIL  mutation not caught:", label)
    except AssertionError:
        print("ok    mutation caught:", label)
    EXPR = original

original_percent = BASE["alloy_memory_high_percent"]
BASE["alloy_memory_high_percent"] = 90
try:
    memory_high_never_below_gomemlimit()
    failures.append("mutation not caught: MemoryHigh below GOMEMLIMIT")
    print("FAIL  mutation not caught: MemoryHigh below GOMEMLIMIT")
except AssertionError:
    print("ok    mutation caught: MemoryHigh below GOMEMLIMIT")
BASE["alloy_memory_high_percent"] = original_percent

if failures:
    print("FAIL:", failures)
    sys.exit(1)
print("ok: fix-properties-hypothesis-test")
