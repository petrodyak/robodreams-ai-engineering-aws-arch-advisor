"""The application: start-up, `/healthz`, readiness, no model key, the sandbox (spec §7, §12, Task 31.4)."""

import json
import logging
from contextlib import contextmanager

import pytest
from fakeredis import FakeAsyncRedis, FakeRedis, FakeServer
from starlette.requests import ClientDisconnect
from starlette.testclient import TestClient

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


# patch 40.3 (review of 07.12, S3): a body has a size limit, checked before the key and the parsing
def test_a_body_over_the_limit_is_refused_before_the_key_is_read(tmp_path):
    with app_client(tmp_path, demo=False) as (c, _app):
        r = c.post(
            "/v1/ask",
            content=b"x" * 70_000,
            headers={"content-type": "application/json"},
        )
    assert (
        r.status_code == 413
    )  # no key was sent: not a 401, and not a 422 of the parser
    assert r.json()["error"]["code"] == "payload_too_large"
    assert r.json()["error"]["trace_id"] == r.headers["X-Trace-Id"]


def test_a_body_without_a_declared_length_is_counted(tmp_path):
    def pieces():
        for _ in range(70):
            yield b"x" * 1000

    with app_client(tmp_path, demo=False) as (c, _app):
        r = c.post(
            "/v1/ask", content=pieces(), headers={"content-type": "application/json"}
        )
    assert "content-length" not in r.request.headers
    assert r.status_code == 413
    assert r.json()["error"]["code"] == "payload_too_large"


@pytest.mark.parametrize("letter,size", [("я", 24_016), ("𝒜", 48_016)])
def test_the_longest_legal_question_fits(tmp_path, letter, size):
    # a client that escapes non-ASCII (json.dumps by default) sends 6 bytes a character, and 12
    # for a character outside the basic plane (two \uXXXX): review of patch 40.3
    body = json.dumps({"question": letter * 4000})
    assert len(body) == size
    with app_client(tmp_path, demo=False) as (c, _app):
        r = c.post(
            "/v1/ask", content=body, headers={"content-type": "application/json"}
        )
    assert r.status_code == 401  # it reached the key check: the limit let it through


def test_a_body_at_the_limit_passes_and_one_byte_more_does_not(tmp_path):
    with app_client(tmp_path, demo=False) as (c, _app):
        at = c.post("/v1/ask", content=b"x" * 65_536)
        over = c.post("/v1/ask", content=b"x" * 65_537)
    assert (at.status_code, over.status_code) == (401, 413)


def _declared(length: bytes) -> tuple[list[str], list[int]]:
    """One request with this Content-Length through the middleware alone: what the application
    saw, and the statuses sent."""
    import asyncio
    from types import SimpleNamespace

    from src.api.middleware import BodyLimitMiddleware

    reached: list[str] = []
    statuses: list[int] = []

    async def inner(scope, receive, send):
        reached.append(scope["path"])

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            statuses.append(message["status"])

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/v1/ask",
        "app": SimpleNamespace(state=SimpleNamespace()),
        "headers": [(b"content-length", length)],
    }
    asyncio.run(BodyLimitMiddleware(inner)(scope, receive, send))
    return reached, statuses


def test_a_declared_length_of_five_thousand_digits_is_refused_not_a_crash():
    # review of patch 40.3: int() refuses a string of more than 4,300 digits
    assert _declared(b"9" * 5000) == ([], [413])


def test_a_declared_length_that_is_no_number_leaves_the_count_to_decide():
    # "²" is a digit to str.isdigit and not a number to int()
    assert _declared("²".encode("latin-1")) == (["/v1/ask"], [])
    assert _declared(b"-1") == (["/v1/ask"], [])


# patch 40.3 (review of 07.12, S10): the Host header is checked ---------------------------------------
# A page of another origin whose name is pointed at 127.0.0.1 (DNS rebinding) reaches a local
# service with its own name in Host; in demo mode it would then act with the demo key.


@contextmanager
def hosts_client(tmp_path, allowed: str):
    s = settings(tmp_path, ALLOWED_HOSTS=allowed)

    async def build(_settings):
        return resources(tmp_path, s, llm=object())

    with TestClient(create_app(s, build=build), raise_server_exceptions=False) as c:
        yield c


def test_a_request_for_another_host_is_refused(tmp_path):
    with hosts_client(tmp_path, "") as c:
        r = c.get("/healthz", headers={"Host": "evil.example:8000"})
        page = c.get("/", headers={"Host": "evil.example"})
    assert r.status_code == 400 and page.status_code == 400
    assert r.json()["error"]["code"] == "invalid_host"
    assert r.json()["error"]["trace_id"] == r.headers["X-Trace-Id"]


@pytest.mark.parametrize(
    "host", ["localhost:8000", "127.0.0.1:8000", "[::1]:8000", "LOCALHOST", "localhost"]
)
def test_the_local_names_are_accepted_when_nothing_is_set(tmp_path, host):
    # 127.0.0.1:8000 is what the health check of compose.yaml sends
    with hosts_client(tmp_path, "") as c:
        assert c.get("/healthz", headers={"Host": host}).status_code == 200


def test_a_configured_host_replaces_the_local_names(tmp_path):
    with hosts_client(tmp_path, "advisor.example.com, API.example.com") as c:
        ok = c.get("/healthz", headers={"Host": "api.example.com:443"})
        local = c.get("/healthz", headers={"Host": "localhost:8000"})
        sub = c.get("/healthz", headers={"Host": "x.advisor.example.com"})
    assert (ok.status_code, local.status_code, sub.status_code) == (200, 400, 400)


def test_a_star_accepts_every_host(tmp_path):
    with hosts_client(tmp_path, "*") as c:
        assert (
            c.get("/healthz", headers={"Host": "anything.example"}).status_code == 200
        )


def test_a_request_without_a_usable_host_is_refused(tmp_path):
    with hosts_client(tmp_path, "") as c:
        assert c.get("/healthz", headers={"Host": ""}).status_code == 400


def test_the_host_is_checked_before_the_body_is_read(tmp_path):
    with hosts_client(tmp_path, "") as c:
        r = c.post("/v1/ask", content=b"x" * 70_000, headers={"Host": "evil.example"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_host"


def test_a_name_after_an_ipv6_bracket_is_not_the_local_host(tmp_path):
    # review of patch 40.3: "[::1].evil.example" was read as "[::1]"
    from src.api.middleware import host_of

    assert host_of("[::1]:8000") == "[::1]" and host_of("[::1]") == "[::1]"
    assert host_of("[::1].evil.example:80") != "[::1]"
    assert host_of("[::1]evil.example") != "[::1]"
    with hosts_client(tmp_path, "") as c:
        r = c.get("/healthz", headers={"Host": "[::1].evil.example:80"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_host"
