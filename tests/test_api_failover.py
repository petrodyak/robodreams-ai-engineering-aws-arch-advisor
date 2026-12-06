"""Fallback and the circuit breaker (spec §12, Task 36.1)."""

import dataclasses
import json
import logging
import time
from datetime import UTC, datetime

import anthropic
import httpx2
import pytest
from fakeredis import FakeAsyncRedis, FakeRedis, FakeServer

from src.agent.faults import parse_faults, rate_limited, unavailable
from src.agent.llm import PriceTierExceeded
from src.api.cache import CachedAnswer
from src.api.deps import get_llm
from src.api.failover import Circuit, after_failure, classify
from src.api.runs import AgentRun
from tests.agent_fixtures import FakeLLM, turn
from tests.api_fixtures import KEY, app_client, search_turn, settings
from tests.test_api_approvals import read_arch, record_turn
from tests.test_api_jobs import poll
from tests.test_api_metrics import value
from tests.test_api_stream import parse

QUESTION = {"question": "How do I back up DynamoDB?"}
REQUEST = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")


def status_error(cls, code: int):
    return cls("x", response=httpx2.Response(code, request=REQUEST), body=None)


def refused_key():
    return status_error(anthropic.AuthenticationError, 401)


class AttemptingLLM(FakeLLM):
    """A FakeLLM that runs `before_attempt` as the real client does: how FAULTS reaches it."""

    async def call(self, *args, before_attempt=None, **kwargs):
        if before_attempt is not None:
            before_attempt()
        return await super().call(*args, **kwargs)


def _app(tmp_path, server, model, faults: str = ""):
    s = settings(tmp_path)
    if faults:
        s = dataclasses.replace(s, faults=parse_faults(faults))
    cm = app_client(tmp_path, redis=FakeAsyncRedis(server=server), settings=s)
    c, app = cm.__enter__()
    app.dependency_overrides[get_llm] = lambda: model
    return cm, c, app


def _cache_entries(server) -> dict:
    r = FakeRedis(server=server)
    return {k: json.loads(r.get(k)) for k in r.keys("aaa:cache:*")}


def _answered_once(tmp_path, server) -> dict:
    """One normal answer, written to the cache (a payments key: no sandbox rebuild)."""
    cm, c, _ = _app(tmp_path, server, FakeLLM(search_turn(), turn("Use backups [S1].")))
    body = c.post("/v1/ask", json=QUESTION, headers=KEY).json()
    cm.__exit__(None, None, None)
    assert len(_cache_entries(server)) == 1
    return body


# classify and after_failure --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (unavailable(), "outage"),
        (rate_limited(), "outage"),
        (anthropic.APITimeoutError(request=REQUEST), "outage"),
        (anthropic.APIConnectionError(request=REQUEST), "outage"),
        (status_error(anthropic.InternalServerError, 529), "outage"),
        (refused_key(), "not_configured"),
        (status_error(anthropic.PermissionDeniedError, 403), "not_configured"),
        (status_error(anthropic.BadRequestError, 400), "bug"),
        (RuntimeError("x"), "bug"),
    ],
)
def test_classify(error, kind):
    assert classify(error) == kind


def test_after_failure_prefers_a_queued_approval_then_the_cache():
    run = AgentRun(result=None, session_id=1, sources=[], wrote=True, pending=["a"])
    no_approval = dataclasses.replace(run, pending=[])
    entry = CachedAnswer(body={}, age_s=1, stale=False)
    assert after_failure(run, entry) == "partial"
    assert after_failure(no_approval, entry) == "cached"
    assert after_failure(None, entry) == "cached"
    assert after_failure(no_approval, None) == "unavailable"
    assert after_failure(None, None) == "unavailable"


# the circuit --------------------------------------------------------------------------------------


def _circuit(server=None) -> Circuit:
    return Circuit(FakeAsyncRedis(server=server or FakeServer()), failures=3, open_s=30)


async def test_three_failures_in_a_row_open_it_for_open_s():
    circuit = _circuit()
    for _ in range(2):
        await circuit.record(False, now=100)
    assert await circuit.allow(now=100) and not await circuit.is_open(now=100)
    await circuit.record(False, now=100)
    assert await circuit.is_open(now=100)
    assert not await circuit.allow(now=129)


async def test_a_success_between_failures_starts_the_count_again():
    circuit = _circuit()
    await circuit.record(False, now=100)
    await circuit.record(False, now=100)
    await circuit.record(True, now=100)
    await circuit.record(False, now=100)
    assert await circuit.allow(now=100)


async def test_after_open_s_one_probe_is_let_through_and_its_success_closes_it():
    circuit = _circuit()
    for _ in range(3):
        await circuit.record(False, now=100)
    assert await circuit.allow(now=130)  # the probe
    assert not await circuit.allow(now=130)  # only one
    await circuit.record(True, now=131)
    assert await circuit.allow(now=131) and await circuit.allow(now=131)
    assert not await circuit.is_open(now=131)


async def test_a_failed_probe_opens_it_again():
    circuit = _circuit()
    for _ in range(3):
        await circuit.record(False, now=100)
    assert await circuit.allow(now=130)
    await circuit.record(False, now=131)
    assert await circuit.is_open(now=131)
    assert not await circuit.allow(now=160)
    assert await circuit.allow(now=161)


async def test_a_redis_that_is_down_counts_as_closed_with_a_warning(caplog):
    server = FakeServer()
    circuit = _circuit(server)
    server.connected = False
    with caplog.at_level(logging.WARNING):
        assert await circuit.allow(now=100)
        await circuit.record(False, now=100)
        assert not await circuit.is_open(now=100)
    assert any("circuit" in r.getMessage() for r in caplog.records)


# through the API ----------------------------------------------------------------------------------


@pytest.mark.parametrize("surface", ["ask", "stream", "job"])
def test_a_provider_503_is_never_a_500(tmp_path, surface):  # §16
    cm, c, _ = _app(tmp_path, FakeServer(), FakeLLM(unavailable()))
    try:
        if surface == "ask":
            r = c.post("/v1/ask", json=QUESTION, headers=KEY)
            assert r.status_code == 503
            assert r.json()["error"]["code"] == "provider_unavailable"
            assert r.headers["Retry-After"] == "30"
        elif surface == "stream":
            r = c.post("/v1/ask/stream", json=QUESTION, headers=KEY)
            [error] = [e for e in parse(r.text) if e.event == "error"]
            assert error.data["code"] == "provider_unavailable"
            assert error.data["retry_after"] == 30
        else:
            review = {"architecture_id": "lakehouse-iceberg"}
            job_id = c.post("/v1/reviews", json=review, headers=KEY).json()["job_id"]
            job = poll(c, job_id)
            assert job["status"] == "failed"
            assert job["error"]["code"] == "provider_unavailable"
    finally:
        cm.__exit__(None, None, None)


def test_with_a_cached_answer_the_client_gets_it_marked_degraded(tmp_path):
    server = FakeServer()
    first = _answered_once(tmp_path, server)
    # under FAULTS the admission serves no hit (ruling A): the run meets the outage first
    model = AttemptingLLM(turn("never"))
    cm, c, _ = _app(tmp_path, server, model, faults="503:model")
    r = c.post("/v1/ask", json=QUESTION, headers=KEY)
    cm.__exit__(None, None, None)
    assert r.status_code == 200
    body = r.json()
    assert body["answer"] == first["answer"] and body["stop"] == "answer"
    assert (body["cached"], body["degraded"]) == (True, True)
    assert body["cached_age_s"] is not None and model.requests == []


def test_a_stale_entry_is_served_degraded_with_its_age(tmp_path):
    server = FakeServer()
    first = _answered_once(tmp_path, server)
    r = FakeRedis(server=server)
    [key] = r.keys("aaa:cache:*")
    entry = json.loads(r.get(key))
    entry["at"] = time.time() - 4000  # past the TTL (3600 s), still stored
    r.set(key, json.dumps(entry))
    cm, c, _ = _app(tmp_path, server, FakeLLM(unavailable()))
    resp = c.post("/v1/ask", json=QUESTION, headers=KEY)
    cm.__exit__(None, None, None)
    body = resp.json()
    assert resp.status_code == 200 and body["answer"] == first["answer"]
    assert body["degraded"] and body["cached"] and body["cached_age_s"] >= 4000


def test_after_an_approval_was_queued_the_answer_is_200_partial_with_it(tmp_path):
    model = FakeLLM(read_arch(), search_turn(), record_turn(), unavailable())
    cm, c, _ = _app(tmp_path, FakeServer(), model)
    r = c.post(
        "/v1/ask",
        json={"question": "Review lakehouse-iceberg and record what you find."},
        headers=KEY,
    )
    cm.__exit__(None, None, None)
    assert r.status_code == 200
    body = r.json()
    assert (body["stop"], body["partial"], body["degraded"]) == ("error", True, True)
    assert body["pending_approvals"]


def test_three_failed_calls_open_the_circuit_and_the_next_request_calls_no_model(
    tmp_path,
):
    model = FakeLLM(unavailable())
    cm, c, _ = _app(tmp_path, FakeServer(), model)
    for i in range(3):
        c.post("/v1/ask", json={"question": f"question {i}?"}, headers=KEY)
    calls = len(model.requests)
    r = c.post("/v1/ask", json={"question": "question 4?"}, headers=KEY)
    text = c.get("/metrics").text
    cm.__exit__(None, None, None)
    assert calls == 3 and len(model.requests) == 3
    assert r.status_code == 503 and r.json()["error"]["code"] == "provider_unavailable"
    assert value(text, "aaa_circuit_open") == 1


def _half_open(server) -> None:
    """Three failures and an open time that has passed: the next request is the probe."""
    r = FakeRedis(server=server)
    r.set("aaa:circuit:failures", 3)
    r.set("aaa:circuit:open_until", time.time() - 1)


def test_a_probe_whose_first_call_returned_and_whose_next_failed_opens_it_again(
    tmp_path,
):  # step 36 review, I1: the success must not close the circuit the failure ends in
    server = FakeServer()
    _half_open(server)
    cm, c, _ = _app(tmp_path, server, FakeLLM(search_turn(), unavailable()))
    r = c.post("/v1/ask", json=QUESTION, headers=KEY)
    after = c.post("/v1/ask", json={"question": "Another one?"}, headers=KEY)
    cm.__exit__(None, None, None)
    assert r.status_code == 503 and after.status_code == 503
    redis = FakeRedis(server=server)
    assert float(redis.get("aaa:circuit:open_until")) > time.time()
    assert int(redis.get("aaa:circuit:failures")) == 4


def test_a_probe_that_answers_closes_it(tmp_path):
    server = FakeServer()
    _half_open(server)
    model = FakeLLM(search_turn(), turn("Use backups [S1]."))
    cm, c, _ = _app(tmp_path, server, model)
    r = c.post("/v1/ask", json=QUESTION, headers=KEY)
    cm.__exit__(None, None, None)
    assert r.status_code == 200
    assert FakeRedis(server=server).keys("aaa:circuit:*") == []


@pytest.mark.parametrize(
    ("failure", "status"),
    [(refused_key(), 503), (status_error(anthropic.BadRequestError, 400), 500)],
)
def test_a_refusal_after_an_approval_was_queued_still_changes_the_teams_state(
    tmp_path, failure, status
):  # step 36 review, I2: cached answers made before the approval must stop matching
    server = FakeServer()
    model = FakeLLM(read_arch(), search_turn(), record_turn(), failure)
    cm, c, _ = _app(tmp_path, server, model)
    r = c.post(
        "/v1/ask",
        json={"question": "Review lakehouse-iceberg and record what you find."},
        headers=KEY,
    )
    cm.__exit__(None, None, None)
    assert r.status_code == status
    assert int(FakeRedis(server=server).get("aaa:state:payments") or 0) == 1


def test_a_stream_voids_its_preview_before_a_degraded_answer(tmp_path):
    # §3: the page must not keep text of the run that failed. The HW 3 loop sends `retry` when a
    # turn with text ends in a tool call, so no unvoided token is left before the failing call
    server = FakeServer()
    first = _answered_once(tmp_path, server)
    r = FakeRedis(server=server)
    [key] = r.keys("aaa:cache:*")
    entry = json.loads(r.get(key))
    entry["at"] = time.time() - 4000
    r.set(key, json.dumps(entry))
    talking = turn(
        "Let me search the corpus.",
        tool_uses=[
            (
                "search_corpus",
                {"query": "backups", "doc_types": None, "published_from": None},
            )
        ],
    )
    cm, c, _ = _app(tmp_path, server, FakeLLM(talking, unavailable()))
    events = parse(c.post("/v1/ask/stream", json=QUESTION, headers=KEY).text)
    cm.__exit__(None, None, None)
    kinds = [e.event for e in events]
    assert kinds[-1] == "done" and events[-1].data["degraded"]
    assert events[-1].data["answer"] == first["answer"]
    assert "token" in kinds  # the preview was shown …
    last_token = max(i for i, k in enumerate(kinds) if k == "token")
    assert "retry" in kinds[last_token:]  # … and voided before the degraded answer


def test_a_refused_model_key_is_503_not_configured_and_opens_nothing(tmp_path, caplog):
    server = FakeServer()
    cm, c, _ = _app(tmp_path, server, FakeLLM(refused_key()))
    with caplog.at_level(logging.ERROR):
        rs = [c.post("/v1/ask", json=QUESTION, headers=KEY) for _ in range(4)]
    cm.__exit__(None, None, None)
    assert {r.status_code for r in rs} == {503}
    assert {r.json()["error"]["code"] for r in rs} == {"not_configured"}
    assert FakeRedis(server=server).keys("aaa:circuit:*") == []
    assert any(
        r.levelno == logging.ERROR and "model key" in r.getMessage()
        for r in caplog.records
    )


def test_another_4xx_from_the_provider_is_a_500(tmp_path):
    bad = status_error(anthropic.BadRequestError, 400)
    cm, c, _ = _app(tmp_path, FakeServer(), FakeLLM(bad))
    r = c.post("/v1/ask", json=QUESTION, headers=KEY)
    cm.__exit__(None, None, None)
    assert r.status_code == 500 and r.json()["error"]["code"] == "internal"


def test_the_price_tier_stop_stays_a_200_partial_result(tmp_path):
    paid = turn("x", usd=0.07, input_tokens=120_000)

    class OverLLM(FakeLLM):
        async def call(self, *a, **k):
            await super().call(*a, **k)
            raise PriceTierExceeded(paid)

    cm, c, _ = _app(tmp_path, FakeServer(), OverLLM(turn("never")))
    r = c.post("/v1/ask", json=QUESTION, headers=KEY)
    cm.__exit__(None, None, None)
    body = r.json()
    assert r.status_code == 200
    assert (body["stop"], body["partial"], body["degraded"]) == ("error", True, False)


def test_what_was_spent_before_the_failure_is_charged(tmp_path):
    server = FakeServer()
    paid = turn(
        tool_uses=[
            (
                "search_corpus",
                {"query": "backups", "doc_types": None, "published_from": None},
            )
        ],
        usd=0.02,
    )
    cm, c, _ = _app(tmp_path, server, FakeLLM(paid, unavailable()))
    r = c.post("/v1/ask", json=QUESTION, headers=KEY)
    cm.__exit__(None, None, None)
    assert r.status_code == 503
    key = f"aaa:budget:pay-ci:{datetime.now(UTC).date().isoformat()}"
    spent_micro = int(FakeRedis(server=server).get(key) or 0)
    assert spent_micro == 20_000  # $0.02: the paid call, not the reservation


def test_a_degraded_answer_is_not_cached(tmp_path):
    server = FakeServer()
    _answered_once(tmp_path, server)
    before = _cache_entries(server)
    cm, c, _ = _app(tmp_path, server, AttemptingLLM(turn("x")), faults="503:model")
    assert c.post("/v1/ask", json=QUESTION, headers=KEY).json()["degraded"]
    cm.__exit__(None, None, None)
    assert _cache_entries(server) == before  # the same entry, its time not renewed


@pytest.mark.parametrize(
    "error",
    [
        unavailable(),
        rate_limited(),
        anthropic.APITimeoutError(request=REQUEST),
        anthropic.APIConnectionError(request=REQUEST),
        status_error(anthropic.InternalServerError, 500),
        status_error(anthropic.InternalServerError, 529),
        refused_key(),
        status_error(anthropic.PermissionDeniedError, 403),
    ],
)
def test_none_of_the_listed_failures_is_a_500(tmp_path, error):  # §3
    for surface in ("/v1/ask", "/v1/ask/stream"):
        cm, c, _ = _app(tmp_path, FakeServer(), FakeLLM(error))
        r = c.post(surface, json=QUESTION, headers=KEY)
        cm.__exit__(None, None, None)
        assert r.status_code != 500
        if surface.endswith("stream"):
            codes = [e.data.get("code") for e in parse(r.text) if e.event == "error"]
            assert "internal" not in codes
