"""Tests for model aliases (MODEL_PROXY_ALIASES), unit and through the real handler.

Run:  python tests/test_aliases.py
Exit 0 = all pass. No pytest dependency, same as test_gate.py.
"""
import asyncio
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import proxy  # noqa: E402
from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

FAILS = []


def check(cond, label):
    print(("  [ ok ] " if cond else "  [FAIL] ") + label)
    if not cond:
        FAILS.append(label)


def t_unit():
    check(proxy.load_aliases("") == {} and proxy.load_aliases("  ") == {}, "unset means no aliases")
    good = {"fast": {"model": "m", "reasoning_effort": "none"}}
    check(proxy.load_aliases(json.dumps(good)) == good, "a valid map is loaded as written")
    for bad in ("[]", '{"a": 1}', '{"a": {}}', '{"a": {"model": ""}}', '{"a": {"model": 5}}', "{"):
        try:
            proxy.load_aliases(bad)
            check(False, f"rejects {bad}")
        except ValueError:
            check(True, f"rejects {bad}")

    proxy.ALIASES = {"fast": {"model": "m", "reasoning_effort": "none"}, "plain": {"model": "m"}}
    d = {"model": "fast", "reasoning": {"enabled": True}, "reasoning_effort": "high", "x": 1}
    check(proxy.apply_alias(d) and d == {"model": "m", "reasoning_effort": "none", "x": 1},
          "forced fields win over the client's, other fields survive")
    d = {"model": "plain", "reasoning": {"enabled": False}}
    check(proxy.apply_alias(d) and d == {"model": "m", "reasoning": {"enabled": False}},
          "an alias that forces no effort keeps the client's reasoning switch")
    for model in ("m", "other", None, 5, ["fast"]):
        d = {"model": model}
        check(not proxy.apply_alias(d) and d == {"model": model}, f"model {model!r} is left alone")


async def t_through_handler():
    received = []
    gated = []

    async def upstream(request):
        received.append(await request.read())
        gated.append(proxy.GATE.current)
        return web.json_response({"ok": True})

    up_app = web.Application()
    up_app.router.add_route("*", "/{tail:.*}", upstream)
    up = TestServer(up_app)
    await up.start_server()
    proxy.UPSTREAM = str(up.make_url("")).rstrip("/")
    client = TestClient(TestServer(await proxy._make_app()))
    await client.start_server()
    try:
        await client.post("/v1/chat/completions", data=json.dumps({"model": "fast", "messages": []}))
        got = json.loads(received[-1])
        check(got == {"model": "m", "messages": [], "reasoning_effort": "none"},
              "the upstream receives the real model and the forced fields")
        check(gated[-1] == "m", "the gate sees the real model, so an alias joins its batch")
        raw = b'{"model":"m","messages":[]}'
        await client.post("/v1/chat/completions", data=raw)
        check(received[-1] == raw, "a request without an alias is relayed byte-for-byte")
        status = await (await client.get("/_proxy/status")).json()
        check(status.get("alias_rewrites") == 1, "/_proxy/status counts alias_rewrites")
    finally:
        await client.close()
        await up.close()


async def main():
    t_unit()
    await t_through_handler()
    print()
    if FAILS:
        print(f"{len(FAILS)} FAILED")
        return 1
    print("all alias tests passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
