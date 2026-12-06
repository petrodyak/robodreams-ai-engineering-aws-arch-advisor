"""The application: start-up, `/healthz`, readiness, no model key, the sandbox (spec §7, §12, Task 31.4)."""

import logging

import pytest
from fakeredis import FakeAsyncRedis, FakeRedis, FakeServer
from starlette.requests import ClientDisconnect

from src.agent.llm import ToolUseLLM
from src.api.main import TraceIdMiddleware, build_resources, create_app
from src.api.settings import load_settings
from tests.api_fixtures import KEY, KEYS, app_client, resources, settings

QUESTION = {"question": "How do I back up DynamoDB?"}
# what `build_resources` connects to in this module (reset per test)
REDIS = FakeServer()


@pytest.fixture(autouse=True)
def no_real_redis(monkeypatch):
    """`build_resources` connects to REDIS_URL: here a fake, never a Redis of the machine."""
    global REDIS
    REDIS = FakeServer()
    monkeypatch.setattr(
        "src.api.main.aioredis.Redis.from_url",
        lambda *_a, **_k: FakeAsyncRedis(server=REDIS),
    )


def test_healthz_is_200_when_ready(tmp_path):
    with app_client(tmp_path) as (c, _app):
        r = c.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {
        "status": "ok",
        "index": "ready",
        "model": "configured",
        "redis": "ok",  # Task 32.1
    }
    assert r.headers["X-Trace-Id"]


def test_healthz_is_503_until_the_index_is_ready_and_so_is_every_v1_call(tmp_path):
    with app_client(tmp_path, index=None) as (c, _app):
        health = c.get("/healthz")
        ask = c.post("/v1/ask", json=QUESTION, headers=KEY)
        no_key = c.post("/v1/ask", json=QUESTION)
    for r in (health, ask, no_key):
        assert r.status_code == 503 and r.json()["error"]["code"] == "not_ready"
        assert int(r.headers["Retry-After"]) > 0


def test_a_failed_index_is_named_in_the_log_not_in_the_response(tmp_path):
    # review M7: the error text may hold paths of the host; the response is open to every caller
    error = "FileNotFoundError: /home/app/data/rag/chunks.jsonl"
    with app_client(tmp_path, index=None, index_error=error) as (c, _a):
        r = c.get("/healthz")
    message = r.json()["error"]["message"]
    assert r.status_code == 503 and "did not load" in message
    assert "chunks.jsonl" not in message and "FileNotFoundError" not in message


def test_without_a_model_key_the_service_starts_and_ask_is_503_not_configured(tmp_path):
    with app_client(tmp_path, llm=None) as (c, _app):
        health = c.get("/healthz")
        docs = c.get("/docs")
        ask = c.post("/v1/ask", json=QUESTION, headers=KEY)
    assert health.status_code == 200 and health.json()["model"] == "not_configured"
    assert docs.status_code == 200
    assert ask.status_code == 503 and ask.json()["error"]["code"] == "not_configured"
    assert "Retry-After" not in ask.headers


async def test_start_up_rebuilds_the_sandbox_and_warns_about_a_shared_one(
    tmp_path, caplog
):
    s = settings(tmp_path, API_KEYS=KEYS + ",dp-ci:k-dp-0123456789ab:data-platform")
    var = s.api.var_dir
    var.mkdir(parents=True)
    (var / "data-platform.db").write_text("old")
    (var / "payments.db").write_text("kept")
    with caplog.at_level(logging.WARNING):
        res = await build_resources(s, build_index=False)
    await res.teams.close()
    assert (var / "data-platform.db.prev").read_text() == "old"
    assert (var / "payments.db").read_text() == "kept"
    assert "dp-ci" in caplog.text and "sandbox" in caplog.text


async def test_start_up_with_demo_mode_off_rebuilds_nothing(tmp_path):
    s = settings(tmp_path, demo=False)
    s.api.var_dir.mkdir(parents=True)
    (s.api.var_dir / "data-platform.db").write_text("old")
    res = await build_resources(s, build_index=False)
    await res.teams.close()
    assert (s.api.var_dir / "data-platform.db").read_text() == "old"
    assert FakeRedis(server=REDIS).keys("aaa:state:*") == []  # Task 32.3


async def test_start_up_bumps_the_cache_state_of_the_sandbox(tmp_path):  # Task 32.3
    for _ in range(2):
        res = await build_resources(settings(tmp_path), build_index=False)
        await res.teams.close()
    r = FakeRedis(server=REDIS)
    assert (
        r.get("aaa:state:data-platform") == b"2" and r.get("aaa:state:payments") is None
    )


async def test_start_up_with_redis_down_still_starts(tmp_path, caplog):  # Task 32.3
    REDIS.connected = False
    with caplog.at_level(logging.WARNING):
        res = await build_resources(settings(tmp_path), build_index=False)
    await res.teams.close()
    assert "not bumped" in caplog.text


async def test_build_resources_has_a_model_only_with_a_key(tmp_path, monkeypatch):
    monkeypatch.setenv(
        "ANTHROPIC_API_KEY", "sk-test"
    )  # the SDK reads it; no call is made
    without = await build_resources(settings(tmp_path), build_index=False)
    with_key = await build_resources(
        settings(tmp_path, ANTHROPIC_API_KEY="sk-test"), build_index=False
    )
    assert without.llm is None and with_key.llm is not None


def test_create_app_reads_the_environment_when_given_no_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "src.api.main.load_dotenv", lambda *a, **k: False
    )  # not the real .env
    monkeypatch.setenv("API_KEYS", "")
    monkeypatch.setenv("DEMO_KEY_NAME", "")
    built = []

    async def build(s):
        built.append(s)
        return resources(tmp_path, settings(tmp_path))

    from fastapi.testclient import TestClient

    with TestClient(create_app(build=build)):
        pass
    assert built and built[0].keys.names == []
    assert load_settings({}).keys.names == []


async def test_a_client_that_left_is_not_logged_as_a_bug(caplog):
    # review M1: uvicorn ends a request whose client went away with ClientDisconnect
    async def app(scope, receive, send):
        raise ClientDisconnect()

    async def receive():
        return {"type": "http.disconnect"}

    sent = []

    async def send(message):
        sent.append(message)

    with caplog.at_level(logging.INFO):
        await TraceIdMiddleware(app)({"type": "http", "headers": []}, receive, send)
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert sent == []  # nobody is there to read a 500


class ClosingLLM:
    def __init__(self):
        self.closed = False

    async def aclose(self):
        self.closed = True


def test_shut_down_closes_the_model_client(tmp_path):  # review M9
    llm = ClosingLLM()
    with app_client(tmp_path, llm=llm):
        assert not llm.closed
    assert llm.closed


async def test_the_tool_use_llm_closes_its_http_client():
    class Client:
        closed = False

        async def close(self):
            self.closed = True

    client = Client()
    await ToolUseLLM("claude-haiku-5-5", "low", 100, client=client).aclose()
    assert client.closed
