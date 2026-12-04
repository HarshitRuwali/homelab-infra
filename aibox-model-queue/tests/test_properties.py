"""Property tests for the model queue: the general rule behind each fixed bug, plus the
module's implicit invariants.

Fixed bugs (PR #43), each checked as the property it violated:

  * a failing upstream surfaced as HTTP 500 and could hold a gate slot: every upstream
    failure mode (refused, silent, closed, garbled), gated or not, is 502 or 504 and
    leaves the gate idle;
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

Run (needs ``aiohttp`` and ``hypothesis``; it is picked up by the ``tests/test_*.py`` loop):

    docker run --rm -v "$PWD":/w -w /w python:3.13-slim sh -c \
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

HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
os.environ["MODEL_PROXY_LOG"] = "CRITICAL"
import proxy  # noqa: E402
from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402
from hypothesis import HealthCheck, example, given, settings, strategies as st  # noqa: E402

FAILS = []
SET = dict(deadline=None, suppress_health_check=list(HealthCheck), database=None, print_blob=False)


def prop(label, fn):
    t0 = time.time()
    try:
        fn()
        ok = True
    except BaseException as exc:  # noqa: BLE001
        ok = False
        print("        | " + "\n        | ".join(str(exc)[:1500].splitlines()[:12]))
    print(f"  [{' ok ' if ok else 'FAIL'}] {label} ({time.time() - t0:.1f}s)", flush=True)
    if not ok:
        FAILS.append(label)


class Stack:
    """A proxy in front of a fake upstream, driven synchronously on one event loop.

    ``handler`` is the fake upstream's aiohttp handler; ``upstream`` overrides it with a URL.
    The proxy globals read at app-build time (MAX_BODY_MB, READ_TIMEOUT) must be set first.
    """

    def __init__(self, handler=None, upstream=None):
        self.loop = asyncio.new_event_loop()
        self.us = None
        self.handler = handler
        self.upstream = upstream

    def __enter__(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self._start())
        return self

    async def _start(self):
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


def extend(c):
    return st.fixed_dictionaries({}, optional={
        **{k: c for k in ONE},
        "items": c | st.lists(c, max_size=2),
        **{k: st.lists(c, max_size=3) for k in LIST},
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


def t_schema():
    @settings(max_examples=250, **SET)
    @given(SCHEMA, st.sampled_from(["object", None, "string"]))
    def run(s, top_type):
        dirty = dict(s)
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


prop("schema cleaning: no hostile keyword at a walked position, names and data untouched, exact count, idempotent", t_schema)


def t_schema_params():
    @settings(max_examples=100, **SET)
    @given(st.lists(st.one_of(JSON.map(lambda p: {"type": "function", "function": {"name": "t", "parameters": p}}),
                              st.just({"type": "function", "function": {"name": "n"}}),
                              st.just({"type": "function"}), JSON), max_size=4))
    def run(tools):
        body = {"tools": copy.deepcopy(tools)}
        proxy.clean_tool_schemas(body)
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


prop("every tool with a function ends with an object-typed parameters schema carrying properties; others untouched", t_schema_params)

# ------------------------------------------------------------------ reasoning off-switch
EFFORT = st.one_of(st.sampled_from(["none", "None", " NONE ", "low", "high", "", "medium", "nonexistent"]),
                   st.integers(), st.booleans(), st.lists(st.text(max_size=3), max_size=2))
REASONING = st.one_of(st.none(), JSON, st.fixed_dictionaries({}, optional={
    "enabled": st.sampled_from([True, False, None, 0, 1, "false"]), "effort": EFFORT, "max_tokens": st.integers()}))


def t_reasoning():
    @settings(max_examples=300, **SET)
    @given(st.dictionaries(st.sampled_from(["model", "x"]), JSON, max_size=2), REASONING, st.one_of(st.none(), JSON))
    def run(base, reasoning, effort_top):
        data = dict(base)
        if reasoning is not None:
            data["reasoning"] = reasoning
        if effort_top is not None:
            data["reasoning_effort"] = effort_top
        before = copy.deepcopy(data)
        off = isinstance(reasoning, dict) and (
            reasoning.get("enabled") is False
            or (isinstance(reasoning.get("effort"), str) and reasoning["effort"].strip().lower() == "none"))
        want = bool(off) and "reasoning_effort" not in before
        got = proxy.translate_reasoning(data)
        assert got is want, (before, got, want)
        assert data == (dict(before, reasoning_effort="none") if want else before)
        assert proxy.translate_reasoning(data) is False, "not idempotent"
    run()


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
        @settings(max_examples=80, **SET)
        @given(RELAY_BODY, st.sampled_from(PATHS), st.sampled_from(["POST", "GET", "PUT"]))
        def run(body, path, method):
            status, out = s.req(method, path, data=body)
            assert (status, out) == (200, b"ok"), (status, out)
            assert got["body"] == body and got["path"] == path, (got, body, path)
            settle(s)
            assert idle(), vars(proxy.GATE)
        run()


prop("a body that is not rewritten reaches the upstream byte for byte on every path, and the gate ends idle", t_relay)

TOOLED = st.fixed_dictionaries(
    {"model": st.sampled_from(["m", "n"]), "messages": st.just([{"role": "user", "content": "x"}])},
    optional={"tools": st.lists(SCHEMA.map(lambda p: tool(dict(p, type="object"))), max_size=2),
              "reasoning": REASONING | st.sampled_from([{"enabled": False}, {"effort": "none"}, {"enabled": True}]),
              })
EFFORT_TOP = st.sampled_from([None, None, None, "none", "low"])
# Written out, not read from the proxy: the embeddings path is never rewritten.
REWRITTEN = ("/v1/chat/completions", "/v1/completions", "/api/v0/chat/completions", "/api/v0/completions")
# Non-canonical JSON, so a body that is re-serialised without need is caught.
FORMATS = (dict(indent=2), dict(separators=(",", ":")), dict(ensure_ascii=False, sort_keys=True), dict())


def t_rewrite():
    got, seen = {}, {"translated": 0}

    async def up(req):
        got["body"] = await req.read()
        return web.Response(body=b"ok")

    with Stack(up) as s:
        @settings(max_examples=100, **SET)
        @example({"model": "m", "reasoning": {"enabled": False}}, None, CHAT, dict(indent=2))
        @example({"model": "m", "reasoning": {"effort": " None "}, "tools": [tool({"maxItems": 3})]}, None, "/v1/completions", dict())
        @given(TOOLED, EFFORT_TOP, st.sampled_from(PATHS[:5]), st.sampled_from(FORMATS))
        def run(body, effort_top, path, fmt):
            if effort_top:
                body = dict(body, reasoning_effort=effort_top)
            raw = json.dumps(body, **fmt).encode()
            expect, dropped, translated = copy.deepcopy(body), 0, False
            if path in REWRITTEN:
                dropped = proxy.clean_tool_schemas(expect)
                translated = proxy.translate_reasoning(expect)
            stats = dict(proxy.STATS)
            status, _ = s.req("POST", path, data=raw)
            assert status == 200
            if dropped or translated:
                assert json.loads(got["body"]) == expect, (got["body"], expect)
            else:
                assert got["body"] == raw, "an unchanged body was re-serialised"
            assert proxy.STATS["tool_schema_keywords_dropped"] - stats["tool_schema_keywords_dropped"] == dropped
            assert proxy.STATS["reasoning_off_translated"] - stats["reasoning_off_translated"] == int(translated)
            seen["translated"] += translated
            forwarded = path in REWRITTEN and expect.get("reasoning_effort") == "none"
            assert proxy.STATS["reasoning_off_forwarded"] - stats["reasoning_off_forwarded"] == int(forwarded)
        run()
        assert seen["translated"] >= 2, "the translation branch was not reached"


prop("handler rewrites exactly as the pure functions do, only on REASONING_PATHS, and the counters match", t_rewrite)

# ------------------------------------------------------------------ handler: auth
TOKEN = "s3cret-token"


def t_auth():
    seen = []

    async def up(req):
        seen.append(dict(req.headers))
        return web.Response(body=b"ok")

    proxy.TOKEN = TOKEN
    try:
        with Stack(up) as s:
            @settings(max_examples=70, **SET)
            @given(st.sampled_from(PATHS + ["/_proxy/status"]), st.sampled_from(["POST", "GET"]),
                   st.one_of(st.none(), st.text(alphabet=st.characters(min_codepoint=33, max_codepoint=126), max_size=20),
                             st.sampled_from(["Bearer " + TOKEN, "bearer " + TOKEN, "Bearer " + TOKEN[:-1], "Bearer  " + TOKEN,
                                              TOKEN, "Bearer " + TOKEN + "X", "Basic " + TOKEN])))
            def run(path, method, header):
                seen.clear()
                headers = {} if header is None else {"Authorization": header}
                status, _ = s.req(method, path, headers=headers, data=b'{"model":"m"}')
                if header == "Bearer " + TOKEN:
                    assert status == 200, status
                    if path != "/_proxy/status":
                        assert seen and not any(k.lower() == "authorization" for k in seen[0]), seen
                else:
                    assert status == 401, (header, status)
                    assert not seen, "an unauthenticated request reached the upstream"
                settle(s)
                assert idle()
            run()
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


def t_failures():
    old = proxy.READ_TIMEOUT
    proxy.READ_TIMEOUT = 0.3
    try:
        for mode in ("refused", "silent", "closed", "garbage"):
            async def conn(reader, writer, mode=mode):
                await reader.readuntil(b"\r\n\r\n")
                if mode == "garbage":
                    writer.write(b"\x00\x01 not http at all\r\n\r\n")
                    await writer.drain()
                elif mode == "silent":
                    await asyncio.sleep(1.5)
                writer.close()

            loop = asyncio.new_event_loop()
            srv = None
            if mode == "refused":
                url = "http://127.0.0.1:1"
            else:
                srv = loop.run_until_complete(asyncio.start_server(conn, "127.0.0.1", 0))
                url = f"http://127.0.0.1:{srv.sockets[0].getsockname()[1]}"
            try:
                with Stack(upstream=url) as s:
                    for path, body in UNDER:
                        status, _ = s.req("POST", path, json=body)
                        assert status in (502, 504), (mode, path, status)
                        assert status == 504 or mode != "silent", (mode, status)
                        settle(s)
                        assert idle(), (mode, vars(proxy.GATE))
            finally:
                if srv:
                    srv.close()
                loop.close()
    finally:
        proxy.READ_TIMEOUT = old


prop("upstream refused, silent, closed or garbled: 502 or 504 (504 when silent), never 500, gated or not, and the slot is freed", t_failures)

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
            @settings(max_examples=40, **SET)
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
    @settings(max_examples=80, **SET)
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
            res = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 20)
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

    for lock_ticks, cancel_after in itertools.product(range(0, 6), range(1, 7)):
        asyncio.run(go(lock_ticks, cancel_after))


prop("gate: a release cancelled at any point frees its slot and still wakes the next waiter (36 combinations)", t_gate_release_cancel)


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


def t_install_matrix():
    n = 0
    for eh, ep, xh, xp in itertools.product([None, "127.0.0.1", "127.0.0.1,100.88.214.113"], [None, "8123"],
                                            [None, "10.0.0.5"], [None, "9000"]):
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
            want_h, want_p = xh or eh or "127.0.0.1", xp or ep or "8099"
            assert r.returncode == 0, r.stderr
            u = unit(home)
            assert f"Environment=MODEL_PROXY_HOST={want_h}\n" in u and f"Environment=MODEL_PROXY_PORT={want_p}\n" in u, (eh, ep, xh, xp, u)
            assert not re.search(r"__[A-Z_]+__", u), "an unrendered placeholder is left in the unit"
            r2 = run_install(home, {})  # a re-run with no environment changes nothing
            assert r2.returncode == 0 and unit(home) == u, (eh, ep, xh, xp)
            n += 1
    assert n == 24


prop("install.sh bind: environment beats the installed unit, which beats the default, and a re-run is a no-op (24 combinations)", t_install_matrix)


def t_install_upstream():
    @settings(max_examples=20, **SET)
    @given(st.text(alphabet="abc09&|\\/:.?=-_~%+,;@ ", min_size=1, max_size=14))
    def run(tail):
        url = "http://h:1/" + tail
        with tempfile.TemporaryDirectory() as t:
            home = pathlib.Path(t)
            r = run_install(home, {}, [url])
            assert r.returncode == 0, r.stderr
            assert f"Environment=MODEL_PROXY_UPSTREAM={url}\n" in unit(home), (url, unit(home))
    run()


prop("install.sh renders an upstream URL verbatim for every character it escapes (& | \\) and the ordinary URL characters", t_install_upstream)

# ------------------------------------------------------------------ static invariants
SRC = {n: (HERE / n).read_text() for n in ("proxy.py", "install.sh", "__init__.py")}
DOCS = (HERE / "docs" / "index.md").read_text()


def t_static():
    assert set(proxy.GRAMMAR_HOSTILE) == set(HOSTILE) and set(proxy._SUB_ONE) == set(ONE)
    assert set(proxy._SUB_LIST) == set(LIST) and set(proxy._SUB_MAP) == set(MAP), "the cleaner walks a different keyword set"
    assert set(proxy.REASONING_PATHS) == set(REWRITTEN), "the rewritten paths changed (the embeddings path must not be)"
    assert set(proxy.REASONING_PATHS) <= set(proxy.GATED_PATHS), "a cleaned body must be a path whose model is parsed"
    defaults = {n: set(re.findall(r"http://10\.10\.50\.122:(\d+)", SRC[n])) for n in SRC}
    assert defaults == {n: {"8090"} for n in SRC}, f"the default upstream differs or is the embeddings port: {defaults}"
    listed = sorted(f.name for f in (HERE / "tests").glob("test_*.py") if f.name not in DOCS)
    assert not listed, f"tests missing from the table in docs/index.md: {listed}"
    assert "test_properties.py" in DOCS


prop("defaults agree on the llama-server port in proxy, plugin and installer; cleaned paths are parsed paths; every test file is documented", t_static)

print()
if FAILS:
    print(f"{len(FAILS)} FAILED")
    raise SystemExit(1)
print("all property tests passed")
