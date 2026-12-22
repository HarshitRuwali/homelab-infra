# aibox-model-queue

Proxy in front of the AI box's llama.cpp `llama-server` (`qwen3.8-27b` on
`:8090`; bge embeddings are on `:8080`; LM Studio is disabled since 2026-11-11).
It serializes requests for different models, cleans tool schemas the grammar
compiler rejects, and translates Hermes' reasoning off-switch. With a single
resident model the serialization gate never queues; the schema cleaning is what
remains useful.

**Documentation:** <https://harshitruwali.github.io/homelab-infra/aibox-model-queue/>
(source: [`docs/index.md`](docs/index.md)): behaviour, configuration, clients,
authentication, tests.

```bash
MODEL_PROXY_HOST=127.0.0.1,100.88.214.113 ./install.sh   # ubuntu-dev: loopback plus the tailnet address
./install.sh                      # fresh install on 127.0.0.1:8099; a re-run keeps the installed unit's bind and upstream
./install.sh http://HOST:PORT     # a different upstream (default http://10.10.50.122:8090)
```

Then point clients at `http://127.0.0.1:8099/v1`. Status:
`curl -s localhost:8099/_proxy/status`.

The Python engine is the default. A Rust engine with the same behaviour is opt-in:
`gateway/build.sh`, then `MODEL_QUEUE_ENGINE=rust ./install.sh`; see
[Rust engine](docs/index.md#rust-engine).

Tests (need `aiohttp` and `hypothesis`; the Rust engine is tested when `MODEL_QUEUE_BINARY` is set):

```bash
docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp -e PYTHONDONTWRITEBYTECODE=1 \
  -v "$PWD":/w -w /w python:3.13-slim sh -c \
  'pip install -q aiohttp hypothesis && for t in tests/test_*.py; do python -B "$t" || exit 1; done'
```
