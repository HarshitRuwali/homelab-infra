"""Embedding responses without a vector, an unreadable collection, a failed backfill, and the scripts."""

import asyncio
import importlib.util
import pathlib
import sys

import httpx
import pytest

from app import http_client, qdrant_store
from app.routers import health as health_router

SCRIPTS = pathlib.Path(__file__).resolve().parents[2] / "scripts"


def _script(name):
    path = SCRIPTS / f"{name}.py"
    if not path.exists():
        pytest.skip(f"{path} is not mounted")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "response",
    [
        {"json": {"data": []}},
        {"json": {"data": [{}]}},
        {"json": {"result": "?"}},
        {"json": []},
        {"json": [1, 2]},
        {"json": "text"},
        {"json": {"embedding": []}},
        {"json": {"data": [1]}},
        {"text": "<html>"},
    ],
)
def test_embed_without_a_vector_is_502(client, monkeypatch, response):
    transport = httpx.MockTransport(lambda request: httpx.Response(200, **response))
    monkeypatch.setattr(http_client, "_client", httpx.AsyncClient(transport=transport))
    r = client.post("/embed", json={"text": "hello"})
    assert r.status_code == 502, r.text


@pytest.mark.parametrize(
    "body",
    [{"embedding": [1.0, 2.0]}, {"embedding": [[1.0, 2.0]]}, {"data": [{"embedding": [1.0, 2.0]}]},
     [{"index": 0, "embedding": [[1.0, 2.0]]}], [{"index": 0, "embedding": [1.0, 2.0]}]],
)
def test_embed_accepts_every_documented_shape(client, monkeypatch, body):
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=body))
    monkeypatch.setattr(http_client, "_client", httpx.AsyncClient(transport=transport))
    r = client.post("/embed", json={"text": "hello"})
    assert (r.status_code, r.json()) == (200, {"vector": [1.0, 2.0], "dim": 2})


class _Qdrant:
    """A server whose collection exists for listing; the calls named in ``failing`` raise."""

    def __init__(self, *failing):
        self.failing, self.counts = set(failing), 0

    async def get_collections(self):
        entry = type("C", (), {"name": qdrant_store.settings.qdrant_collection})
        return type("R", (), {"collections": [entry]})

    async def get_collection(self, name):
        if "get_collection" in self.failing:
            raise RuntimeError(f"collection {name} not found")
        params = qdrant_store.VectorParams(
            size=qdrant_store.settings.vector_dim, distance=qdrant_store.Distance.COSINE
        )
        inner = type("P", (), {"vectors": params})
        return type("I", (), {"config": type("G", (), {"params": inner})})

    async def count(self, **kwargs):
        self.counts += 1
        if "count" in self.failing:
            raise RuntimeError("timeout")
        return type("N", (), {"count": 0})

    async def create_payload_index(self, **kwargs):
        return None


def test_health_reports_a_collection_that_cannot_be_read(client, monkeypatch):
    for fake, status in ((_Qdrant(), "ok"), (_Qdrant("get_collection"), "degraded")):
        monkeypatch.setattr(health_router, "get_qdrant", lambda fake=fake: fake)
        monkeypatch.setattr(qdrant_store, "get_qdrant", lambda fake=fake: fake)
        body = client.get("/health").json()
        assert body["status"] == status, body
    assert "not found" in body["qdrant"]


def test_a_backfill_that_could_not_count_is_tried_again(monkeypatch):
    fake = _Qdrant("count")
    monkeypatch.setattr(qdrant_store, "get_qdrant", lambda: fake)
    monkeypatch.setattr(qdrant_store, "_prepared", False)
    asyncio.run(qdrant_store.ensure_collection())
    fake.failing.clear()
    asyncio.run(qdrant_store.ensure_collection())
    assert fake.counts == 2
    asyncio.run(qdrant_store.ensure_collection())
    assert fake.counts == 2, "once it worked it is not repeated"


def test_ingest_counts_chunks_per_file_and_splits_long_ones(monkeypatch, tmp_path):
    ingest = _script("ingest_daily_data")
    monkeypatch.setattr(ingest, "HERMES_HOME", tmp_path / "hermes")
    monkeypatch.setattr(ingest, "OBSIDIAN_HOME", tmp_path / "vault")
    monkeypatch.setattr(ingest, "PROJECTS_HOME", tmp_path / "projects")
    (tmp_path / "hermes/memories").mkdir(parents=True)
    (tmp_path / "vault/Daily").mkdir(parents=True)
    (tmp_path / "vault/Daily/today.md").write_text("word " * 400)

    def ingested(memory):
        (tmp_path / "hermes/memories/MEMORY.md").write_text(memory)
        stored = []

        async def store(**kwargs):
            stored.append(kwargs)

        monkeypatch.setattr(ingest, "store_chunk", store)
        asyncio.run(ingest.ingest_all_data())
        assert max(len(c["chunk_text"]) for c in stored) <= ingest.MAX_CHUNK_CHARS
        return [c["chunk_index"] for c in stored if c["file_path"].endswith("today.md")]

    first = ingested("short")
    assert first == list(range(len(first))) and len(first) > 1
    assert ingested("a longer memory file. " * 100) == first, "a file that grew moved the IDs of the next one"


@pytest.mark.parametrize(
    "argv, filters",
    [
        (["--filter", "type:persona"], {"type": "persona"}),
        (["--filter=type:persona"], {"type": "persona"}),
        (["--filter", "file_path:a:b", "--top-k", "3"], {"file_path": "a:b"}),
        (["--filter"], None),
        (["--filter="], None),
        (["--filter", "persona"], None),
    ],
)
def test_client_filter_argument(monkeypatch, capsys, argv, filters):
    cli = _script("memory_client")
    seen = {}

    async def search(query, top_k, filters):
        seen.update(filters=filters)
        return {}

    monkeypatch.setattr(cli, "search_memory", search)
    monkeypatch.setattr(sys, "argv", ["memory_client.py", "search", "q", *argv])
    if filters is None:
        with pytest.raises(SystemExit) as exit_:
            asyncio.run(cli.main())
        assert exit_.value.code == 1 and "key:value" in capsys.readouterr().err
    else:
        asyncio.run(cli.main())
        assert seen["filters"] == filters
