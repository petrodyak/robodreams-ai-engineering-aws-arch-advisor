"""Shared fakes for the API tests: no network, no model download, no Redis server (plan Task 31.3).

Two rules for every API test. The application runs on another thread than the test, and a team's
`Store` belongs to that thread: a test that looks into a database opens its own `Store` on the file.
The model is replaced through `app.dependency_overrides[get_llm]`.
"""

import asyncio
import dataclasses
import json
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from fakeredis import FakeAsyncRedis, FakeRedis, FakeServer
from fastapi.testclient import TestClient

from src.agent.mcp_client import McpTools
from src.agent.tracing import Tracer
from src.api.auth import Caller
from src.api.guardrails.pii import redact
from src.api.jobs import Jobs
from src.api.main import create_app
from src.api.runs import Resources, RunSlots, Teams
from src.api.settings import Settings, load_settings
from src.rag.index import Index
from tests.agent_fixtures import FakeMcpClient, turn
from tests.rag_search_fixtures import CHUNKS, fake_embed

KEYS = "demo:k-demo-0123456789:data-platform,pay-ci:k-pay-0123456789:payments"
KEY = {"X-API-Key": "k-pay-0123456789"}
DEMO = Caller(name="demo", team="data-platform", demo=True)
PAY = Caller(name="pay-ci", team="payments", demo=False)


def fake_rerank(query: str, docs: list[str]) -> list[float]:
    """Word overlap with the query: enough to order the test chunks (as in the HW 3 tests)."""
    words = set(query.lower().split())
    return [float(len(words & set(d.lower().split()))) for d in docs]


def test_index() -> Index:
    return Index(CHUNKS, embed_fn=fake_embed, rerank_fn=fake_rerank)


test_index.__test__ = False  # a fixture, not a test


def settings(tmp_path: Path, *, demo: bool = True, **env: str) -> Settings:
    """Two keys (`demo` → data-platform, `pay-ci` → payments); state and traces under tmp_path."""
    s = load_settings(
        {
            "API_KEYS": KEYS,
            "DEMO_KEY_NAME": "demo" if demo else "",
            # the name the test client sends in Host (patch 40.3: the host check)
            "ALLOWED_HOSTS": "testserver",
            **env,
        }
    )
    return dataclasses.replace(
        s,
        api=s.api.model_copy(update={"var_dir": tmp_path / "var" / "api"}),
        agent=s.agent.model_copy(update={"traces_dir": tmp_path / "traces"}),
    )


def fake_mcp(team: str, client: FakeMcpClient | None = None) -> McpTools:
    """The real MCP client of step 30 over a fake session (no server process)."""
    return McpTools(team, client_factory=lambda _params: client or FakeMcpClient())


def resources(tmp_path: Path, s: Settings | None = None, **fields) -> Resources:
    s = s or settings(tmp_path)
    res = Resources(
        settings=s,
        tracer=Tracer(
            s.agent.traces_dir / "api.jsonl", redact=redact
        ),  # as the service
        teams=Teams(s, mcp_factory=fake_mcp),
        slots=RunSlots(s.api.max_concurrent_runs, s.api.run_wait_s),
        index=test_index(),
        redis=FakeAsyncRedis(
            server=FakeServer()
        ),  # each call its own server: no shared state
    )
    res = dataclasses.replace(res, **fields)
    if res.jobs is None:  # on the Redis the test chose
        res.jobs = Jobs(
            res.redis,
            ttl_s=s.api.job_ttl_s,
            max_running=s.api.max_concurrent_jobs,
        )
    return res


def search_turn(query: str = "back up all data"):
    """A model turn that calls search_corpus once."""
    return turn(
        tool_uses=[
            (
                "search_corpus",
                {"query": query, "doc_types": None, "published_from": None},
            )
        ]
    )


def seed_rate_limit(server: FakeServer, key_name: str, count: int = 10_000) -> None:
    """Put a key's per-minute counter over its limit, in this minute and the next.

    A test seeds before it sends the request; if the minute rolls over in between, the request
    would be counted in a fresh bucket and the test would fail by the clock alone.
    """
    minute = int(datetime.now(UTC).timestamp() // 60)
    client = FakeRedis(server=server)
    for m in (minute, minute + 1):
        client.set(f"aaa:rl:{key_name}:{m}", count)


@contextmanager
def app_client(tmp_path: Path, *, demo: bool = True, **fields):
    """The application over `resources(...)`, run by the test client (lifespan included).

    `fields` replace fields of the Resources (`index=None`, `llm=None`, …). The model is a
    placeholder unless the test overrides `get_llm`. Server errors become responses, as in
    production, instead of being raised into the test.
    """
    s = settings(tmp_path, demo=demo)
    fields.setdefault("llm", object())

    async def build(_settings: Settings) -> Resources:
        return resources(tmp_path, s, **fields)

    app = create_app(s, build=build)
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client, app


def ask_then_leave(app, payload: dict) -> asyncio.Task:
    """A raw ASGI `POST /v1/ask` whose client sends its body and closes the connection.

    `receive` answers `http.disconnect` at once after the body: Starlette's `is_disconnected` polls
    without waiting, as uvicorn's queue does. The task ends when the app does.
    """
    body = json.dumps(payload).encode()
    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(_message):
        pass

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/ask",
        "raw_path": b"/v1/ask",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"testserver"),
            (b"content-type", b"application/json"),
            (b"x-api-key", b"k-pay-0123456789"),
        ],
        "client": ("test", 1),
        "server": ("test", 80),
    }
    return asyncio.create_task(app(scope, receive, send))
