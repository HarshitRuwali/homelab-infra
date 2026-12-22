"""Overhead of the two engines in front of an instant fake upstream.

The fake upstream, the load generator and the engine under test are separate processes,
pinned to separate physical cores when taskset exists. "direct" is the same load sent to
the upstream with no proxy. Every round measures direct, python and rust in turn; a
figure in the table is the median over the rounds, followed by the smallest and largest.

Run:  python bench/bench_engines.py --binary gateway/dist/model-queue [--json out.json]
Takes about a minute. Linux only. --python picks the interpreter for proxy.py (it needs
aiohttp); the rest uses the standard library.
"""
import argparse
import asyncio
import json
import os
import pathlib
import platform
import shutil
import socket
import statistics
import subprocess
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent.parent
SELF = str(pathlib.Path(__file__).resolve())
PATH = "/v1/chat/completions"
LOAD_PROCESSES = 4
UPSTREAM_PROCESSES = 4
# (make_body target in KB, needs rewriting, requests per round, text); the tables name
# each case by the size its body really has: 40 tool schemas do not fit in 4 KB.
LATENCY_CASES = [
    ("rewrite", 4, True, 200),
    ("rewrite", 160, True, 100),
    ("rewrite", 700, True, 40),
    ("no rewrite", 160, False, 100),
    ("rewrite, escape-dense text", 160, True, 100, 'a "b"\\n'),
]
THROUGHPUT_CASES = [(4, 16), (4, 64), (160, 16)]  # (KB, concurrency)
THROUGHPUT_SECONDS = 0.6
STREAMS, CHUNKS, CHUNK_GAP = 4, 100, 0.01


# Code-like message text: two quotes and a newline to escape in every 48 bytes.
TEXT = 'def handle(request):  # reads the "model" field\n'


def make_body(kb, rewrite, text=TEXT):
    """A chat request of about `kb` KB with 40 tools whose schemas need cleaning (or not)."""
    def prop():
        schema = {"type": "string"}
        if kb > 4:
            schema["description"] = "x" * 60
        if rewrite:
            schema["maxLength"] = 4000
        return schema

    props = 1 if kb <= 4 else 6
    tools = [{"type": "function", "function": {"name": f"t{i}", "parameters": {
        "type": "object", "properties": {f"p{j}": prop() for j in range(props)}}}}
        for i in range(40)]
    body = {"model": "q", "stream": True, "tools": tools,
            "messages": [{"role": "user", "content": ""}]}
    missing = max(0, kb * 1024 - len(json.dumps(body)))
    escaped = len(json.dumps(text)) - 2
    body["messages"][0]["content"] = text * (missing // escaped)
    return json.dumps(body).encode()


# ---------------------------------------------------------------------------- fake upstream

HEAD = (b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
        b"Transfer-Encoding: chunked\r\n\r\n")


def chunk(data):
    return b"%x\r\n%s\r\n" % (len(data), data)


INSTANT = HEAD + chunk(b'data: {"choices":[{"delta":{"content":"tok"}}]}\n\n') * 5 + b"0\r\n\r\n"


class UpstreamProtocol(asyncio.Protocol):
    def connection_made(self, transport):
        self.transport, self.buffer, self.need, self.paced = transport, bytearray(), None, False

    def data_received(self, data):
        self.buffer += data
        while True:
            if self.need is None:
                end = self.buffer.find(b"\r\n\r\n")
                if end < 0:
                    return
                head = bytes(self.buffer[:end]).lower()
                length = head.partition(b"content-length:")[2].partition(b"\r\n")[0]
                self.need = end + 4 + int(length or 0)
                self.paced = b"?pace" in head.partition(b"\r\n")[0]
            if len(self.buffer) < self.need:
                return
            del self.buffer[:self.need]
            self.need = None
            if self.paced:
                self.transport.write(HEAD)
                loop = asyncio.get_running_loop()
                start = loop.time()
                for i in range(CHUNKS):
                    loop.call_at(start + (i + 1) * CHUNK_GAP, self.send_stamp, i == CHUNKS - 1)
            else:
                self.transport.write(INSTANT)

    def send_stamp(self, last):
        # CLOCK_MONOTONIC is shared by every process on the host
        data = chunk(b"%d\n" % time.monotonic_ns())
        self.transport.write(data + b"0\r\n\r\n" if last else data)


async def upstream_role(port):
    server = await asyncio.get_running_loop().create_server(
        UpstreamProtocol, "127.0.0.1", port, reuse_port=True, backlog=512)
    await server.serve_forever()


# ---------------------------------------------------------------------------- load generator

class Client:
    """One keep-alive HTTP/1.1 connection that reads chunked answers."""

    async def open(self, port):
        self.reader, self.writer = await asyncio.open_connection("127.0.0.1", port)
        return self

    async def request(self, message, on_chunk=None):
        """Seconds until the first byte of the answer's body."""
        start = time.perf_counter()
        self.writer.write(message)
        head = await self.reader.readuntil(b"\r\n\r\n")
        if not head.startswith(b"HTTP/1.1 200"):
            raise RuntimeError(f"unexpected answer: {head!r}")
        first = None
        while True:
            size = int(await self.reader.readuntil(b"\r\n"), 16)
            data = await self.reader.readexactly(size + 2)
            first = first or time.perf_counter() - start
            if not size:
                return first
            if on_chunk:
                on_chunk(data[:-2])


def message(body, query=""):
    return (f"POST {PATH}{query} HTTP/1.1\r\nHost: bench\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n\r\n").encode() + body


async def latency(port, kb, rewrite, count, text=TEXT):
    client, msg = await Client().open(port), message(make_body(kb, rewrite, text))
    for _ in range(10):
        await client.request(msg)
    return [await client.request(msg) * 1000 for _ in range(count)]


async def throughput(port, kb, connections, start_at):
    msg = message(make_body(kb, True))
    clients = [await Client().open(port) for _ in range(connections)]
    for client in clients:
        await client.request(msg)
    await asyncio.sleep(max(0, start_at - time.monotonic()))
    end = start_at + THROUGHPUT_SECONDS

    async def loop(client):
        inside = total = 0
        while time.monotonic() < end:
            await client.request(msg)
            total += 1
            inside += time.monotonic() <= end
        return inside, total

    done = await asyncio.gather(*(loop(c) for c in clients))
    return [sum(d[0] for d in done), sum(d[1] for d in done) + connections]


async def pacing(port):
    delays = []

    def stamp(data):
        now = time.monotonic_ns()  # a proxy may hand over two chunks as one
        delays.extend((now - int(sent)) / 1e6 for sent in data.split())

    msg = message(make_body(4, True), "?pace")
    clients = [await Client().open(port) for _ in range(STREAMS)]
    await asyncio.gather(*(c.request(msg, stamp) for c in clients))
    return delays


# ---------------------------------------------------------------------------- the run

def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def physical_cores():
    """One logical CPU per physical core among those this process may use."""
    cores, seen = [], set()
    for cpu in sorted(os.sched_getaffinity(0)):
        path = f"/sys/devices/system/cpu/cpu{cpu}/topology/thread_siblings_list"
        try:
            siblings = pathlib.Path(path).read_text().strip()
        except OSError:
            siblings = str(cpu)
        if siblings not in seen:
            seen.add(siblings)
            cores.append(cpu)
    return cores


class Cpus:
    def __init__(self):
        cores = physical_cores()
        need = 1 + UPSTREAM_PROCESSES + LOAD_PROCESSES
        self.pinned = bool(shutil.which("taskset")) and len(cores) >= need
        self.engine = cores[:1]
        self.upstream = cores[1:1 + UPSTREAM_PROCESSES]
        self.load = cores[1 + UPSTREAM_PROCESSES:need]

    def wrap(self, cpus, command):
        if not self.pinned:
            return command
        return ["taskset", "-c", ",".join(map(str, cpus))] + command


def load(cpus, specs):
    """Run one load-generator process per spec and collect what each measured."""
    procs = [subprocess.Popen(
        cpus.wrap([cpus.load[i % len(cpus.load)]] if cpus.pinned else [],
                  [sys.executable, SELF, "--role", "load", "--spec", json.dumps(spec)]),
        stdout=subprocess.PIPE) for i, spec in enumerate(specs)]
    out = []
    for proc in procs:
        text, _ = proc.communicate(timeout=120)
        if proc.returncode:
            raise SystemExit("load generator failed")
        out.append(json.loads(text))
    return out


def proc_stat(pid):
    """(CPU seconds, resident MB)"""
    fields = pathlib.Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    cpu = (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")
    status = pathlib.Path(f"/proc/{pid}/status").read_text()
    return cpu, int(status.split("VmRSS:")[1].split()[0]) / 1024


def start_engine(cpus, command, upstream_port):
    port = free_port()
    env = {k: v for k, v in os.environ.items() if not k.startswith("MODEL_PROXY_")}
    env.update(MODEL_PROXY_UPSTREAM=f"http://127.0.0.1:{upstream_port}",
               MODEL_PROXY_PORT=str(port), PYTHONDONTWRITEBYTECODE="1")
    start = time.perf_counter()
    # default log level, so each engine pays for its access log as in production
    proc = subprocess.Popen(cpus.wrap(cpus.engine, command), env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    while True:
        try:
            with socket.create_connection(("127.0.0.1", port), 1) as s:
                s.sendall(b"GET /_proxy/status HTTP/1.1\r\nHost: b\r\n\r\n")
                if s.recv(12) == b"HTTP/1.1 200":
                    break
        except OSError:
            if proc.poll() is not None or time.perf_counter() - start > 20:
                raise SystemExit(f"engine did not start: {command}")
        time.sleep(0.002)
    return proc, port, (time.perf_counter() - start) * 1000


def size_name(kb, rewrite=True, *text):
    return f"{len(make_body(kb, rewrite, *text)) / 1024:.1f} KB"


def percentile(values, p):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(p / 100 * (len(ordered) - 1)))]


def measure(cpus, command, upstream_port):
    """All figures for one target in one round; `command` is None for direct."""
    # first row of the table: every other figure was taken at about this load
    result, proc = {"host load average, 1 min": os.getloadavg()[0]}, None
    if command:
        proc, port, result["start-up ms"] = start_engine(cpus, command, upstream_port)
        time.sleep(0.2)
        result["RSS idle MB"] = proc_stat(proc.pid)[1]
    else:
        port = upstream_port
    try:
        for what, kb, rewrite, count, *text in LATENCY_CASES:
            spec = {"what": "latency", "args": [port, kb, rewrite, count, *text]}
            times = load(cpus, [spec])[0]
            name = f"{size_name(kb, rewrite, *text)}, {what}"
            for p in (50, 95):
                result[f"first byte p{p} ms, {name}"] = percentile(times, p)
            # under 100 samples a 99th percentile is only the slowest one or two
            if count < 100:
                result[f"first byte max ms, {name}"] = max(times)
            else:
                result[f"first byte p99 ms, {name}"] = percentile(times, 99)
        for kb, concurrency in THROUGHPUT_CASES:
            name = f"{size_name(kb)}, {concurrency} concurrent"
            start_at = time.monotonic() + 0.6
            spec = {"what": "throughput",
                    "args": [port, kb, concurrency // LOAD_PROCESSES, start_at]}
            before = proc_stat(proc.pid)[0] if proc else 0
            counts = load(cpus, [spec] * LOAD_PROCESSES)
            result[f"requests/s, {name}"] = sum(c[0] for c in counts) / THROUGHPUT_SECONDS
            if proc:  # includes the few warm-up requests, in the count as in the CPU time
                used = proc_stat(proc.pid)[0] - before
                result[f"CPU s per 1000 requests, {name}"] = used / sum(c[1] for c in counts) * 1000
        delays = load(cpus, [{"what": "pacing", "args": [port]}])[0]
        for p in (50, 99):
            result[f"SSE chunk delay p{p} ms"] = percentile(delays, p)
        if proc:
            result["RSS after load MB"] = proc_stat(proc.pid)[1]
    finally:
        if proc:
            proc.terminate()
            proc.wait(timeout=70)
    return result


def cell(values):
    if not values:
        return "-"

    def show(x):
        return f"{x:.0f}" if x >= 100 else f"{x:.1f}" if x >= 10 else f"{x:.2f}"

    return f"{show(statistics.median(values))} ({show(min(values))} to {show(max(values))})"


def cpu_model():
    try:
        for line in pathlib.Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.machine()


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--binary", default=str(HERE / "gateway" / "dist" / "model-queue"),
                        help="rust engine binary (default: %(default)s)")
    parser.add_argument("--python", default=sys.executable, help="interpreter for proxy.py")
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--json", metavar="FILE", help="also write every round as JSON")
    parser.add_argument("--role", choices=["upstream", "load"], help=argparse.SUPPRESS)
    parser.add_argument("--spec", help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.role == "upstream":
        return asyncio.run(upstream_role(int(args.spec)))
    if args.role == "load":
        spec = json.loads(args.spec)
        job = {"latency": latency, "throughput": throughput, "pacing": pacing}[spec["what"]]
        print(json.dumps(asyncio.run(job(*spec["args"]))))
        return None

    if not os.access(args.binary, os.X_OK):
        raise SystemExit(f"no binary at {args.binary}: run gateway/build.sh or pass --binary")
    cpus = Cpus()
    targets = {"direct": None, "python": [args.python, str(HERE / "proxy.py")],
               "rust": [str(pathlib.Path(args.binary).resolve())]}
    upstream_port = free_port()
    upstreams = [subprocess.Popen(cpus.wrap(
        [cpus.upstream[i]] if cpus.pinned else [],
        [sys.executable, SELF, "--role", "upstream", "--spec", str(upstream_port)]))
        for i in range(UPSTREAM_PROCESSES)]
    started, load_before = time.monotonic(), os.getloadavg()
    rounds = {name: [] for name in targets}
    try:
        time.sleep(0.5)
        for number in range(args.rounds):
            for name, command in targets.items():
                print(f"round {number + 1}: {name}", file=sys.stderr)
                rounds[name].append(measure(cpus, command, upstream_port))
    finally:
        for proc in upstreams:
            proc.kill()
    load_after = os.getloadavg()

    metrics = list(dict.fromkeys(k for r in rounds["rust"] for k in r))
    info = {
        "date": time.strftime("%Y-%m-%d"), "cpu": cpu_model(),
        "logical_cpus": os.cpu_count(), "pinned": cpus.pinned,
        "load_average_before": [round(x, 1) for x in load_before],
        "load_average_after": [round(x, 1) for x in load_after],
        "python": subprocess.run(
            [args.python, "-c", "import platform, aiohttp;"
             "print(platform.python_version(), 'aiohttp', aiohttp.__version__)"],
            capture_output=True, text=True).stdout.strip(),
        "rounds": args.rounds, "seconds": round(time.monotonic() - started),
    }
    for key, value in info.items():
        print(f"- {key}: {value}")
    print("\n| Metric (median, range over rounds) | direct | python | rust |\n|---|---|---|---|")
    for metric in metrics:
        row = [cell([r[metric] for r in rounds[n] if metric in r]) for n in targets]
        print(f"| {metric} | {row[0]} | {row[1]} | {row[2]} |")
    print()
    slow = [m for m in metrics if m.startswith("requests/s") and statistics.median(
        r[m] for r in rounds["direct"]) < 1.5 * max(
        statistics.median(r[m] for r in rounds[n]) for n in ("python", "rust"))]
    if slow:
        print("WARNING: the direct run is not clearly faster than an engine, so the load "
              "generator or the upstream limits these rows: " + "; ".join(slow))
    else:
        print("The direct run is at least 1.5 times faster than both engines in every "
              "throughput row.")
    if args.json:
        pathlib.Path(args.json).write_text(json.dumps({"info": info, "rounds": rounds}, indent=1))
    return None


if __name__ == "__main__":
    main()
