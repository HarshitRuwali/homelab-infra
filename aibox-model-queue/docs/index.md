# aibox-model-queue

A proxy between chat clients and the AI box's inference server. It serializes
requests for different models, cleans tool schemas the grammar compiler rejects,
and translates Hermes' reasoning off-switch.

It has two engines with the same behaviour: `proxy.py` (Python, the default and the
specification) and an opt-in [Rust engine](#rust-engine).

## Current role

Since 2026-11-11 the AI box (`10.10.50.122`) runs llama.cpp:

| Endpoint | Server | Serves |
|---|---|---|
| `http://10.10.50.122:8090` | `llama-server` | chat, `qwen3.8-27b` (one resident model, several parallel slots) |
| `http://10.10.50.122:8080` | `llama-embed` | bge embeddings |

LM Studio is disabled. This proxy's default upstream is therefore `:8090`.
`:8080` is the embeddings server and must not be used as a chat upstream.

With one resident model and no swaps, **the gate never queues** (7-day journal
review, 2026-11-13: every admitted request named `qwen3.8-27b`, zero queueing
events). The gate is kept because it costs nothing and matters again if several
models are ever configured. While there is one model, the proxy's value is:

- tool-schema cleaning and the reasoning off-switch translation (below), and
- a stable URL (`:8099`) for Hermes, OpenCode, Pi and the other tailnet clients.

The sections on the gate describe the LM Studio problem it was built for and how
it behaves; they apply unchanged to a multi-model llama-server setup.

## The problem the gate solves

Under LM Studio the box held exactly one model resident. LM Studio JIT-evicts
correctly when asked for a different one, so *sequential* switching was fine
(measured: ~11 s to swap in a 16 GB 27B). Concurrency broke it.

Two clients bound to different models would eventually have a request in flight
at the same moment:

```
google/gemma-4-12b-qat  -> ok: 'OK'
unsloth/qwen3.8-27b     -> ERROR: Model is unloaded.
```

One request won the box; the other was evicted mid-flight, surfacing as
`Model is unloaded.` or a 400 `Engine protocol startup was aborted`, which
callers typically classify as non-retryable.

### Why not a model fallback

A fallback model makes the loser retry elsewhere, but a room deliberately bound
to the 27B then answers on the 12B exactly when it is busiest, trading a visible
failure for an invisible quality regression. **This proxy never downgrades a
request.**

## Behaviour

| Situation | Result |
|---|---|
| Requests naming the **same** model | Run concurrently |
| Request naming a **different** model | Waits for the box to drain, then takes it |
| Queued request behind same-model traffic | FIFO fairness; cannot be starved |
| Non-inference paths (`/v1/models`, ...) | Pass straight through, ungated |
| Client hangs up mid-stream | Handler is cancelled, upstream request abandoned, slot freed |
| Upstream silent for `MODEL_PROXY_READ_TIMEOUT` | `504` to the client, slot freed |
| Upstream unreachable | `502` |
| Body larger than `MODEL_PROXY_MAX_BODY_MB` | `413` with a JSON error naming the setting |
| `MODEL_PROXY_TOKEN` set and header missing or wrong | `401` |
| Upstream answers `>= 400` | Relayed unchanged; first 300 bytes of the body logged at WARNING |

The gate is released only after the response body is fully relayed, so
streaming responses hold the box for their whole lifetime.

## Reasoning off-switch

Hermes turns thinking off for a custom provider by sending an OpenRouter-style
body field, `reasoning: {"enabled": false}`. The upstream ignored that field and
kept thinking, but honours a top-level `reasoning_effort: "none"` (measured
2026-09-21 on `qwen3.8-27b` under LM Studio: 53 completion tokens with the Hermes
field, 4 with the top-level one).

On completion paths, a request asking for thinking off gets
`reasoning_effort: "none"` added before it is forwarded.

- Only the **off** case is translated. Requests that leave thinking on are
  relayed byte-for-byte.
- An explicit top-level `reasoning_effort` from the client always wins.
- `/v1/embeddings` is never rewritten.

Whether llama-server needs the translation is unverified: since the cutover the
`reasoning_off_translated` counter on `/_proxy/status` has stayed at 0.

## Tool-schema cleaning

The llama.cpp grammar compiler (inside LM Studio before, and inside
`llama-server` now) rejects some valid tool schemas, failing the whole request
with `Failed to initialize samplers: failed to parse grammar`. Measured
2026-10-09: a regex `pattern` using `\S` or `\s` (T3 Code's MCP tools) gives
"unknown escape", and an array of strings with `maxLength` >= 2000 (Hermes'
`clarify`) gives "number of repetitions exceeds sane defaults".

The proxy drops `pattern`, `minLength`, `maxLength`, `minItems` and `maxItems`
from every `tools[].function.parameters` schema on chat/completions paths. They
only validate; the tool's own server still checks its arguments. The walk
follows schema structure, so a parameter *named* `pattern` (OpenCode's `grep`)
survives.

It also gives an object schema without `properties` an empty one. LM Studio's
request validator rejected `{"type": "object"}` alone (400 `invalid_type ...
properties Required`), which is what no-argument tools send from Pi under T3
Code (measured 2026-10-09). A missing `parameters` becomes
`{"type": "object", "properties": {}}`. This part is harmless on llama-server.

`/_proxy/status` counts both kinds of fix in `tool_schema_keywords_dropped`
(name kept for compatibility).

## Model aliases

`MODEL_PROXY_ALIASES` adds model names that the resident model answers with fixed
settings. It is a JSON object: each key is an alias, each value the body fields forced
onto the request. `model` is required and names the real model.

```bash
MODEL_PROXY_ALIASES='{"qwen3.8-27b-nothink": {"model": "qwen3.8-27b", "reasoning_effort": "none"}}'
```

The rewrite happens before the gate, so an alias shares the real model's batch and never
queues as a different model. Forced fields replace what the client sent; when
`reasoning_effort` is forced, a client's `reasoning` object is removed too. A value that
is not valid JSON, or an entry without a `model`, stops the proxy at start. Aliases do
not appear in `/v1/models`. `/_proxy/status` counts them in `alias_rewrites`.

## Install

```bash
MODEL_PROXY_HOST=127.0.0.1,100.88.214.113 ./install.sh   # ubuntu-dev: loopback plus the tailnet address
./install.sh                      # fresh install on 127.0.0.1:8099; a re-run keeps the installed unit's bind and upstream
./install.sh http://HOST:PORT     # a different upstream
```

When `MODEL_PROXY_HOST` or `MODEL_PROXY_PORT` is unset and the unit file already
exists, `install.sh` reuses the values in it, so re-running it never narrows the
bind. The upstream is kept the same way: the URL argument or `MODEL_PROXY_UPSTREAM`
replaces it. The final `ok` line lists the effective bind addresses, and every one of
them is probed, not only loopback.

`install.sh` installs the Python engine unless the [Rust engine](#rust-engine) is chosen.
It copies `proxy.py`, `__init__.py`, `plugin.yaml` and `systemd/` into
`MODEL_QUEUE_INSTALL_DIR` (default `~/.hermes/plugins/aibox-model-queue`, which is
also where Hermes loads the plugin from), writes the unit to
`~/.config/systemd/user/hermes-model-queue.service`, restarts it, and checks that
`/_proxy/status` answers. It does not remove a systemd drop-in; if
`hermes-model-queue.service.d/` holds an `upstream-*.conf` from the 2026-11-11
cutover it can be deleted, the default now points at `llama-server`.

Then point clients at the proxy instead of the box:

```yaml
base_url: http://127.0.0.1:8099/v1
```

### Clients

Found 2026-11-13 by searching the agent configs on ubuntu-dev and the proxy
journal:

| Client | Where it runs | Address used |
|---|---|---|
| Hermes (default, `jobs`, `dev`, `infra` profiles) | ubuntu-dev | `http://127.0.0.1:8099/v1` |
| Pi (`~/.pi/agent/models.json`) | ubuntu-dev | `http://127.0.0.1:8099/v1` |
| OpenCode (`~/.config/opencode/opencode.json`) | ubuntu-dev | `http://127.0.0.1:8099/v1` |
| skullsaints (tailnet `100.71.146.71`, about 80 percent of requests) | another host | `http://100.88.214.113:8099/v1` |

Because skullsaints reaches the proxy over the tailnet, the unit on ubuntu-dev
binds `127.0.0.1,100.88.214.113`. The code default is loopback only; the tailnet
bind is an explicit choice made by `MODEL_PROXY_HOST`.

### Authentication

The proxy has no authentication unless `MODEL_PROXY_TOKEN` is set. When it is,
every request, including `/_proxy/status`, must carry
`Authorization: Bearer <token>`, otherwise it gets `401`. The comparison is
constant time and the token is never logged or returned by the status endpoint.
The `Authorization` header is not forwarded to the upstream while a token is set.

Set it in `~/.config/hermes-model-queue.env` (mode 600, outside the repository;
the unit reads it with `EnvironmentFile=-`):

```
MODEL_PROXY_TOKEN=<random string>
```

Then give each client the same token as its API key (Hermes `api_key`, OpenCode
`apiKey`, Pi `apiKey`). Without the file the proxy stays open, which is the
current state on the tailnet. Only enable the token after the clients send it.

## Configuration

Environment variables, set in the unit or in `~/.config/hermes-model-queue.env`:

| Variable | Default | Meaning |
|---|---|---|
| `MODEL_PROXY_UPSTREAM` | `http://10.10.50.122:8090` | llama.cpp `llama-server` (chat). `install.sh` takes a URL argument that overrides it |
| `MODEL_PROXY_HOST` | `127.0.0.1` | Bind address(es), comma-separated (e.g. `127.0.0.1,100.88.214.113` to also serve the tailnet) |
| `MODEL_PROXY_PORT` | `8099` | Bind port |
| `MODEL_PROXY_TOKEN` | unset | Bearer token required on every request; unset means no authentication |
| `MODEL_PROXY_READ_TIMEOUT` | `1800` | Seconds the upstream may stay silent (between bytes, not total request time) before `504`. A non-streaming completion sends nothing until it finishes, so keep this above the longest one; lower it to free a hung slot sooner |
| `MODEL_PROXY_MAX_BODY_MB` | `32` | Largest request body accepted, in MiB; larger gets `413` |
| `MODEL_PROXY_ACQUIRE_TIMEOUT` | `900` | Seconds a queued request waits before giving up |
| `MODEL_PROXY_LOG` | `INFO` | Log level |
| `MODEL_PROXY_ALIASES` | unset | JSON object of extra model names, see [Model aliases](#model-aliases) |

Both engines read these. `install.sh` and `gateway/build.sh` also read:

| Variable | Default | Meaning |
|---|---|---|
| `MODEL_QUEUE_ENGINE` | the installed unit's engine, else `python` | `python` or `rust` |
| `MODEL_QUEUE_BINARY` | `gateway/dist/model-queue` | Binary that `install.sh` installs for the Rust engine |
| `MODEL_QUEUE_PYTHON` | `~/.hermes/hermes-agent/venv/bin/python` | Interpreter with `aiohttp`, for the Python engine |
| `MODEL_QUEUE_INSTALL_DIR` | `~/.hermes/plugins/aibox-model-queue` | Where `install.sh` puts the files |
| `MODEL_QUEUE_BUILD_CPUS` | unset | CPU limit for the `gateway/build.sh` container |

## Observability

```bash
curl -s localhost:8099/_proxy/status
# {"upstream":"http://10.10.50.122:8090","auth":false,"current_model":null,"active":0,"queued":[],
#  "reasoning_off_translated":0,"reasoning_off_forwarded":0,"tool_schema_keywords_dropped":0,"alias_rewrites":0}
```

Journal: `journalctl --user -u hermes-model-queue`. A `switching box to <model>`
line appears per admission and `queueing <model> behind in-flight <other>` only
when the gate actually made a request wait. Upstream errors are logged as
`upstream 400 for POST /v1/chat/completions (model=...): <first 300 bytes>`.

### About the HTTP 400s seen in the journal

The 7-day review (2026-11-13) counted 261 `400` answers out of 2,843 chat
requests (9.2 percent). All 261 came from one tailnet client (skullsaints), at
four-minute intervals, on 6, 7 and 9 November, which is before the llama.cpp
cutover; the response sizes were a constant 477 or 752 bytes, and no `400` has
been logged since the cutover. The upstream bodies were not logged at the time,
so the exact message is unrecorded; the pattern (one client, fixed interval, repeated
sizes, none since the backend change) points to a recurring request the old
backend rejected rather than a proxy fault, but that is inference, not
measurement. The proxy now logs the upstream error
body so any recurrence is identifiable.

## As a Hermes plugin

Dropping this directory into `~/.hermes/plugins/` and adding `aibox-model-queue`
to `plugins.enabled` starts the proxy inside the gateway process. It **only**
does so when the port is not already bound, so a systemd instance always wins.

Running it under systemd is preferred: a shared serializing resource should
outlive any one client process, and the CLI and cron reach the box too. The plugin
always runs the Python engine.

## Tests

The tests need Python 3, `aiohttp` and `hypothesis` (only `test_properties.py` uses the latter). In a container:

```bash
docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp -e PYTHONDONTWRITEBYTECODE=1 \
  -v "$PWD":/w -w /w python:3.13-slim sh -c \
  'pip install -q aiohttp hypothesis && for t in tests/test_*.py; do python -B "$t" || exit 1; done'
```

| File | Covers |
|---|---|
| `test_gate.py` | same-model concurrency, different-model serialization, no-downgrade, FIFO fairness |
| `test_aliases.py` | alias map validation, forced fields, and that an alias shares the real model's batch |
| `test_reasoning.py` | off-switch translation, as a unit and through the handler |
| `test_schema.py` | schema cleaning, including a parameter named `pattern` surviving |
| `test_disconnect.py` | client hang-up frees the slot and abandons the upstream |
| `test_release_cancel.py` | a cancelled handler does not leak its gate slot |
| `test_limits.py` | defaults (`:8090`, loopback, no token), bearer token and its non-forwarding, `413`, `504`/`502`, upstream error logging |
| `test_install.py` | `install.sh` keeps an installed unit's bind, port, upstream and engine, probes every bound address, switches between the engines |
| `test_engines.py` | both engines as subprocesses over real sockets: relay, rewrites, gate, disconnects, streaming, errors, timeouts, shutdown, configuration, and random request bodies compared between the two |
| `test_docs.py` | docs, installer and code of both engines agree on environment variables, the default upstream and the unit placeholders |
| `test_properties.py` | the general rule behind each fixed bug and the module's invariants, generated with Hypothesis or exhaustive: schema cleaning, reasoning off-switch, byte-for-byte relay, bearer token, upstream failures, body limit, gate fairness and release, `install.sh` bind and upstream rendering, default upstream agreement. Runs derandomized. Defects it found and the module does not fix yet are listed in `KNOWN_VIOLATIONS`, reproduced on every run, and the run fails once one is fixed so the entry gets removed |

`test_engines.py` runs the Rust engine only when `MODEL_QUEUE_BINARY` names a binary,
and prints a `SKIP` line otherwise:

```bash
gateway/build.sh
docker run --rm -v "$PWD":/w -w /w -e MODEL_QUEUE_BINARY=gateway/dist/model-queue \
  python:3.13-slim sh -c 'pip install -q aiohttp && python -B tests/test_engines.py'
```

`MODEL_QUEUE_TEST_SLOW=1` adds the 30 s upstream connect timeout scenario. The Rust unit
tests and lints run in the build container:

```bash
gateway/build.sh cargo test
gateway/build.sh cargo clippy --all-targets -- -D warnings
gateway/build.sh cargo fmt --check
```

## Rust engine

`gateway/` holds the same proxy written in Rust, as one static binary that needs no
Python on the host. `proxy.py` stays the default and the specification.

### Build

Needs only docker. The result is `gateway/dist/model-queue`, a static
`x86_64-unknown-linux-musl` binary.

```bash
gateway/build.sh
```

The engine speaks plain HTTP only. An `https://` upstream is refused at start.

### Install and switch back

```bash
gateway/build.sh
MODEL_QUEUE_ENGINE=rust ./install.sh       # switch to the Rust engine
./install.sh                               # later re-runs keep the engine of the installed unit
MODEL_QUEUE_ENGINE=python ./install.sh     # switch back
```

A re-run of a Rust install from a checkout without a build keeps the installed binary
and says so. Switching back leaves the binary in the install directory; delete
`model-queue` there if it is not wanted.

The variables, the unit name, the environment file, the port and `/_proxy/status` are
the same, so clients need no change. After changing the source, rebuild and re-run
`install.sh`: it installs a copy of the binary.

### Intentional differences

These are the known differences. The tests compare the engines over the cases they
cover, which cannot show that no other difference exists.

| Case | Python engine | Rust engine |
|---|---|---|
| `https://` upstream | Used | Refused at start |
| Upstream URL with credentials or a query, or not a URL; empty `MODEL_PROXY_HOST` | Not checked at start | Refused at start |
| Negative `MODEL_PROXY_MAX_BODY_MB` | Every request gets `413` | Requests with a body get `413`, those without one are relayed |
| A tool schema value of the wrong type (`"tools": 5`, a non-list `anyOf`) | `500` | The value is skipped and the request relayed |
| A request body sent chunked | Forwarded with both `Transfer-Encoding` and `Content-Length`, which an upstream rejects | Relayed |
| A compressed request body | Decompressed but still labelled compressed | Relayed as sent, not inspected or gated |
| A queued client hangs up | Before Python 3.13, requests queued behind it wait for the next release; from 3.13 one of them is woken at once | All that may run join the running batch at once |
| `Accept-Encoding` | The client's, else `gzip, deflate`; compressed answers are decompressed | `identity`; an answer compressed anyway keeps its `Content-Encoding` |
| Upstream redirect | Followed | Relayed |
| Upstream cookies | Stored (for a named host) and sent with later requests | Not stored |
| Repeated header lines | The last one is kept | All are relayed |
| `Connection`, `Keep-Alive`, `Expect` from the client | Forwarded | Not forwarded |
| `Server` header, default `User-Agent` | aiohttp's | No `Server` header; `model-queue` |
| Header name case | As received | Lower case |
| Concurrent upstream connections | At most 100 | No limit |
| A rewritten body | Re-serialised as a whole | `model`, `tools`, `reasoning` and `reasoning_effort` re-serialised; other fields keep the text the client sent |
| A body in UTF-16 or UTF-32, or with raw surrogate bytes (such as `ED A0 BD`) in a string | Inspected | Relayed, not inspected or gated |
| `model`, `tools`, `reasoning` or `reasoning_effort` nested more than about 1000 levels | Handled up to the interpreter's recursion limit (about 1000 on Python 3.11, several thousand on 3.12 and 3.13), then fails | Relayed, not rewritten or gated |
| Other fields nested that deep | As above | Rewritten and gated as usual, unless the body also holds `NaN`, `Infinity` or an unpaired surrogate escape: then relayed, not rewritten or gated |
| Characters such as `\|`, `{` or `}` in a path or query, and other query encoding | Normalised (percent-encoded or decoded) | Relayed as received |
| A path that starts with `//` | Forwarded with two more slashes (`//a` becomes `////a`) | Forwarded as received |
| Malformed HTTP, header size limits | aiohttp's answers and limits | hyper's |
| Access log byte count | Includes headers | Body only |

### Speed

LLM requests take from hundreds of milliseconds to minutes. The proxy adds
milliseconds. In the run below (host load average about 30), the median time to the first
byte of a 160 KB request with tool schemas to clean was 6.4 ms through the Python
engine, 2.9 ms through the Rust one and 0.5 ms with no proxy. As a share of a request
that takes 500 ms that is about 1.3 percent against 0.6 percent, and far less of a long
generation. The Rust engine does not make generation faster. What it saves is CPU time,
memory, start-up time and a Python environment on the host.

Measured 2026-12-21 on an Intel Xeon Gold 6138 at 2.00 GHz (40 logical CPUs) that was
running other work: 1 minute load average between 28 and 33, 15 minute load average
about 39. The absolute figures move with the load, so compare columns of one run only.
`proxy.py` ran on Python 3.11.15 with aiohttp 3.14.3; engine, fake upstream and load
generator were pinned to separate cores. Command, run in `aibox-model-queue/`:

```bash
python3 bench/bench_engines.py --python ~/.hermes/hermes-agent/venv/bin/python \
  --binary gateway/dist/model-queue
```

Median over three rounds, then the smallest and largest round. "direct" is the fake
upstream with no proxy.

| Metric | direct | python | rust |
|---|---|---|---|
| Host load average, 1 min | 29.8 (27.9 to 31.1) | 30.0 (28.4 to 31.9) | 30.6 (29.3 to 32.9) |
| Start-up, ms | - | 408 (345 to 423) | 13.8 (9.6 to 14.9) |
| Memory idle, MB | - | 37.7 (37.5 to 37.7) | 7.3 (7.3 to 7.3) |
| Memory after load, MB | - | 43.7 (43.5 to 43.7) | 25.1 (14.2 to 30.9) |
| First byte p50 / p99 ms, 5.8 KB | 0.19 / 1.16 | 1.92 / 5.95 | 0.97 / 4.70 |
| First byte p50 / p99 ms, 160 KB | 0.46 / 1.67 | 6.40 / 11.4 | 2.88 / 7.54 |
| First byte p50 / max ms, 700 KB | 0.66 / 4.68 | 17.2 / 29.0 | 7.10 / 14.8 |
| First byte p50 / p99 ms, 160 KB, nothing to rewrite | 0.65 / 1.99 | 3.52 / 10.0 | 1.84 / 6.90 |
| First byte p50 / p99 ms, 160 KB, text escaped every few bytes | 0.33 / 1.82 | 7.49 / 17.5 | 3.39 / 9.49 |
| Requests per second, 5.8 KB, 16 concurrent | 30830 | 430 | 1892 |
| Requests per second, 5.8 KB, 64 concurrent | 42377 | 347 | 2090 |
| Requests per second, 160 KB, 16 concurrent | 21433 | 187 | 618 |
| CPU seconds per 1000 requests, 5.8 KB, 16 concurrent | - | 2.31 | 0.52 |
| CPU seconds per 1000 requests, 160 KB, 16 concurrent | - | 5.56 | 1.64 |
| Delay per streamed chunk p50 / p99 ms, 100 chunks/s | 0.65 / 2.77 | 1.19 / 4.97 | 0.98 / 3.34 |
