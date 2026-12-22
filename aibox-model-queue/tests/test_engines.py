"""Black-box parity of the two engines: proxy.py and the Rust binary in gateway/.

Each engine runs as a subprocess against a fake aiohttp upstream, and one list of
scenarios runs against it over real sockets. The Python engine always runs; the Rust
engine runs when MODEL_QUEUE_BINARY names a binary (gateway/build.sh makes one).

Run:  python tests/test_engines.py
      MODEL_QUEUE_BINARY=gateway/dist/model-queue python tests/test_engines.py
Exit 0 = all pass. Needs aiohttp and Linux. MODEL_QUEUE_TEST_SEED changes the random
request bodies; MODEL_QUEUE_TEST_SLOW=1 adds the 30 s connect-timeout scenario.
"""
import asyncio
import gzip
import json
import os
import pathlib
import random
import signal
import socket
import sys
import tempfile
import time

from aiohttp import ClientError, ClientSession, web

HERE = pathlib.Path(__file__).resolve().parent.parent
BINARY = os.environ.get("MODEL_QUEUE_BINARY", "")
SEED = int(os.environ.get("MODEL_QUEUE_TEST_SEED", "20261221"))
ALIASES = {"fast": {"model": "m", "reasoning_effort": "none"}, "plain": {"model": "m"}}
CHAT = "/v1/chat/completions"
FAILS = []


def check(cond, label):
    print(("  [ ok ] " if cond else "  [FAIL] ") + label)
    if not cond:
        FAILS.append(label)


# ---------------------------------------------------------------------------- fake upstream

class Upstream:
    """Records every request; the X-Test header (JSON) chooses how it answers."""

    def __init__(self):
        self.seen = []
        self.cancelled = []
        self.events = {}

    def event(self, name):
        return self.events.setdefault(name, asyncio.Event())

    async def handle(self, request):
        body = await request.read()
        plan = json.loads(request.headers.get("X-Test", "{}"))
        self.seen.append({"method": request.method, "path": request.raw_path,
                          "headers": request.headers.copy(), "body": body,
                          "tag": plan.get("tag")})
        try:
            return await self.answer(request, plan)
        except (asyncio.CancelledError, ConnectionError):
            self.cancelled.append(plan.get("tag"))
            raise

    async def answer(self, request, plan):
        if "hold" in plan:  # no headers until the event is set
            await self.event(plan["hold"]).wait()
        if "lockstep" in plan:  # chunk i is sent only once the client has seen chunk i-1
            resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await resp.prepare(request)
            for i in range(plan["lockstep"]):
                await resp.write(b"data: %d\n\n" % i)
                await self.event(f"{plan['tag']}-{i}").wait()
            await resp.write(b"data: [DONE]\n\n")
            return resp
        if "stall_after" in plan:  # one chunk, then silence
            resp = web.StreamResponse()
            await resp.prepare(request)
            await resp.write(plan["stall_after"].encode())
            await asyncio.sleep(30)
            return resp
        if "pace" in plan:  # `pace` chunks, `every` seconds apart
            resp = web.StreamResponse()
            await resp.prepare(request)
            for _ in range(plan["pace"]):
                await asyncio.sleep(plan["every"])
                await resp.write(b"x")
            return resp
        if "cut" in plan:  # the upstream dies in the middle of the body
            resp = web.StreamResponse()
            await resp.prepare(request)
            await resp.write(b"partial")
            await asyncio.sleep(0.2)
            request.transport.close()
            return resp
        if "blob" in plan:
            return web.Response(body=random.Random(plan["blob"]).randbytes(plan["size"]))
        status = plan.get("status", 200)
        headers = [("X-Up", "yes"), ("Content-Type", "application/json")]
        headers += [("Set-Cookie", c) for c in plan.get("cookies", [])]
        if status in (204, 304):
            return web.Response(status=status)
        return web.Response(status=status, body=plan.get("body", '{"ok": true}').encode(),
                            headers=headers)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Engine:
    def __init__(self, kind, upstream_url, **env):
        self.kind = kind
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        base = {k: v for k, v in os.environ.items() if not k.startswith("MODEL_PROXY_")}
        base.update(MODEL_PROXY_UPSTREAM=upstream_url, MODEL_PROXY_PORT=str(self.port),
                    MODEL_PROXY_ALIASES=json.dumps(ALIASES), PYTHONDONTWRITEBYTECODE="1")
        base.update({f"MODEL_PROXY_{k}": str(v) for k, v in env.items()})
        self.env = base
        self.log_file = tempfile.TemporaryFile()

    @property
    def command(self):
        if self.kind == "python":
            return [sys.executable, str(HERE / "proxy.py")]
        return [str(pathlib.Path(BINARY).resolve())]

    async def __aenter__(self):
        self.proc = await asyncio.create_subprocess_exec(
            *self.command, env=self.env, stdout=self.log_file, stderr=self.log_file)
        for _ in range(200):
            try:
                _, writer = await asyncio.open_connection("127.0.0.1", self.port)
                writer.close()
                break
            except OSError:
                if self.proc.returncode is not None:
                    raise RuntimeError(f"{self.kind} engine exited: {self.log()}")
                await asyncio.sleep(0.02)
        self.http = ClientSession(auto_decompress=False)
        return self

    async def __aexit__(self, *exc):
        await self.http.close()
        if self.proc.returncode is None:
            self.proc.kill()
            await self.proc.wait()
        if "panicked" in self.log():
            check(False, f"{self.kind} engine panicked")

    def log(self):
        self.log_file.seek(0)
        return self.log_file.read().decode("utf-8", "replace")

    async def request(self, method, path, *, plan=None, headers=None, **kw):
        headers = dict(headers or {})
        if plan:
            headers["X-Test"] = json.dumps(plan)
        async with self.http.request(method, self.url + path, headers=headers, **kw) as r:
            return r.status, r.headers, await r.read()

    async def post(self, body, path=CHAT, **kw):
        if isinstance(body, (dict, list)):
            body = json.dumps(body)
        return await self.request("POST", path, data=body, **kw)

    async def status(self, **kw):
        return json.loads((await self.request("GET", "/_proxy/status", **kw))[2])

    async def until(self, predicate, seconds=3.0):
        end = time.monotonic() + seconds
        while True:
            st = await self.status()
            if predicate(st) or time.monotonic() > end:
                return st
            await asyncio.sleep(0.02)

    async def raw(self, method="POST", path=CHAT, body=b"", headers=()):
        """A bare connection, so the test decides when to hang up."""
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        head = [f"{method} {path} HTTP/1.1", "Host: x", *headers]
        if body and not any(h.lower().startswith("transfer-encoding") for h in headers):
            head.append(f"Content-Length: {len(body)}")
        writer.write(("\r\n".join(head) + "\r\n\r\n").encode() + body)
        await writer.drain()
        return reader, writer


async def wait_for(predicate, seconds=3.0):
    end = time.monotonic() + seconds
    while not predicate() and time.monotonic() < end:
        await asyncio.sleep(0.02)
    return predicate()


async def read_all(reader, seconds=5.0):
    out = b""
    try:
        while chunk := await asyncio.wait_for(reader.read(65536), seconds):
            out += chunk
    except (asyncio.TimeoutError, ConnectionError):
        pass
    return out


def chat(model="m", **extra):
    return json.dumps({"model": model, "messages": [], **extra}).encode()


def x_test(**plan):
    return f"X-Test: {json.dumps(plan)}"


# ---------------------------------------------------------------------------- scenarios

async def s_status_and_relay(e, up):
    code, headers, body = await e.request("GET", "/_proxy/status")
    want = {"upstream": e.env["MODEL_PROXY_UPSTREAM"], "auth": False, "current_model": None,
            "active": 0, "queued": [], "reasoning_off_translated": 0,
            "reasoning_off_forwarded": 0, "tool_schema_keywords_dropped": 0, "alias_rewrites": 0}
    check(code == 200 and body == json.dumps(want).encode()
          and headers["Content-Type"] == "application/json; charset=utf-8"
          and headers.get("Content-Length") == str(len(body)),
          "status: same keys, order and formatting")
    n = len(up.seen)
    code, _, body = await e.request("HEAD", "/_proxy/status")
    check(code == 200 and body == b"" and len(up.seen) == n, "status answers HEAD itself")
    await e.request("GET", "/_proxy/%73tatus")
    check(len(up.seen) == n, "status matches the decoded path")
    await e.request("POST", "/_proxy/status", data=b"x")
    await e.request("GET", "/_proxy/status/")
    check([r["path"] for r in up.seen[n:]] == ["/_proxy/status", "/_proxy/status/"],
          "other methods and paths near status are relayed")

    raw = b'{ "model" : "m",\n "messages" : [ ], "t": 1.50, "u": "\\u00e9" }'
    for path in (CHAT, "/v1/embeddings", "/v1/anything"):
        await e.post(raw, path=path)
        check(up.seen[-1]["body"] == raw, f"unchanged body is relayed byte for byte on {path}")
    blob = random.Random(1).randbytes(300_000)
    code, _, _ = await e.request("PUT", "/upload", data=blob)
    check(code == 200 and up.seen[-1]["body"] == blob and up.seen[-1]["method"] == "PUT",
          "a binary PUT body arrives intact")
    _, _, got = await e.request("GET", "/blob", plan={"blob": 7, "size": 3_000_000})
    check(got == random.Random(7).randbytes(3_000_000), "a 3 MB binary answer arrives intact")

    for method in ("GET", "DELETE", "PATCH", "OPTIONS", "PROPFIND"):
        await e.request(method, "/v1/models")
        check(up.seen[-1]["method"] == method and up.seen[-1]["path"] == "/v1/models",
              f"method {method} is relayed")
    for sent, arrives in (("/v1/models?x=%20+&y=a%26b&empty=&x=2", None),
                          ("/a%2Fb/%63%20d//e", "/a%2Fb/c%20d//e"),
                          ("/p?", "/p")):
        r, w = await e.raw("GET", sent, headers=["Connection: close"])
        await read_all(r)
        w.close()
        check(up.seen[-1]["path"] == (arrives or sent),
              f"path and query {sent} -> {up.seen[-1]['path']}")
    r, w = await e.raw("GET", "/x/../v1/./models", headers=["Connection: close"])
    await read_all(r)
    w.close()
    check(up.seen[-1]["path"] == "/v1/models", "dot segments are resolved")

    code, headers, body = await e.request(
        "GET", "/h", headers={"X-Custom": "a b", "Authorization": "Bearer keep"},
        plan={"status": 201, "body": "made"})
    sent = up.seen[-1]["headers"]
    check(code == 201 and body == b"made" and headers["X-Up"] == "yes",
          "status code, headers and body of the answer are relayed")
    check(sent["X-Custom"] == "a b" and sent["Authorization"] == "Bearer keep",
          "request headers are relayed (no token configured)")
    check(sent["Host"] == e.env["MODEL_PROXY_UPSTREAM"].split("//")[1], "Host names the upstream")
    check(headers.get("Transfer-Encoding") == "chunked" and "Content-Length" not in headers,
          "the relayed answer is re-framed (hop-by-hop headers are not copied)")

    async with e.http.get(e.url + "/h",
                          headers={"X-Test": json.dumps({"cookies": ["a=1", "b=2"]})}) as r:
        cookies = r.headers.getall("Set-Cookie")
    want = ["b=2"] if e.kind == "python" else ["a=1", "b=2"]
    check(cookies == want, f"repeated response headers: {e.kind} relays {cookies}")
    await e.post(b"", path="/v1/x")
    check(up.seen[-1]["headers"].get("Content-Length") == "0", "empty POST announces length 0")
    for code_in in (204, 304):
        code, _, body = await e.request("GET", "/n", plan={"status": code_in})
        check(code == code_in and body == b"", f"{code_in} is relayed without a body")
    code, _, body = await e.request("HEAD", "/v1/models")
    check(code == 200 and body == b"" and up.seen[-1]["method"] == "HEAD", "HEAD is relayed")
    r, w = await e.raw("GET", "/v1/models", headers=["Expect: 100-continue",
                                                       "Connection: close"])
    check(b"HTTP/1.1 200 OK" in await read_all(r), "Expect: 100-continue on a GET is harmless")
    w.close()

    n = len(up.seen)
    r, w = await e.raw("POST", "/c", b"3\r\nabc\r\n0\r\n\r\n",
                       ["Transfer-Encoding: chunked", "Connection: close"])
    answer = await read_all(r)
    w.close()
    if e.kind == "python":
        # proxy.py forwards Transfer-Encoding next to Content-Length (see the docs)
        check(answer.split()[1] == b"400" and len(up.seen) == n,
              "a chunked request body is refused by the upstream (python)")
    else:
        check(answer.split()[1] == b"200" and up.seen[-1]["body"] == b"abc",
              "a chunked request body is relayed (rust)")
        packed = gzip.compress(chat("fast"))
        await e.post(packed, headers={"Content-Encoding": "gzip"})
        check(up.seen[-1]["body"] == packed, "a compressed request is relayed as sent (rust)")


async def s_rewrites(e, up):
    before = await e.status()
    await e.post({"model": "fast", "messages": [], "reasoning": {"enabled": True}})
    check(json.loads(up.seen[-1]["body"]) ==
          {"model": "m", "messages": [], "reasoning_effort": "none"},
          "alias rewrites the model and forces its fields")
    await e.post({"model": "plain", "reasoning": {"enabled": False}}, path="/v1/embeddings")
    check(json.loads(up.seen[-1]["body"]) == {"model": "m", "reasoning": {"enabled": False}},
          "embeddings: alias only, no reasoning translation")
    tools = [{"type": "function", "function": {"name": "f", "parameters": {
        "type": "object", "properties": {"pattern": {"type": "string", "pattern": "\\S",
                                                       "maxLength": 9}}}}},
             {"type": "function", "function": {"name": "g"}}]
    await e.post({"model": "m", "tools": tools, "reasoning": {"effort": "none"}})
    got = json.loads(up.seen[-1]["body"])
    check(got["tools"][0]["function"]["parameters"]["properties"] == {"pattern": {"type": "string"}}
          and got["tools"][1]["function"]["parameters"] == {"type": "object", "properties": {}}
          and got["reasoning_effort"] == "none", "tool schemas cleaned, reasoning translated")
    # Accepted by Python's parser, so they must not switch the rewrites off.
    odd = b'{"model":"fast","x":NaN,"y":"cut \\ud83d","z":-Infinity}'
    await e.post(odd)
    body = up.seen[-1]["body"]
    check(b'"cut \\ud83d"' in body and b"NaN" in body and b"-Infinity" in body
          and json.loads(body)["model"] == "m",
          "NaN, Infinity and an unpaired surrogate are rewritten, not skipped")
    deep = json.loads("[" * 400 + "]" * 400)
    await e.post({"model": "fast", "deep": deep})
    check(json.loads(up.seen[-1]["body"])["model"] == "m", "a deeply nested body is rewritten")
    for junk in (b"{", b"[1,2]", b'"text"', b"\xff\xfe\x00", b""):
        code, _, _ = await e.post(junk)
        check(code == 200 and up.seen[-1]["body"] == junk, f"non-object body {junk!r} is relayed")
    after = await e.status()
    delta = {k: after[k] - before[k] for k in after if k.startswith(("reasoning", "tool", "alias"))}
    check(delta == {"reasoning_off_translated": 1, "reasoning_off_forwarded": 4,
                    "tool_schema_keywords_dropped": 3, "alias_rewrites": 4},
          f"status counters ({delta})")

    for bad in ({"model": "m", "tools": 5}, {"model": "m", "tools": [{"function": {
            "parameters": {"type": "string", "anyOf": 5}}}]}):
        code, _, _ = await e.post(bad)
        if e.kind == "python":
            check(code == 500, "wrong-typed schema answers 500 (python)")
        else:
            check(code == 200 and up.seen[-1]["body"] == json.dumps(bad).encode(),
                  "wrong-typed schema is relayed unchanged (rust)")
    check((await e.status())["active"] == 0, "no slot is left behind")

    # NaN sends the Rust engine down its lenient path, which uses U+F8FF internally.
    shapes = {"a": "a\uf8ffs2024\uf8ffb", "b": "\uf8ffsize!\uf8ff", "c": "ab\uf8ffnNaN\uf8ffcd",
              "d": "\uf8ff", "\uf8ffsd800\uf8ff": "\uf8ffm\uf8ff"}
    for ascii_only in (True, False):
        sent = json.dumps({"model": "fast", "x": float("nan"), **shapes},
                          ensure_ascii=ascii_only).encode()
        await e.post(sent)
        want = {"model": "m", "x": float("nan"), **shapes, "reasoning_effort": "none"}
        try:
            got = json.dumps(json.loads(up.seen[-1]["body"]))
        except ValueError as exc:
            got = f"not JSON: {exc}"
        check(got == json.dumps(want),
              f"U+F8FF in client text survives (ensure_ascii={ascii_only}): {got[:300]}")

    for key in ("$serde_json::private::RawValue", "$serde_json::private::Number"):
        for spelled in (key, "\\u0024" + key[1:], key.replace("private", "\\u0070rivate")):
            marker = {"KEY": "[1,2]"}
            body = json.dumps({"model": "fast", "tools": [{"type": "function", "function": {
                "name": "f", "parameters": {"type": "object", "properties": {}, "maxLength": 1,
                                            "default": marker}}}], "reasoning": marker,
                "$defs": {"$ref": "$x"}}).replace("KEY", spelled).encode()
            want = json.loads(body)
            want.update(model="m", reasoning_effort="none")
            del want["reasoning"], want["tools"][0]["function"]["parameters"]["maxLength"]
            n, before = len(up.seen), await e.status()
            code, _, _ = await e.post(body)
            after = await e.status()
            got = json.loads(up.seen[-1]["body"]) if len(up.seen) > n else None
            check(code == 200 and got == want
                  and after["alias_rewrites"] == before["alias_rewrites"] + 1,
                  f"a key spelled {spelled} is kept and the body rewritten ({code}, {got})"[:400])


async def s_streaming(e, up):
    r, w = await e.raw(body=chat(stream=True), headers=[x_test(lockstep=5, tag="ls")])
    head = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 3)
    check(b"text/event-stream" in head, "streaming headers arrive first")
    for i in range(5):
        try:
            await asyncio.wait_for(r.readuntil(b"data: %d\n\n" % i), 3)
        except asyncio.TimeoutError:
            check(False, f"chunk {i} arrives before the upstream sends the next")
            break
        up.event(f"ls-{i}").set()
    else:
        check(True, "every chunk is forwarded before the upstream sends the next")
    check(b"[DONE]" in await asyncio.wait_for(r.readuntil(b"[DONE]"), 3), "the stream completes")
    w.close()


async def s_gate(e, up):
    done = []

    async def one(tag, model):
        code, _, _ = await e.post(chat(model), plan={"tag": tag, "hold": tag})
        done.append(tag)
        return code

    a1 = asyncio.create_task(one("g-a1", "A"))
    a2 = asyncio.create_task(one("g-a2", "A"))
    st = await e.until(lambda s: s["active"] == 2)
    check(st["active"] == 2 and st["current_model"] == "A", "same model runs concurrently")
    b = asyncio.create_task(one("g-b", "B"))
    await e.until(lambda s: s["queued"] == ["B"])
    a3 = asyncio.create_task(one("g-a3", "A"))
    st = await e.until(lambda s: len(s["queued"]) == 2)
    check(st["queued"] == ["B", "A"] and st["active"] == 2,
          "a later same-model request does not overtake a waiting model")
    code, _, _ = await e.request("GET", "/v1/models")
    check(code == 200, "ungated paths pass while the box is held")
    for tag in ("g-a1", "g-a2"):
        up.event(tag).set()
    st = await e.until(lambda s: s["current_model"] == "B")
    check(st["current_model"] == "B" and st["queued"] == ["A"], "the other model goes next")
    up.event("g-b").set()
    st = await e.until(lambda s: s["current_model"] == "A" and s["active"] == 1)
    check(st["queued"] == [] and st["active"] == 1, "then the request queued behind it")
    up.event("g-a3").set()
    check(await asyncio.gather(a1, a2, b, a3) == [200] * 4, "all queued requests succeed")
    order = [r["tag"] for r in up.seen if (r["tag"] or "").startswith("g-")]
    check(order[2:] == ["g-b", "g-a3"], f"upstream saw them in FIFO order ({order})")
    st = await e.status()
    check(st["active"] == 0 and st["current_model"] is None, "the box is free afterwards")


async def s_disconnect(e, up):
    async def hang_up(label, plan, read_first):
        r, w = await e.raw(body=chat("A"), headers=[x_test(**plan)])
        if read_first:
            await asyncio.wait_for(r.readuntil(b"data: 0"), 3)
        st = await e.until(lambda s: s["active"] == 1)
        await wait_for(lambda: up.seen and up.seen[-1]["tag"] == plan["tag"])
        check(st["active"] == 1, f"{label}: the request holds a slot")
        w.close()
        st = await e.until(lambda s: s["active"] == 0)
        check(st["active"] == 0 and st["current_model"] is None, f"{label}: hang-up frees the slot")
        check(await wait_for(lambda: plan["tag"] in up.cancelled),
              f"{label}: the upstream connection is closed")

    await hang_up("mid-stream", {"lockstep": 2, "tag": "d-stream"}, True)
    await hang_up("before the answer", {"hold": "never", "tag": "d-head"}, False)

    async def held(tag, model):
        return await e.post(chat(model), plan={"tag": tag, "hold": tag})

    a = asyncio.create_task(held("q-a", "A"))
    await e.until(lambda s: s["active"] == 1)
    _, wb = await e.raw(body=chat("B"), headers=[x_test(tag="q-b")])
    await e.until(lambda s: s["queued"] == ["B"])
    a2 = asyncio.create_task(held("q-a2", "A"))
    await e.until(lambda s: s["queued"] == ["B", "A"])
    wb.close()
    if e.kind == "rust":
        st = await e.until(lambda s: s["queued"] == [] and s["active"] == 2)
        check(st["queued"] == [] and st["active"] == 2,
              "a queued client that hangs up leaves; those behind it join (rust)")
    else:
        # proxy.py drops the waiter. Whether the one behind it joins now or at the next
        # release depends on asyncio: from Python 3.13 a cancelled Condition.wait() wakes
        # another waiter, earlier versions wake nobody.
        st = await e.until(lambda s: "B" not in s["queued"])
        check("B" not in st["queued"], "a queued client that hangs up leaves the queue (python)")
    up.event("q-a").set()
    up.event("q-a2").set()
    await asyncio.gather(a, a2)
    check(not any(r["tag"] == "q-b" for r in up.seen), "the abandoned request never went upstream")
    st = await e.status()
    check(st["active"] == 0 and st["queued"] == [], "nothing is left over")


def cpu_seconds(pid):
    fields = pathlib.Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")


async def s_disconnect_tail(e, up):
    """The client sends more bytes after its request, then goes away before the answer
    is over. The server must not depend on having read them."""
    tails = {"a stray CRLF": b"\r\n",
             "a pipelined request": b"POST /v1/chat/completions HTTP/1.1\r\nHo"}

    async def open_with_tail(tag, plan, tail, model="A", read_first=False, state=None):
        r, w = await e.raw(body=chat(model), headers=[x_test(tag=tag, **plan)])
        await e.until(state)
        if read_first:
            await asyncio.wait_for(r.readuntil(b"data: 0"), 3)
        w.write(tail)
        await w.drain()
        await asyncio.sleep(0.2)
        return r, w

    async def freed(label, tag):
        st = await e.until(lambda s: s["active"] == 0 and s["queued"] == [])
        check(st["active"] == 0 and st["queued"] == [], f"{label}: the slot is freed ({st['active']})")
        check(await wait_for(lambda: tag in up.cancelled), f"{label}: the upstream is closed")

    holding = lambda s: s["active"] == 1
    for number, (name, tail) in enumerate(tails.items()):
        tag = f"tw{number}"
        _, w = await open_with_tail(tag, {"hold": "never"}, tail, state=holding)
        await wait_for(lambda: any(r["tag"] == tag for r in up.seen))
        used = cpu_seconds(e.proc.pid)
        await asyncio.sleep(1.0)
        used = cpu_seconds(e.proc.pid) - used
        check(used < 0.2, f"waiting with {name} unread: no busy loop ({used:.2f} CPU s in 1 s)")
        w.close()
        await freed(f"waiting, {name}", tag)

        tag = f"ts{number}"
        _, w = await open_with_tail(tag, {"lockstep": 2}, tail, read_first=True, state=holding)
        w.close()
        await freed(f"streaming, {name}", tag)

        tag = f"tq{number}"
        held = asyncio.create_task(e.post(chat("A"), plan={"tag": tag + "-held", "hold": tag}))
        await e.until(holding)
        _, w = await open_with_tail(tag, {}, tail, model="B", state=lambda s: s["queued"] == ["B"])
        w.close()
        st = await e.until(lambda s: s["queued"] == [])
        check(st["queued"] == [], f"queued, {name}: the request leaves the queue ({st['queued']})")
        up.event(tag).set()
        await held
        await asyncio.sleep(0.2)
        check(not any(r["tag"] == tag for r in up.seen),
              f"queued, {name}: it never goes upstream")

    _, w = await e.raw(body=chat("A"), headers=[x_test(tag="half", hold="never")])
    await e.until(holding)
    await wait_for(lambda: any(r["tag"] == "half" for r in up.seen))
    w.write_eof()
    await freed("a half-close while waiting", "half")
    w.close()


async def s_errors(e, up):
    err = '{"error":{"message":"Failed to initialize samplers"}}'
    code, _, body = await e.post(chat(), plan={"status": 400, "body": err})
    check(code == 400 and body == err.encode(), "an upstream 400 is relayed unchanged")
    check(await wait_for(lambda: "upstream 400 for POST /v1/chat/completions (model=m): "
                         + err in e.log()), "and its body is logged")
    code, _, body = await e.post(chat(), plan={"status": 500, "body": "y" * 1000})
    await wait_for(lambda: "upstream 500" in e.log())
    check(code == 500 and "y" * 300 in e.log() and "y" * 301 not in e.log(),
          "the logged excerpt stops at 300 bytes")
    r, w = await e.raw(body=chat(), headers=[x_test(cut=True)])
    answer = await read_all(r)
    w.close()
    check(b"partial" in answer and not answer.endswith(b"0\r\n\r\n"),
          "an upstream that dies mid-body ends the client connection without a final chunk")
    st = await e.until(lambda s: s["active"] == 0)
    check(st["active"] == 0, "and frees the slot")


async def s_auth(kind, up, url):
    async with Engine(kind, url, TOKEN="s3cret") as e:
        unauthorized = (b'{"error": {"message": "missing or invalid bearer token", '
                        b'"type": "unauthorized"}}')
        n = len(up.seen)
        for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": "Bearer s3cret0"},
                        {"Authorization": "s3cret"}):
            code, got, body = await e.request("POST", CHAT, data=chat(), headers=headers)
            check(code == 401 and body == unauthorized and got["WWW-Authenticate"] == "Bearer",
                  f"401 for {headers}")
        code, _, _ = await e.request("GET", "/_proxy/status")
        check(code == 401 and len(up.seen) == n, "status is protected; nothing went upstream")
        code, _, _ = await e.post(b"x" * 8_000_000)
        check(code == 401, "a large unauthorized upload still receives its 401")
        good = {"Authorization": "Bearer s3cret"}
        code, _, _ = await e.post(chat(), headers=good)
        check(code == 200 and "Authorization" not in up.seen[-1]["headers"],
              "the token is accepted and not forwarded")
        code, _, body = await e.request("GET", "/_proxy/status", headers=good)
        check(json.loads(body)["auth"] is True and b"s3cret" not in body
              and "s3cret" not in e.log(), "status shows auth without the token; nor does the log")


async def s_limit(kind, up, url):
    async with Engine(kind, url, MAX_BODY_MB="1") as e:
        too_large = (b'{"error": {"message": "request body exceeds the 1 MiB limit '
                     b'(MODEL_PROXY_MAX_BODY_MB)", "type": "request_entity_too_large"}}')
        n = len(up.seen)
        code, _, _ = await e.post(b"x" * 1048576)
        check(code == 200, "a body of exactly the limit passes")
        for size in (1048577, 8_000_000):
            code, _, body = await e.post(b"x" * size)
            check(code == 413 and body == too_large, f"{size} bytes get the 413 JSON")
        check(len(up.seen) == n + 1, "an oversized body never reaches the upstream")
        chunk = b"10000\r\n" + b"x" * 0x10000 + b"\r\n"
        r, w = await e.raw("POST", CHAT, chunk * 20 + b"0\r\n\r\n",
                           ["Transfer-Encoding: chunked"])
        head = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 3)
        check(head.split()[1] == b"413", "a chunked body over the limit gets 413")
        w.close()
        code, _, _ = await e.post(chat())
        check(code == 200, "the engine keeps serving")


async def s_negative_limit(kind, up, url):
    async with Engine(kind, url, MAX_BODY_MB="-1") as e:
        code, _, _ = await e.post(b"x")
        check(code == 413, "MAX_BODY_MB=-1 refuses a body")
        code, _, _ = await e.request("GET", "/v1/models")
        check(code == (413 if kind == "python" else 200),
              f"MAX_BODY_MB=-1 and a request without a body: {kind} answers {code}")


async def s_timeouts(kind, up, url):
    async with Engine(kind, url, READ_TIMEOUT="0.6") as e:
        start = time.monotonic()
        code, headers, body = await e.post(chat(), plan={"hold": "never", "tag": "t-504"})
        check(code == 504 and body ==
              b'{"error": {"message": "upstream timed out", "type": "gateway_timeout"}}'
              and time.monotonic() - start < 10, "a silent upstream gives the 504 JSON")
        check((await e.status())["active"] == 0, "and the slot is freed")
        r, w = await e.raw(body=chat(), headers=[x_test(stall_after="first", tag="t-mid")])
        start = time.monotonic()
        answer = await read_all(r)
        w.close()
        check(b"first" in answer and not answer.endswith(b"0\r\n\r\n")
              and time.monotonic() - start < 10, "silence mid-stream cuts the connection")
        st = await e.until(lambda s: s["active"] == 0)
        check(st["active"] == 0, "and frees the slot")
    # A wide margin between the pause and the limit, so that load cannot fail this.
    async with Engine(kind, url, READ_TIMEOUT="3") as e:
        code, _, body = await e.post(chat(), plan={"pace": 8, "every": 0.5})
        check(code == 200 and body == b"x" * 8,
              "READ_TIMEOUT bounds silence, not the total request time")
        size = 30_000_000
        async with e.http.get(e.url + "/blob",
                              headers={"X-Test": json.dumps({"blob": 3, "size": size})}) as resp:
            await asyncio.sleep(4.5)  # a slow reader is not a silent upstream
            total = 0
            async for piece in resp.content.iter_any():
                total += len(piece)
        check(total == size, f"a client that reads late gets the whole answer ({total})")


async def s_acquire_timeout(kind, up, url):
    async with Engine(kind, url, ACQUIRE_TIMEOUT="0.4") as e:
        a = asyncio.create_task(e.post(chat("A"), plan={"hold": "at", "tag": "at"}))
        await e.until(lambda s: s["active"] == 1)
        r, w = await e.raw(body=chat("B"))
        answer = await read_all(r, 3)
        w.close()
        head, _, body = answer.partition(b"\r\n\r\n")
        lower = head.lower()
        check(head.split()[1] == b"504" and body == b"" and b"content-type: text/plain" in lower
              and b"connection: close" in lower and b"content-length: 0" in lower,
              f"a queued request gives up with an empty 504 ({answer!r})")
        st = await e.status()
        check(st["queued"] == [] and st["active"] == 1, "and leaves the queue")
        up.event("at").set()
        await a


async def s_unreachable(kind, up, url):
    async with Engine(kind, f"http://127.0.0.1:{free_port()}") as e:
        code, _, body = await e.post(chat())
        check(code == 502 and body ==
              b'{"error": {"message": "upstream unreachable", "type": "bad_gateway"}}',
              "nothing listening upstream gives the 502 JSON")
        check((await e.status())["active"] == 0, "and the slot is freed")


async def s_connect_timeout(kind, up, url):
    async with Engine(kind, "http://10.255.255.1:9") as e:
        start = time.monotonic()
        code, _, _ = await e.request("GET", "/v1/models")
        took = time.monotonic() - start
        check(code == 504 and 28 < took < 40, f"connect gives up after 30 s ({code}, {took:.0f}s)")


async def s_shutdown(kind, up, url):
    async with Engine(kind, url, HOST="127.0.0.1, 127.0.0.2") as e:
        r2, w2 = await asyncio.open_connection("127.0.0.2", e.port)
        w2.write(b"GET /_proxy/status HTTP/1.1\r\nHost: x\r\n\r\n")
        check(b"200" in await asyncio.wait_for(r2.readline(), 3), "every listed address is served")
        silent = await asyncio.open_connection("127.0.0.1", e.port)
        r, w = await e.raw(body=chat(stream=True), headers=[x_test(lockstep=2, tag="sd")])
        await asyncio.wait_for(r.readuntil(b"data: 0\n\n"), 3)
        e.proc.send_signal(signal.SIGTERM)
        refused, end = False, time.monotonic() + 10
        while not refused and time.monotonic() < end:
            try:
                (await asyncio.open_connection("127.0.0.1", e.port))[1].close()
                await asyncio.sleep(0.02)
            except OSError:
                refused = True
        check(refused, "SIGTERM: no new connections")
        check(e.proc.returncode is None, "SIGTERM: waits for the response in flight")
        up.event("sd-0").set()
        up.event("sd-1").set()
        answer = await read_all(r, 3)
        check(b"data: 1" in answer and b"[DONE]" in answer and answer.endswith(b"0\r\n\r\n"),
              "SIGTERM: the in-flight stream finishes completely")
        try:
            code = await asyncio.wait_for(e.proc.wait(), 5)
        except asyncio.TimeoutError:
            code = None
        check(code == 0, f"SIGTERM: exit 0 despite idle connections (got {code})")
        for writer in (w, w2, silent[1]):
            writer.close()


async def s_bad_config(kind, up, url):
    cases = [{"ALIASES": "[1]"}, {"ALIASES": '{"a": {}}'}, {"ALIASES": "{"}, {"PORT": "x"},
             {"LOG": "loud"}, {"READ_TIMEOUT": "soon"}, {"MAX_BODY_MB": "inf"}]
    if kind == "rust":
        cases.append({"UPSTREAM": "https://example.invalid"})
    for env in cases:
        e = Engine(kind, url, **env)
        proc = await asyncio.create_subprocess_exec(
            *e.command, env=e.env, stdout=e.log_file, stderr=e.log_file)
        try:
            code = await asyncio.wait_for(proc.wait(), 5)
        except asyncio.TimeoutError:
            proc.kill()
            code = await proc.wait() and None
        check(code not in (0, None), f"refuses to start with {env}")
        if "UPSTREAM" in env:
            check("no TLS support" in e.log(), "and says why https is refused")


# ---------------------------------------------------------------------------- differential

HOSTILE = ["pattern", "minLength", "maxLength", "minItems", "maxItems"]
ONE = ["items", "additionalProperties", "not", "contains", "propertyNames"]
MANY = ["anyOf", "oneOf", "allOf", "prefixItems"]
MAPS = ["properties", "$defs", "definitions", "patternProperties"]


class Bodies:
    def __init__(self, seed):
        self.r = random.Random(seed)

    def text(self):
        pool = ["a", "b ", '"', "\\", "\n", "\x01", "é", "漢", "\U0001f600", "\u2028", "</s>",
                "\ud83d", "\udc00", "pattern", "\uf8ff", "NaN", "{[", "\x7f",
                "\uf8ffs2024\uf8ff", "\uf8ffsize!\uf8ff", "\uf8ffnNaN\uf8ff", "\uf8ffm\uf8ff",
                "s2024", "$serde_json::private::RawValue", "$serde_json::private::Number", "$"]
        if self.r.random() < 0.05:
            return self.r.choice(pool[-3:])  # whole strings: the private keys and "$"
        return "".join(self.r.choice(pool) for _ in range(self.r.randrange(6)))

    def scalar(self):
        return self.r.choice([None, True, False, 0, 1, -7, 2**70, 1.5, -0.0, 1e300,
                              float("nan"), float("inf"), float("-inf"), "", self.text()])

    def junk(self, depth=2):
        roll = self.r.random()
        if depth == 0 or roll < 0.6:
            return self.scalar()
        if roll < 0.8:
            return [self.junk(depth - 1) for _ in range(self.r.randrange(3))]
        return {self.text(): self.junk(depth - 1) for _ in range(self.r.randrange(3))}

    def schema(self, depth=3):
        node = {}
        for _ in range(self.r.randrange(5)):
            kind = self.r.randrange(7)
            if kind == 0:
                node[self.r.choice(HOSTILE)] = self.scalar()
            elif kind == 1:
                node["type"] = self.r.choice(["object", "string", "array", None, ["object"]])
            elif kind == 2 and depth:
                node[self.r.choice(ONE)] = self.r.choice(
                    [self.schema(depth - 1), [self.schema(depth - 1)], True, "x"])
            elif kind == 3 and depth:
                # only values proxy.py can iterate; the others are tested separately
                node[self.r.choice(MANY)] = self.r.choice(
                    [[self.schema(depth - 1), self.scalar()], [], None, 0, "xy",
                     {"maxLength": 1}])
            elif kind == 4 and depth:
                node[self.r.choice(MAPS)] = self.r.choice([
                    {self.r.choice(HOSTILE + [self.text()]): self.schema(depth - 1)},
                    [self.schema(0)], None])
            else:
                node[self.r.choice(["description", "default", "enum", self.text()])] = self.junk()
        return node

    def tool(self):
        roll = self.r.random()
        if roll < 0.1:
            return self.junk(1)
        fn = {"name": self.text()}
        if self.r.random() < 0.85:
            fn["parameters"] = self.schema() if self.r.random() < 0.85 else self.junk(1)
        return {"type": "function", "function": fn if roll > 0.15 else self.scalar()}

    def request(self):
        """(path, body bytes)"""
        r = self.r
        path = r.choice([CHAT] * 5 + ["/v1/completions", "/v1/embeddings", "/api/v0/completions",
                                      "/v1/other"])
        data = {}
        if r.random() < 0.9:
            data["model"] = r.choice(["m", "m", "fast", "plain", "other", "", None, 0, 5, ["fast"]])
        if r.random() < 0.6:
            data["messages"] = [{"role": "user", "content": self.text()}]
        if r.random() < 0.5:
            data["reasoning"] = r.choice(
                [{"enabled": False}, {"enabled": True}, {"enabled": 0}, {"effort": "none"},
                 {"effort": " NONE "}, {"effort": None}, {"effort": "low"}, {}, None, False,
                 "none", {"enabled": False, "effort": "high"}])
        if r.random() < 0.15:
            data["reasoning_effort"] = r.choice(["none", "high", None])
        if r.random() < 0.6:
            data["tools"] = r.choice([[self.tool() for _ in range(r.randrange(4))]] * 6
                                     + [None, [], "abc", {"maxLength": 1}, 0])
        if r.random() < 0.3:
            data[self.text()] = self.junk()
        items = list(data.items())
        r.shuffle(items)
        data = dict(items)
        style = r.randrange(3)
        text = json.dumps(data, indent=2 if style == 1 else None,
                          separators=(",", ":") if style == 2 else None)
        if r.random() < 0.5:
            try:
                text.encode()
                text = json.dumps(data, ensure_ascii=False)
                text.encode()
            except UnicodeEncodeError:
                text = json.dumps(data)
        body = text.encode()
        roll = r.random()
        if roll < 0.02:
            body = body[:-1]  # not JSON any more
        elif roll < 0.04:
            body = json.dumps([data]).encode()
        elif roll < 0.07 and len(data) > 1:
            body = body[:-1] + b', "model": "fast"}'  # duplicate key: the last one wins
        elif roll < 0.09:
            body = b"\xef\xbb\xbf" + body
        return path, body


async def differential(up, url, count=600):
    print(f"-- differential: {count} random bodies, seed {SEED}")
    async with Engine("python", url, LOG="ERROR") as a, Engine("rust", url, LOG="ERROR") as b:
        gen = Bodies(SEED)
        bad, modified = [], 0
        for i in range(count):
            path, body = gen.request()
            got = []
            for engine in (a, b):
                n = len(up.seen)
                code, _, _ = await engine.post(body, path=path)
                got.append((code, up.seen[-1]["body"] if len(up.seen) > n else None))
            (code_a, sent_a), (code_b, sent_b) = got
            if code_a != code_b or (sent_a == body) != (sent_b == body):
                bad.append((i, path, body, got))
            elif sent_a != body:
                modified += 1
                # dumps() keeps key order and tells 1 from 1.0, and NaN equals NaN
                try:
                    same = json.dumps(json.loads(sent_a)) == json.dumps(json.loads(sent_b))
                except ValueError:  # one of them sent something that is not JSON
                    same = False
                if not same:
                    bad.append((i, path, body, got))
        for case in bad[:3]:
            print("  differs:", repr(case)[:600])
        check(not bad, f"both engines send the same JSON upstream ({len(bad)} differ)")
        check(count // 5 < modified < count * 4 // 5,
              f"the mix exercises rewrites and relays ({modified} of {count} rewritten)")
        sa, sb = await a.status(), await b.status()
        check(sa == sb, f"status is identical afterwards ({sa} / {sb})")


# ----------------------------------------------------------------------------

async def main():
    up = Upstream()
    app = web.Application(client_max_size=1 << 28)
    app.router.add_route("*", "/{tail:.*}", up.handle)
    runner = web.AppRunner(app, handler_cancellation=True, access_log=None,
                           auto_decompress=False)
    await runner.setup()
    port = free_port()
    await web.TCPSite(runner, "127.0.0.1", port, shutdown_timeout=0.1).start()
    url = f"http://127.0.0.1:{port}"

    engines = ["python"]
    if BINARY:
        check(os.access(BINARY, os.X_OK), f"MODEL_QUEUE_BINARY is executable ({BINARY})")
        engines.append("rust")
    else:
        print("SKIP: rust engine (MODEL_QUEUE_BINARY is not set; gateway/build.sh builds it)")

    shared = [s_status_and_relay, s_rewrites, s_streaming, s_gate, s_disconnect,
              s_disconnect_tail, s_errors]
    own = [s_auth, s_limit, s_negative_limit, s_timeouts, s_acquire_timeout, s_unreachable, s_shutdown,
           s_bad_config]
    if os.environ.get("MODEL_QUEUE_TEST_SLOW"):
        own.append(s_connect_timeout)
    for kind in engines:
        for scenario in shared + own:
            print(f"-- {kind}: {scenario.__name__[2:]}")
            up.events.clear()
            up.seen.clear()
            up.cancelled.clear()
            try:
                if scenario in shared:
                    async with Engine(kind, url) as e:
                        await asyncio.wait_for(scenario(e, up), 60)
                else:
                    await asyncio.wait_for(scenario(kind, up, url), 90)
            except (asyncio.TimeoutError, asyncio.IncompleteReadError, ClientError, OSError,
                    RuntimeError, ValueError, KeyError, IndexError) as exc:
                check(False, f"{kind} {scenario.__name__}: {type(exc).__name__} {exc}")
    if BINARY:
        await differential(up, url)
    else:
        print("SKIP: differential check (needs the rust engine)")
    await runner.cleanup()

    print()
    if FAILS:
        print(f"{len(FAILS)} FAILED")
        for label in FAILS:
            print("  " + label)
        return 1
    print(f"all engine tests passed ({', '.join(engines)})")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
