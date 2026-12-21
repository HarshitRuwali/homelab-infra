"""Property tests for the model queue: the general rule behind each fixed bug, plus the
module's implicit invariants.

Fixed bugs (PR #43), each checked as the property it violated:

  * a failing upstream surfaced as HTTP 500 and could hold a gate slot: every upstream
    failure mode, gated or not, has its own exact status (refused, closed and garbled are
    502, silent is 504), each stub is shown to have run once per request, and the gate
    ends idle;
  * a handler cancelled while releasing leaked its slot and never woke the waiters: a
    cancel at every point of ``release`` leaves the gate idle and the next waiter admitted;
  * the body limit was 1 GiB regardless of configuration: a body of at most the limit is
    relayed, one byte more is 413 and never reaches the upstream;
  * the proxy token reached the upstream, and an unset token must not change forwarding:
    with a token only the exact bearer value passes on every path and method;
  * the default upstream was the embeddings port: proxy, plugin and installer defaults
    agree and are the llama-server port;
  * re-running install.sh narrowed the bind: for every combination of installed unit and
    environment, environment beats the unit, which beats the default, and a second run
    changes nothing; an upstream URL with the characters install.sh escapes is verbatim.

Implicit invariants:

  * tool-schema cleaning leaves no grammar-hostile keyword at any walked schema position,
    leaves parameter names and data positions (enum, default, const) alone, counts
    exactly, is idempotent, and always ends with an object schema that has properties;
  * the reasoning off-switch only ever adds ``reasoning_effort: "none"``, an explicit
    ``reasoning_effort`` always wins, and it is idempotent;
  * a body the proxy does not rewrite reaches the upstream byte for byte on every path,
    and the embeddings path is never rewritten even when the body carries tools;
  * a rewritten body reaches the upstream exactly as the two pure functions produce it,
    and the status counters grow by exactly what was rewritten;
  * the gate never runs two models at once, never lets a later request overtake an
    earlier waiter for another model, and always returns to idle (random arrival, hold
    and cancel schedules), including after an acquire timeout;
  * every path whose body is cleaned is a path whose model is parsed.

Known violations: defects this file found in the shipped code that are recorded, not fixed
(KNOWN_VIOLATIONS below). Each is reproduced on every run and the run fails with "no longer a
violation: remove it" once the code is fixed. The generators still reach them: a generated
input that hits one must show the recorded misbehaviour exactly, and the rest of its
checks run on the input with the offending part neutralised.

Hypothesis runs derandomized, so a run is the same every time; a failure prints the
traceback with the falsifying example.

Run (needs ``aiohttp`` and ``hypothesis``; it is picked up by the ``tests/test_*.py`` loop):

    docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp -e PYTHONDONTWRITEBYTECODE=1 \
      -v "$PWD":/w -w /w python:3.13-slim sh -c \
      'pip install -q aiohttp hypothesis && python -B tests/test_properties.py'

Exit 0 = all pass.
"""
import asyncio
import copy
import itertools
import json
import os
import pathlib
import re
import stat
import subprocess
import sys
import tempfile
import time
import traceback
from concurrent.futures import ThreadPoolExecutor

HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
os.environ["MODEL_PROXY_LOG"] = "CRITICAL"
import proxy  # noqa: E402
from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402
from hypothesis import HealthCheck, Phase, example, given, settings, strategies as st  # noqa: E402

FAILS = []
# derandomize: the same inputs on every run, so a pass or a failure is reproducible.
SET = dict(deadline=None, suppress_health_check=list(HealthCheck), database=None, print_blob=True,
           derandomize=True)
# For properties that drive a server, a subprocess or the gate: no shrink or explain phase. A hang
# or a leaked slot costs a timeout per example, and shrinking would repeat that hundreds of times;
# the first failing input is printed as found.
SLOW = dict(SET, phases=(Phase.explicit, Phase.reuse, Phase.generate))


def prop(label, fn):
    t0 = time.time()
    try:
        fn()
        ok = True
    except Exception as exc:  # noqa: BLE001  (not BaseException: Ctrl-C must stop the run)
        ok = False
        # The full traceback: it carries Hypothesis's falsifying example (an exception note)
        # and the members of an ExceptionGroup, which str(exc) drops.
        text = "".join(traceback.format_exception(exc))
        print("        | " + "\n        | ".join(text[-6000:].splitlines()))
    print(f"  [{' ok ' if ok else 'FAIL'}] {label} ({time.time() - t0:.1f}s)", flush=True)
    if not ok:
        FAILS.append(label)


class Stack:
    """A proxy in front of a fake upstream, driven synchronously on one event loop.

    ``handler`` is the fake upstream's aiohttp handler; ``upstream`` overrides it with a URL.
    The proxy globals read at app-build time (MAX_BODY_MB, READ_TIMEOUT) must be set first.
    """

    def __init__(self, handler=None, upstream=None, raw=None):
        self.loop = asyncio.new_event_loop()
        self.us = None
        self.srv = None
        self.handler = handler
        self.upstream = upstream
        self.raw = raw  # async (reader, writer): a raw TCP upstream, started on this loop
        self.requests = 0  # request heads the raw upstream has read

    def __enter__(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self._start())
        return self

    async def _start(self):
        if self.raw is not None:
            async def conn(reader, writer):
                try:
                    await reader.readuntil(b"\r\n\r\n")
                    self.requests += 1
                    await self.raw(reader, writer)
                except (asyncio.IncompleteReadError, ConnectionError):
                    pass
                finally:
                    writer.close()
            self.srv = await asyncio.start_server(conn, "127.0.0.1", 0)
            self.upstream = f"http://127.0.0.1:{self.srv.sockets[0].getsockname()[1]}"
        if self.upstream is None:
            app = web.Application(client_max_size=1 << 30)
            app.router.add_route("*", "/{t:.*}", lambda r: self.handler(r))
            self.us = TestServer(app)
            await self.us.start_server()
            self.upstream = f"http://127.0.0.1:{self.us.port}"
        proxy.UPSTREAM = self.upstream
        proxy.ACQUIRE_TIMEOUT = 3  # a leaked slot fails in seconds, not after the 900 s default
        proxy.GATE = proxy.ModelGate()
        self.ps = TestServer(await proxy._make_app())
        await self.ps.start_server()
        self.client = TestClient(self.ps)
        await self.client.start_server()

    def __exit__(self, *exc):
        run = self.loop.run_until_complete
        run(self.client.close())
        run(self.ps.close())
        if self.us:
            run(self.us.close())
        if self.srv:
            self.srv.close()
            run(asyncio.wait_for(self.srv.wait_closed(), 2))
        self.loop.close()

    def req(self, method, path, **kw):
        async def go():
            r = await self.client.request(method, path, **kw)
            return r.status, await r.read()
        return self.loop.run_until_complete(go())


def idle():
    g = proxy.GATE
    return g.active == 0 and g.current is None and not g._waiters


def settle(stack):
    """Let a handler that finished on the proxy side run its cleanup before inspecting the gate."""
    stack.loop.run_until_complete(asyncio.sleep(0))


class Cover:
    """Counts the input classes a property's generator produced, apart from its explicit examples.

    A property that never reaches a branch passes vacuously; ``check`` fails loudly instead.
    Hypothesis is derandomized here, so the counts are the same on every run.
    """

    def __init__(self, label, minimum, explicit=()):
        self.label, self.minimum, self.n = label, minimum, {}
        self.explicit = {repr(a) for a in explicit}

    def hit(self, cls, args=None):
        if args is not None and repr(args) in self.explicit:
            return
        self.n[cls] = self.n.get(cls, 0) + 1

    def check(self, classes):
        low = {c: self.n.get(c, 0) for c in classes if self.n.get(c, 0) < self.minimum}
        assert not low, f"{self.label}: the generator did not reach {low} (need {self.minimum} each, got {self.n})"


def with_examples(fn, examples):
    for args in reversed(examples):
        fn = example(*args)(fn)
    return fn


JSON = st.recursive(st.none() | st.booleans() | st.integers() | st.text(max_size=6),
                    lambda c: st.lists(c, max_size=3) | st.dictionaries(st.text(max_size=4), c, max_size=3),
                    max_leaves=6)
CHAT = "/v1/chat/completions"
PATHS = list(proxy.GATED_PATHS) + ["/v1/models", "/health", "/props", "/v1/other/x?y=1"]

# ------------------------------------------------------------------ schema cleaning
# Written out here, not read from the proxy, so the oracle does not move with the code under test.
HOSTILE = ("pattern", "minLength", "maxLength", "minItems", "maxItems")
ONE = ("items", "additionalProperties", "not", "contains", "propertyNames")
LIST = ("anyOf", "oneOf", "allOf", "prefixItems")
MAP = ("properties", "$defs", "definitions", "patternProperties")
NAMES = st.sampled_from(["a", "b", "properties", "items", "type", "enum", "anyOf", *HOSTILE])
DATA_KEYS = ("enum", "default", "const", "examples")
LEAF = st.fixed_dictionaries({}, optional={
    "type": st.sampled_from(["string", "integer", "array", "object"]),
    "description": st.text(max_size=6),
    **{k: st.one_of(st.integers(0, 5000), st.text(max_size=5)) for k in HOSTILE},
    **{k: st.dictionaries(st.sampled_from(["pattern", "maxLength", "x"]), JSON, max_size=2) | JSON for k in DATA_KEYS},
})


# A truthy non-iterable value for a keyword the cleaner iterates (KNOWN_VIOLATIONS "anyof-not-a-list").
NONITER = st.one_of(st.integers(1, 5), st.just(True))


def extend(c):
    lists = st.lists(c, max_size=3)
    return st.fixed_dictionaries({}, optional={
        **{k: c for k in ONE},
        "items": c | st.lists(c, max_size=2),
        **{k: st.one_of(lists, lists, lists, lists, NONITER) for k in LIST},
        **{k: st.dictionaries(NAMES, c, max_size=3) for k in MAP},
    }).flatmap(lambda d: LEAF.map(lambda leaf: {**leaf, **d}))


SCHEMA = st.recursive(LEAF, extend, max_leaves=10)


def oracle(node):
    """(clean copy, hostile keywords removed) for a schema, written by structure, not in place."""
    if isinstance(node, list):
        parts = [oracle(n) for n in node]
        return [c for c, _ in parts], sum(n for _, n in parts)
    if not isinstance(node, dict):
        return copy.deepcopy(node), 0
    out, n = {}, 0
    for k, v in node.items():
        if k in HOSTILE:
            n += 1
        elif k in ONE or k in LIST:
            out[k], m = oracle(v)
            n += m
        elif k in MAP and isinstance(v, dict):
            out[k] = {}
            for name, sub in v.items():
                out[k][name], m = oracle(sub)
                n += m
        else:
            out[k] = copy.deepcopy(v)
    return out, n


def tool(params):
    return {"type": "function", "function": {"name": "t", "parameters": params}}


def neutralise(node):
    """(copy, found): a schema with each truthy non-iterable value of a walked list keyword
    replaced by [], found when there was one. Walks the positions the cleaner walks, no others."""
    if isinstance(node, list):
        parts = [neutralise(n) for n in node]
        return [c for c, _ in parts], any(f for _, f in parts)
    if not isinstance(node, dict):
        return copy.deepcopy(node), False
    out, found = {}, False
    for k, v in node.items():
        if k in ONE:
            out[k], f = neutralise(v)
            found |= f
        elif k in LIST:
            if v and isinstance(v, (int, float)):
                out[k], found = [], True
            else:
                out[k], f = neutralise(v)
                found |= f
        elif k in MAP and isinstance(v, dict):
            out[k] = {}
            for name, sub in v.items():
                out[k][name], f = neutralise(sub)
                found |= f
        else:
            out[k] = copy.deepcopy(v)
    return out, found


def neutralise_body(body):
    """(copy, ids): a request body with the known not-a-list shapes removed, and which were there."""
    out, ids = copy.deepcopy(body), set()
    tools = out.get("tools")
    if tools and isinstance(tools, (int, float)):  # bool is an int
        ids.add("tools-not-a-list")
        out["tools"] = []
    elif isinstance(tools, list):
        for t in tools:
            fn = t.get("function") if isinstance(t, dict) else None
            if isinstance(fn, dict) and isinstance(fn.get("parameters"), dict):
                fn["parameters"], found = neutralise(fn["parameters"])
                if found:
                    ids.add("anyof-not-a-list")
    return out, ids


def fixed(entry):
    return AssertionError(f"known violation {entry!r} is no longer a violation: remove it from "
                          "KNOWN_VIOLATIONS and the generator filter")


# Defects in the shipped code that these properties found. They are recorded here and not fixed in
# this change. Each one is reproduced by t_known_violations, and the generators still produce it:
# a generated input that hits one must show exactly the recorded behaviour. When the code is fixed
# the run fails with "no longer a violation: remove it".
KNOWN_VIOLATIONS = [
    dict(id="tools-not-a-list", file="proxy.py clean_tool_schemas",
         what='a request whose "tools" is a truthy non-list ("tools": 5, true) answers HTTP 500',
         why='`for tool in data.get("tools") or ()` iterates the value and raises TypeError, which the handler does not catch'),
    dict(id="anyof-not-a-list", file="proxy.py _clean_schema",
         what='a tool schema with a non-list anyOf/oneOf/allOf/prefixItems ("anyOf": 5) answers HTTP 500',
         why='`for sub in node.get(key) or ()` iterates the value and raises TypeError, which the handler does not catch'),
    dict(id="effort-null-is-off", file="proxy.py translate_reasoning",
         what='"reasoning": {"effort": null} is treated as thinking off (reasoning_effort "none" is added)',
         why='`str(r.get("effort", ""))` turns None into "None"; a null effort means unspecified'),
    dict(id="install-url-hash", file="install.sh",
         what='an upstream URL argument containing "#" makes install.sh exit 1 with a sed error ("unknown option to `s\'") before writing the unit, or writes a truncated URL',
         why='the unit is rendered with sed using "#" as the delimiter and the escape does not cover it'),
    dict(id="install-url-space", file="install.sh and systemd/hermes-model-queue.service",
         what='an upstream URL containing whitespace is written unquoted; systemd splits Environment= on whitespace and the proxy gets a truncated URL',
         why='the value is not quoted in the unit template'),
    dict(id="install-url-percent", file="install.sh and systemd/hermes-model-queue.service",
         what='an upstream URL containing "%" is written without doubling it; systemd expands or rejects the specifier',
         why='"%" is not escaped as "%%" in the unit'),
]


def t_schema():
    cover = Cover("schema", 5)

    @settings(max_examples=250, **SET)
    @given(SCHEMA, st.sampled_from(["object", None, "string"]))
    def run(s, top_type):
        clean_s, found = neutralise(s)
        if found:  # the recorded misbehaviour, shown exactly; the rest is checked without it
            try:
                proxy.clean_tool_schemas({"tools": [tool(copy.deepcopy(s))]})
            except TypeError:
                cover.hit("anyof-not-a-list")
            else:
                raise fixed("anyof-not-a-list")
        else:
            cover.hit("clean")
        dirty = dict(clean_s)
        if top_type:
            dirty["type"] = top_type
        else:
            dirty.pop("type", None)
        want, n = oracle(dirty)
        if want.get("type", "object") == "object" and "properties" not in dirty:
            want["properties"] = {}
            n += 1
        body = {"model": "m", "messages": [{"role": "user", "content": "x"}], "tool_choice": "auto",
                "tools": [tool(copy.deepcopy(dirty))]}
        got = proxy.clean_tool_schemas(body)
        assert body["tools"][0]["function"]["parameters"] == want, (dirty, want)
        assert got == n, (got, n)
        assert body["tools"][0]["function"]["name"] == "t" and body["tool_choice"] == "auto"
        assert body["messages"] == [{"role": "user", "content": "x"}]
        assert proxy.clean_tool_schemas(body) == 0, "second pass changed something"
        assert body["tools"][0]["function"]["parameters"] == want
    run()
    cover.check(["anyof-not-a-list", "clean"])


prop("schema cleaning: no hostile keyword at a walked position, names and data untouched, exact count, idempotent", t_schema)


# "tools" itself: mostly a list, sometimes a non-list (5 and true are KNOWN_VIOLATIONS "tools-not-a-list").
TOOL_ITEM = st.one_of(JSON.map(lambda p: {"type": "function", "function": {"name": "t", "parameters": p}}),
                      st.just({"type": "function", "function": {"name": "n"}}),
                      st.just({"type": "function"}), JSON)
TOOLS_FIELD = st.one_of(*[st.lists(TOOL_ITEM, max_size=4)] * 5, st.integers(1, 9), st.just(True), st.just(0),
                        st.none(), st.text(max_size=3), st.dictionaries(st.text(max_size=3), JSON, max_size=2))


def t_schema_params():
    cover = Cover("schema_params", 3)

    @settings(max_examples=150, **SET)
    @given(TOOLS_FIELD)
    def run(tools):
        body = {"tools": copy.deepcopy(tools)}
        if tools and isinstance(tools, (int, float)):
            try:
                proxy.clean_tool_schemas(body)
            except TypeError:
                cover.hit("tools-not-a-list")
                return
            raise fixed("tools-not-a-list")
        proxy.clean_tool_schemas(body)
        if not isinstance(tools, list):
            assert body["tools"] == tools, ("a non-list tools value was rewritten", tools, body["tools"])
            cover.hit("tools-other")
            return
        cover.hit("tools-list")
        for before, after in zip(tools, body["tools"]):
            fn = after.get("function") if isinstance(after, dict) else None
            if not isinstance(before, dict) or not isinstance(before.get("function"), dict):
                assert after == before, "a tool without a function object was rewritten"
                continue
            p = fn["parameters"]
            assert isinstance(p, dict), p
            if p.get("type", "object") == "object":
                assert "properties" in p, p
    run()
    cover.check(["tools-not-a-list", "tools-other", "tools-list"])


prop("every tool with a function ends with an object-typed parameters schema carrying properties; others untouched", t_schema_params)

# ------------------------------------------------------------------ reasoning off-switch
# None is KNOWN_VIOLATIONS "effort-null-is-off": str(None) is "None", which the proxy reads as off.
EFFORT = st.one_of(st.sampled_from(["none", "None", " NONE ", "low", "high", "", "medium", "nonexistent"]),
                   st.none(), st.integers(), st.booleans(), st.lists(st.text(max_size=3), max_size=2))
PADDED_NONE = st.sampled_from([" NONE ", "None", " none", "NoNe\n", "\tnone  "])
REASONING = st.one_of(st.none(), JSON, st.fixed_dictionaries({}, optional={
    "enabled": st.sampled_from([True, False, None, 0, 1, "false"]), "effort": EFFORT, "max_tokens": st.integers()}),
    st.fixed_dictionaries({"effort": PADDED_NONE}, optional={"enabled": st.sampled_from([True, None])}),  # off by effort alone
    st.fixed_dictionaries({"enabled": st.just(False)}, optional={"effort": EFFORT}),  # off by the switch
    st.fixed_dictionaries({"effort": st.none()}, optional={"enabled": st.sampled_from([True, None])}))  # null effort
EFFORT_TOP_ANY = st.one_of(st.none(), st.none(), st.sampled_from(["low", "none", "high"]), JSON)
REASONING_EXAMPLES = [  # (base, reasoning, effort_top): the classes a mutation must not slip through
    ({"model": "m"}, {"effort": " NONE "}, None), ({"model": "m"}, {"effort": "None"}, None),
    ({"model": "m"}, {"enabled": False, "effort": "high"}, None),
    ({"model": "m"}, {"enabled": False}, "low"), ({"model": "m"}, {"effort": None}, None),
    ({"model": "m"}, {"enabled": False, "effort": None}, None),
    # Not off: only the exact False switch and a stripped, case-folded "none" effort turn thinking off.
    ({"model": "m"}, {"enabled": 0}, None), ({"model": "m"}, {"enabled": None}, None),
    ({"model": "m"}, {"enabled": "false"}, None), ({"model": "m"}, {"enabled": 1}, None),
    ({"model": "m"}, {"effort": "nonexistent"}, None)]


def effort_null(data):
    """The recorded input of KNOWN_VIOLATIONS "effort-null-is-off": a null effort, nothing else asking for off."""
    r = data.get("reasoning")
    return ("reasoning_effort" not in data and isinstance(r, dict) and "effort" in r
            and r["effort"] is None and r.get("enabled") is not False)


def t_reasoning():
    cover = Cover("reasoning", 5, [(dict(b), r, e) for b, r, e in REASONING_EXAMPLES])

    @settings(max_examples=300, **SET)
    @given(st.dictionaries(st.sampled_from(["model", "x"]), JSON, max_size=2), REASONING, EFFORT_TOP_ANY)
    def run(base, reasoning, effort_top):
        data = dict(base)
        if reasoning is not None:
            data["reasoning"] = reasoning
        if effort_top is not None:
            data["reasoning_effort"] = effort_top
        before = copy.deepcopy(data)
        args = (base, reasoning, effort_top)
        got = proxy.translate_reasoning(data)
        if effort_null(before):  # the recorded misbehaviour, shown exactly
            if got is not True:
                raise fixed("effort-null-is-off")
            assert data == dict(before, reasoning_effort="none"), data
            cover.hit("effort-null", args)
            return
        eff = reasoning.get("effort") if isinstance(reasoning, dict) else None
        off = isinstance(reasoning, dict) and (
            reasoning.get("enabled") is False
            or (isinstance(eff, str) and eff.strip().lower() == "none"))
        want = bool(off) and "reasoning_effort" not in before
        assert got is want, (before, got, want)
        assert data == (dict(before, reasoning_effort="none") if want else before)
        assert proxy.translate_reasoning(data) is False, "not idempotent"
        if want and isinstance(eff, str) and eff != "none" and reasoning.get("enabled") is not False:
            cover.hit("off-by-padded-effort", args)
        if want and reasoning.get("enabled") is False:
            cover.hit("off-by-switch", args)
        if off and not want:
            cover.hit("off-but-explicit-effort", args)
        if not off:
            cover.hit("not-off", args)
    with_examples(run, REASONING_EXAMPLES)()
    cover.check(["effort-null", "off-by-padded-effort", "off-by-switch", "off-but-explicit-effort", "not-off"])


prop("reasoning off-switch: translated iff off and no explicit reasoning_effort; otherwise the body is untouched", t_reasoning)

# ------------------------------------------------------------------ handler: relay and rewrite
RELAY_BODY = st.binary(max_size=300) | st.builds(
    lambda j, f: json.dumps({"model": j, "tools": [], "n": 1}, **f).encode(), JSON, st.sampled_from([dict(indent=3), dict(separators=(",", ":")), dict(ensure_ascii=False)]))


def t_relay():
    got = {}

    async def up(req):
        got["body"], got["path"] = await req.read(), req.rel_url.path_qs
        return web.Response(body=b"ok")

    with Stack(up) as s:
        @settings(max_examples=80, **SLOW)
        @given(RELAY_BODY, st.sampled_from(PATHS), st.sampled_from(["POST", "GET", "PUT"]))
        def run(body, path, method):
            status, out = s.req(method, path, data=body)
            assert (status, out) == (200, b"ok"), (status, out)
            assert got["body"] == body and got["path"] == path, (got, body, path)
            settle(s)
            assert idle(), vars(proxy.GATE)
        run()


prop("a body that is not rewritten reaches the upstream byte for byte on every path, and the gate ends idle", t_relay)

OFF_SWITCHES = [{"enabled": False}, {"effort": " NoNe "}, {"enabled": False, "effort": "high"}]
TOOLED = st.fixed_dictionaries(
    {"model": st.sampled_from(["m", "n"]), "messages": st.just([{"role": "user", "content": "x"}])},
    optional={"tools": st.one_of(st.lists(SCHEMA.map(lambda p: tool(dict(p, type="object"))), max_size=2),
                                 st.lists(SCHEMA.map(lambda p: tool(dict(p, type="object"))), max_size=2),
                                 st.integers(1, 5), st.just(True)),  # a non-list is KNOWN_VIOLATIONS "tools-not-a-list"
              "reasoning": st.one_of(st.sampled_from(OFF_SWITCHES), st.sampled_from(OFF_SWITCHES),
                                     REASONING | st.sampled_from([{"effort": "none"}, {"enabled": True}])),
              })
EFFORT_TOP = st.sampled_from([None, None, None, "none", "low"])
# Written out, not read from the proxy: the embeddings path is never rewritten.
REWRITTEN = ("/v1/chat/completions", "/v1/completions", "/api/v0/chat/completions", "/api/v0/completions")
# Non-canonical JSON, so a body that is re-serialised without need is caught.
FORMATS = (dict(indent=2), dict(separators=(",", ":")), dict(ensure_ascii=False, sort_keys=True), dict())
HOSTILE_TOOL = tool({"type": "object", "properties": {"a": {"type": "string", "pattern": "x", "maxLength": 3}}, "maxItems": 2})
# Every gated path with an off-switch and a hostile tool: the embeddings path must come out untouched.
REWRITE_EXAMPLES = [
    ({"model": "m", "reasoning": {"enabled": False}}, None, CHAT, dict(indent=2)),
    ({"model": "m", "reasoning": {"effort": " None "}, "tools": [tool({"maxItems": 3})]}, None, "/v1/completions", dict()),
    *[({"model": "m", "reasoning": {"enabled": False}, "tools": [HOSTILE_TOOL]}, None, p, dict(indent=2)) for p in PATHS[:5]],
]


def with_part(**part):
    return st.builds(lambda body, extra: dict(body, **extra), TOOLED, st.fixed_dictionaries(part))


def case(body, effort_top=EFFORT_TOP, path=st.sampled_from(REWRITTEN)):
    return st.tuples(body, effort_top, path, st.sampled_from(FORMATS))


# (strategy, examples) over a case (body, effort_top, path, format). The first leaves every part free.
# The others each pin what one class needs, so that class is reached by construction and not by
# several independent choices lining up; each gets its own run, so no branch can starve another.
REWRITE_RUNS = (
    (case(TOOLED, path=st.sampled_from(PATHS[:5] + ["/v1/embeddings"] * 2)), 150),
    # translated and tools cleaned
    (case(with_part(reasoning=st.sampled_from(OFF_SWITCHES), tools=st.just([HOSTILE_TOOL])), st.none()), 20),
    # the embeddings path with the off-switch on and no explicit reasoning_effort
    (case(with_part(reasoning=st.sampled_from(OFF_SWITCHES)), st.none(), st.just("/v1/embeddings")), 20),
    # KNOWN_VIOLATIONS "tools-not-a-list"
    (case(with_part(tools=st.integers(1, 5) | st.just(True))), 20),
    # KNOWN_VIOLATIONS "anyof-not-a-list"
    (case(with_part(tools=st.builds(lambda k, v: [tool({"type": "object", "properties": {"a": {k: v}}})],
                                    st.sampled_from(LIST), NONITER))), 20),
)


def t_rewrite():
    got = {}
    cover = Cover("rewrite", 8, REWRITE_EXAMPLES)

    async def up(req):
        got["body"] = await req.read()
        return web.Response(body=b"ok")

    with Stack(up) as s:
        def run(args):
            body, effort_top, path, fmt = args
            if effort_top:
                body = dict(body, reasoning_effort=effort_top)
            raw = json.dumps(body, **fmt).encode()
            got.pop("body", None)
            clean_body, ids = neutralise_body(body)
            if ids and path in REWRITTEN:  # the recorded misbehaviour: a 500, and nothing reaches the upstream
                status, _ = s.req("POST", path, data=raw)
                if status != 500:
                    raise fixed(sorted(ids)[0])
                assert "body" not in got, "a request answered 500 reached the upstream"
                cover.hit("known-" + sorted(ids)[0], args)
                settle(s)
                assert idle(), vars(proxy.GATE)
                return
            expect, dropped, translated = copy.deepcopy(body), 0, False
            if path in REWRITTEN:
                dropped = proxy.clean_tool_schemas(expect)
                translated = proxy.translate_reasoning(expect)
            stats = dict(proxy.STATS)
            status, _ = s.req("POST", path, data=raw)
            assert status == 200, (status, path, raw)
            if dropped or translated:
                assert json.loads(got["body"]) == expect, (got["body"], expect)
            else:
                assert got["body"] == raw, "an unchanged body was re-serialised"
            assert proxy.STATS["tool_schema_keywords_dropped"] - stats["tool_schema_keywords_dropped"] == dropped
            assert proxy.STATS["reasoning_off_translated"] - stats["reasoning_off_translated"] == int(translated)
            if translated:
                cover.hit("translated", args)
            r = body.get("reasoning")
            off_switch = isinstance(r, dict) and (r.get("enabled") is False or str(r.get("effort", "")).strip().lower() == "none")
            if path not in REWRITTEN and off_switch and "reasoning_effort" not in body:
                cover.hit("embeddings-with-off-switch", args)
                assert json.loads(got["body"]).get("reasoning_effort") is None
            if path in REWRITTEN and dropped:
                cover.hit("tools-cleaned", args)
            forwarded = path in REWRITTEN and expect.get("reasoning_effort") == "none"
            assert proxy.STATS["reasoning_off_forwarded"] - stats["reasoning_off_forwarded"] == int(forwarded)
            settle(s)
            assert idle(), vars(proxy.GATE)
        for i, (strategy, examples) in enumerate(REWRITE_RUNS):
            test = settings(max_examples=examples, **SLOW)(given(strategy)(run))
            if i == 0:
                test = with_examples(test, [(e,) for e in REWRITE_EXAMPLES])
            test()
    cover.check(["translated", "embeddings-with-off-switch", "tools-cleaned", "known-tools-not-a-list", "known-anyof-not-a-list"])


prop("handler rewrites exactly as the pure functions do, only on REASONING_PATHS, and the counters match", t_rewrite)

# ------------------------------------------------------------------ handler: auth
TOKEN = "s3cret-token"
METHODS = ["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"]


def t_auth():
    seen = []

    async def up(req):
        seen.append(dict(req.headers))
        return web.Response(body=b"ok")

    proxy.TOKEN = TOKEN
    try:
        with Stack(up) as s:
            @settings(max_examples=150, **SLOW)
            @given(st.sampled_from(PATHS + ["/_proxy/status"]), st.sampled_from(METHODS),
                   st.one_of(st.none(), st.text(alphabet=st.characters(min_codepoint=33, max_codepoint=126), max_size=20),
                             st.sampled_from(["Bearer " + TOKEN, "bearer " + TOKEN, "Bearer " + TOKEN[:-1], "Bearer  " + TOKEN,
                                              TOKEN, "Bearer " + TOKEN + "X", "Basic " + TOKEN])))
            def run(path, method, header):
                seen.clear()
                headers = {} if header is None else {"Authorization": header}
                status, _ = s.req(method, path, headers=headers, data=b'{"model":"m"}')  # HEAD: status only
                if header == "Bearer " + TOKEN:
                    assert status == 200, (method, path, status)
                    if path != "/_proxy/status":
                        assert seen and not any(k.lower() == "authorization" for k in seen[0]), seen
                else:
                    assert status == 401, (method, path, header, status)
                    assert not seen, ("an unauthenticated request reached the upstream", method, path, header)
                settle(s)
                assert idle()
            # The exact bearer on every method and on a gated and an ungated path: the token is
            # dropped from the forwarded headers whichever method carries it.
            with_examples(run, [(path, m, "Bearer " + TOKEN) for path in (CHAT, "/v1/models") for m in METHODS])()
    finally:
        proxy.TOKEN = ""


prop("token set: only the exact bearer value passes on every path and method and is never forwarded; others get 401", t_auth)


def t_auth_off():
    seen = []

    async def up(req):
        seen.append(req.headers.get("Authorization"))
        return web.Response(body=b"ok")

    with Stack(up) as s:
        assert proxy.TOKEN == ""
        assert s.req("POST", CHAT, json={"model": "m"}, headers={"Authorization": "Bearer up"})[0] == 200
        assert s.req("GET", "/_proxy/status")[0] == 200
    assert seen == ["Bearer up"], seen


prop("no token configured: no authentication is required and the client's Authorization still reaches the upstream", t_auth_off)

# ------------------------------------------------------------------ handler: upstream failure
UNDER = (CHAT, {"model": "m"}), ("/v1/models", {"x": 1})


async def _silent(reader, writer):
    await reader.read()  # request read, no reply, until the proxy gives up and hangs up


async def _closed(reader, writer):
    pass  # request read, then hang up


async def _garbage(reader, writer):
    writer.write(b"\x00\x01 not http at all\r\n\r\n")
    await writer.drain()


# The exact status each failure mode must produce; "refused" has no server at all.
FAILURE_STATUS = {"refused": (None, 502), "silent": (_silent, 504), "closed": (_closed, 502), "garbage": (_garbage, 502)}


def t_failures():
    old = proxy.READ_TIMEOUT
    proxy.READ_TIMEOUT = 0.3
    try:
        for mode, (raw, want) in FAILURE_STATUS.items():
            # The stub runs on the Stack's own loop, the one the requests are driven on.
            with Stack(upstream="http://127.0.0.1:1" if raw is None else None, raw=raw) as s:
                for path, body in UNDER:
                    before = s.requests
                    status, _ = s.req("POST", path, json=body)
                    assert status == want, (mode, path, status, want)
                    if raw is not None:
                        assert s.requests - before == 1, (
                            f"the {mode} upstream stub saw {s.requests - before} requests, wanted 1", mode, path)
                    settle(s)
                    assert idle(), (mode, vars(proxy.GATE))
    finally:
        proxy.READ_TIMEOUT = old


prop("upstream refused, closed or garbled: 502; silent: 504; each stub ran once per request, gated or not, and the slot is freed", t_failures)

# ------------------------------------------------------------------ handler: body limit
def t_limit():
    old = proxy.MAX_BODY_MB
    proxy.MAX_BODY_MB = 0.002
    limit = int(proxy.MAX_BODY_MB * 1024 * 1024)
    seen = []

    async def up(req):
        seen.append(len(await req.read()))
        return web.Response(body=b"ok")

    try:
        with Stack(up) as s:
            @settings(max_examples=40, **SLOW)
            @given(st.sampled_from([limit - 1, limit, limit + 1]) | st.integers(0, limit + 200),
                   st.sampled_from([CHAT, "/v1/models"]))
            def run(size, path):
                seen.clear()
                status, out = s.req("POST", path, data=b"x" * size)
                if size <= limit:
                    assert status == 200 and seen == [size], (size, status, seen)
                else:
                    assert status == 413 and not seen, (size, status, seen)
                    assert b"MODEL_PROXY_MAX_BODY_MB" in out
                settle(s)
                assert idle()
            run()
    finally:
        proxy.MAX_BODY_MB = old


prop("body limit: at most the limit is relayed, one byte more is 413 and never reaches the upstream", t_limit)

# ------------------------------------------------------------------ the gate
SCHEDULE = st.lists(st.tuples(st.integers(0, 6), st.sampled_from("ABC"), st.integers(1, 6),
                              st.one_of(st.none(), st.integers(0, 14))), min_size=1, max_size=9)


def t_gate():
    # No shrink phase: a gate that deadlocks makes every example wait out the 3 s bound below, and
    # shrinking would repeat that hundreds of times. The first failing schedule is printed as found.
    @settings(max_examples=80, **SLOW)
    @given(SCHEDULE)
    def run(reqs):
        async def go():
            proxy.ACQUIRE_TIMEOUT = 30
            gate = proxy.ModelGate()
            tick, order = 0.004, itertools.count()
            holders, waiting, doomed, errors = {}, {}, set(), []

            async def one(i, arr, model, hold):
                await asyncio.sleep(arr * tick)
                mine = next(order)
                waiting[i] = (mine, model)
                try:
                    await gate.acquire(model)
                finally:
                    waiting.pop(i, None)
                holders[i] = model
                if len(set(holders.values())) > 1 or gate.current != model or gate.active != len(holders):
                    errors.append(("mixed models", dict(holders), gate.current, gate.active))
                for j, (ord_j, m) in waiting.items():
                    if m != model and j not in doomed and ord_j < mine:
                        errors.append(("overtook an earlier waiter for another model", i, j))
                try:
                    await asyncio.sleep(hold * tick)
                finally:
                    holders.pop(i, None)
                    await gate.release()

            tasks = [asyncio.create_task(one(i, *r[:3])) for i, r in enumerate(reqs)]
            for i, t in enumerate(tasks):
                if reqs[i][3] is not None:
                    def cancel(i=i, t=t):
                        doomed.add(i)
                        t.cancel()
                    asyncio.get_running_loop().call_later(reqs[i][3] * tick, cancel)
            res = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 3)  # a run takes well under 1 s
            assert not errors, errors
            for r, (_, _, _, cancel_at) in zip(res, reqs):
                assert r is None or (cancel_at is not None and isinstance(r, asyncio.CancelledError)), res
            assert gate.active == 0 and gate.current is None and not gate._waiters, vars(gate)
        asyncio.run(go())
    run()


prop("gate: random arrival, hold and cancel schedules: one model at a time, no overtaking, uncancelled requests served, idle at the end", t_gate)


def t_gate_release_cancel():
    """Fixed bug: a release cancelled while waiting for the condition lock leaked its slot."""
    async def go(lock_ticks, cancel_after):
        gate = proxy.ModelGate()
        await gate.acquire("A")
        waiter = asyncio.create_task(gate.acquire("B"))  # a different model, must be woken
        await asyncio.sleep(0.01)
        assert gate.active == 1 and [m for _, m in gate._waiters] == ["B"]

        async def blocker():
            async with gate._cond:
                for _ in range(lock_ticks):
                    await asyncio.sleep(0)
        b = asyncio.create_task(blocker())
        await asyncio.sleep(0)
        rel = asyncio.create_task(gate.release())
        for _ in range(cancel_after):
            await asyncio.sleep(0)
        effective.append(not rel.done() and gate._cond.locked())  # cancelled while it waits for the lock
        rel.cancel()
        await asyncio.gather(rel, b, return_exceptions=True)
        try:  # the slot was freed and the waiter woken even though the release was cancelled
            await asyncio.wait_for(waiter, 2)
        except asyncio.TimeoutError:
            raise AssertionError(f"slot leaked (lock_ticks={lock_ticks}, cancel_after={cancel_after}): "
                                 f"active={gate.active} current={gate.current}") from None
        assert gate.current == "B" and gate.active == 1
        await gate.release()
        assert gate.active == 0 and gate.current is None and not gate._waiters

    effective = []
    for lock_ticks, cancel_after in itertools.product(range(0, 6), range(1, 7)):
        asyncio.run(go(lock_ticks, cancel_after))
    # The other pairs cancel a release that already returned (a no-op): not the historic bug's case.
    assert sum(effective) >= 10, f"only {sum(effective)} of {len(effective)} pairs cancelled a release in flight"


prop("gate: a release cancelled while it waits for the lock frees its slot and still wakes the next waiter", t_gate_release_cancel)


def t_gate_timeout():
    """A waiter that times out leaves the gate exactly as it was."""
    async def go(models):
        proxy.ACQUIRE_TIMEOUT = 0.05
        gate = proxy.ModelGate()
        await gate.acquire("A")
        for m in models:
            try:
                await gate.acquire(m)
                assert m == "A"
                await gate.release()
            except asyncio.TimeoutError:
                assert m != "A"
        assert gate.active == 1 and gate.current == "A" and not gate._waiters
        await gate.release()
        assert gate.active == 0 and gate.current is None
    try:
        for models in itertools.product("AB", repeat=3):
            asyncio.run(go(models))
    finally:
        proxy.ACQUIRE_TIMEOUT = 900


prop("gate: an acquire that times out leaves no waiter, no slot and the current model unchanged (8 sequences)", t_gate_timeout)

# ------------------------------------------------------------------ install.sh
def run_install(home, env_extra, args=()):
    bindir = home / "bin"
    bindir.mkdir(exist_ok=True)
    (bindir / "systemctl").write_text("#!/bin/sh\nexit 0\n")
    (bindir / "py").write_text("#!/bin/sh\nexit 0\n")
    (bindir / "sleep").write_text("#!/bin/sh\nexit 0\n")  # the probe loop never really waits
    (bindir / "curl").write_text("#!/bin/sh\ncase \"$*\" in *'%{http_code}'*) printf 200;; *) echo '{}';; esac\n")
    for f in bindir.iterdir():
        f.chmod(f.stat().st_mode | stat.S_IEXEC)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MODEL_PROXY_", "XDG_", "MODEL_QUEUE_"))}
    env.update(HOME=str(home), PATH=f"{bindir}:{os.environ['PATH']}", MODEL_QUEUE_PYTHON=str(bindir / "py"),
               MODEL_QUEUE_INSTALL_DIR=str(home / "inst"))
    env.update(env_extra)
    return subprocess.run(["bash", str(HERE / "install.sh"), *args], env=env, capture_output=True, text=True, timeout=60)


def unit(home):
    return (home / ".config/systemd/user/hermes-model-queue.service").read_text()


def assignments(text):
    """Every Environment= assignment of the unit, in order, as (variable, value). Handles the
    unquoted form and the quoted form `Environment="VAR=value"`."""
    out = []
    for line in text.splitlines():
        m = re.match(r'Environment=("?)([A-Za-z_]+)=(.*)$', line)
        if m:
            val = m.group(3)
            if m.group(1) and val.endswith('"'):
                val = val[:-1]
            out.append((m.group(2), val))
    return out


def installed_env(text, var, want):
    """systemd applies the last assignment of a variable: it must be the only one, and equal *want*."""
    vals = [v for k, v in assignments(text) if k == var]
    assert vals == [want], f"{var} is assigned {vals}, wanted exactly [{want!r}]:\n{text}"


def proxy_default_upstream():
    """The default the proxy resolves in a clean environment, as a service started with nothing set sees it."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("MODEL_PROXY_")}
    out = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); import proxy; print(proxy.UPSTREAM)",
                          str(HERE)], env=env, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    return out.stdout.strip()


DEFAULT_UPSTREAM = proxy_default_upstream()


def t_install_matrix():
    combos = list(itertools.product([None, "127.0.0.1", "127.0.0.1,100.88.214.113"], [None, "8123"],
                                    [None, "10.0.0.5"], [None, "9000"]))

    def case(combo):
        eh, ep, xh, xp = combo
        with tempfile.TemporaryDirectory() as t:
            home = pathlib.Path(t)
            if eh or ep:
                d = home / ".config/systemd/user"
                d.mkdir(parents=True)
                (d / "hermes-model-queue.service").write_text(
                    "[Service]\n" + (f"Environment=MODEL_PROXY_HOST={eh}\n" if eh else "")
                    + (f"Environment=MODEL_PROXY_PORT={ep}\n" if ep else ""))
            env = {**({"MODEL_PROXY_HOST": xh} if xh else {}), **({"MODEL_PROXY_PORT": xp} if xp else {})}
            r = run_install(home, env)
            assert r.returncode == 0, (combo, r.stderr)
            u = unit(home)
            installed_env(u, "MODEL_PROXY_HOST", xh or eh or "127.0.0.1")
            installed_env(u, "MODEL_PROXY_PORT", xp or ep or "8099")
            installed_env(u, "MODEL_PROXY_UPSTREAM", DEFAULT_UPSTREAM)  # no argument, no environment: the proxy's default
            assert not re.search(r"__[A-Z_]+__", u), "an unrendered placeholder is left in the unit"
            r2 = run_install(home, {})  # a re-run with no environment changes nothing
            assert r2.returncode == 0 and unit(home) == u, (combo, r2.stderr)
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(case, combos))  # independent temp HOMEs; a failure re-raises here
    assert len(combos) == 24


prop("install.sh bind and default upstream: exactly one assignment each, environment beats the installed unit beats the default, a re-run is a no-op", t_install_matrix)


def upstream_line(text):
    m = re.search(r'^Environment=("?)MODEL_PROXY_UPSTREAM=(.*)$', text, re.M)
    return m and (m.group(1), m.group(2))


# How each recorded install.sh violation shows up. Used by the generated property and by t_known_violations.
def hash_shows(url, r, text):
    # sed fails ("unknown option to `s'", "number option ... may not be zero") or, when the "#" ends
    # the URL, reads the rest as a comment and the unit gets a truncated URL.
    if r.returncode == 1:
        return "sed:" in r.stderr
    q = upstream_line(text or "")
    return r.returncode == 0 and bool(q) and q[1] != url


def space_shows(url, r, text):
    q = upstream_line(text or "")
    return bool(q) and q[0] == "" and bool(re.search(r"\s", q[1]))


def percent_shows(url, r, text):
    q = upstream_line(text or "")
    return bool(q) and q[1].count("%") == url.count("%")  # none doubled to "%%"


# The tail of an upstream URL. One branch per recorded violation guarantees its character is present
# ("#" hides the others, so only its own branch and the mixed one contain it).
URL_CHARS = "abc09&|\\/:.?=-_~+,;@"
PLAIN_TAIL = st.text(alphabet=URL_CHARS, min_size=1, max_size=14)


def tail_with(char):
    part = st.text(alphabet=URL_CHARS + "% ", max_size=6)
    return st.builds(lambda a, b: a + char + b, part, part)


URL_TAIL = st.one_of(st.text(alphabet=URL_CHARS + "% #", min_size=1, max_size=14), PLAIN_TAIL,
                     tail_with("#"), tail_with(" "), tail_with("%"))


def t_install_upstream():
    cover = Cover("install_upstream", 3, [("http://h:1/a#frag",), ("http://h:1/a b",), ("http://h:1/x%2Fy",)])

    @settings(max_examples=60, **SLOW)
    @given(URL_TAIL)
    def run(tail):
        url = "http://h:1/" + tail
        with tempfile.TemporaryDirectory() as t:
            home = pathlib.Path(t)
            r = run_install(home, {}, [url])
            text = unit(home) if r.returncode == 0 else None
            ids = [i for i, hit in (("install-url-hash", "#" in url), ("install-url-space", re.search(r"\s", url)),
                                    ("install-url-percent", "%" in url)) if hit]
            shows = {"install-url-hash": hash_shows, "install-url-space": space_shows, "install-url-percent": percent_shows}
            if "install-url-hash" in ids:  # it breaks the unit, so the others cannot be told apart
                ids = ["install-url-hash"]
            for i in ids:  # the recorded misbehaviour, exactly
                if not shows[i](url, r, text):
                    raise fixed(i)
                cover.hit(i, (url,))
            if "install-url-hash" in ids:
                return
            assert r.returncode == 0, (url, r.stderr)
            if not ids:
                cover.hit("plain", (url,))
            # With neither whitespace nor "%" the assignment is the URL verbatim, as written.
            assert upstream_line(text) == ("", url) or ids, (url, text)
    run()
    cover.check(["install-url-hash", "install-url-space", "install-url-percent", "plain"])


prop("install.sh renders an upstream URL verbatim for every character it escapes (& | \\) and the ordinary URL characters", t_install_upstream)

# ------------------------------------------------------------------ static invariants
SRC = {n: (HERE / n).read_text() for n in ("proxy.py", "install.sh", "__init__.py")}
DOCS = (HERE / "docs" / "index.md").read_text()


def t_static():
    assert set(proxy.GRAMMAR_HOSTILE) == set(HOSTILE) and set(proxy._SUB_ONE) == set(ONE)
    assert set(proxy._SUB_LIST) == set(LIST) and set(proxy._SUB_MAP) == set(MAP), "the cleaner walks a different keyword set"
    assert set(proxy.REASONING_PATHS) == set(REWRITTEN), "the rewritten paths changed (the embeddings path must not be)"
    assert set(proxy.REASONING_PATHS) <= set(proxy.GATED_PATHS), "a cleaned body must be a path whose model is parsed"
    # The default upstream is the llama-server port. The installer's default is compared to the proxy's
    # in t_install_matrix; the plugin resolves its default only inside register(), so read its literal.
    assert DEFAULT_UPSTREAM.endswith(":8090"), f"the proxy default is not the llama-server port: {DEFAULT_UPSTREAM}"
    plugin = re.findall(r'"MODEL_PROXY_UPSTREAM",\s*"([^"]+)"', SRC["__init__.py"])
    assert plugin == [DEFAULT_UPSTREAM], f"the plugin default differs from the proxy's: {plugin} vs {DEFAULT_UPSTREAM}"
    listed = sorted(f.name for f in (HERE / "tests").glob("test_*.py") if f.name not in DOCS)
    assert not listed, f"tests missing from the table in docs/index.md: {listed}"
    assert "test_properties.py" in DOCS


prop("proxy and plugin defaults agree on the llama-server port; cleaned paths are parsed paths; every test file is documented", t_static)


def t_known_violations():
    """Reproduce each recorded violation on its minimal input. Fails once the code is fixed."""
    def status(path, body):
        with Stack(lambda r: web.Response(body=b"ok")) as s:
            return s.req("POST", path, json=body)[0]

    def install(url):
        with tempfile.TemporaryDirectory() as t:
            home = pathlib.Path(t)
            r = run_install(home, {}, [url])
            return r, (unit(home) if r.returncode == 0 else None)

    repro = {
        "tools-not-a-list": lambda: status(CHAT, {"model": "m", "tools": 5}) == 500,
        "anyof-not-a-list": lambda: status(CHAT, {"model": "m", "tools": [tool({"type": "object", "properties": {
            "a": {"anyOf": 5}}})]}) == 500,
        "effort-null-is-off": lambda: proxy.translate_reasoning({"reasoning": {"effort": None}}) is True,
        "install-url-hash": lambda: (lambda u, r_t: hash_shows(u, *r_t))("http://h:1/a#frag", install("http://h:1/a#frag")),
        "install-url-space": lambda: (lambda u, r_t: space_shows(u, *r_t))("http://h:1/a b", install("http://h:1/a b")),
        "install-url-percent": lambda: (lambda u, r_t: percent_shows(u, *r_t))("http://h:1/x%2Fy", install("http://h:1/x%2Fy")),
    }
    assert set(repro) == {k["id"] for k in KNOWN_VIOLATIONS}, "KNOWN_VIOLATIONS and its reproducers differ"
    for k in KNOWN_VIOLATIONS:
        if not repro[k["id"]]():
            raise fixed(k["id"])


prop("each recorded violation (KNOWN_VIOLATIONS) still reproduces on its minimal input", t_known_violations)

print("\nKnown violations (recorded, not fixed):")
for k in KNOWN_VIOLATIONS:
    print(f"  - {k['id']} ({k['file']}): {k['what']}. Why: {k['why']}")
print()
if FAILS:
    print(f"{len(FAILS)} FAILED")
    raise SystemExit(1)
print("all property tests passed")
