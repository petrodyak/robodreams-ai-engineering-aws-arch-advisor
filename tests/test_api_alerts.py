"""The alert on model-call failures (spec §11 "Alert"; Task 35.3)."""

import json
import logging

import anthropic
import httpx2
import pytest

from src.agent.faults import rate_limited, unavailable
from src.agent.llm import DeadlineExceeded
from src.api.alerts import (
    Alert,
    FailureWindow,
    ProviderHealth,
    file_sink,
    log_sink,
    webhook_sink,
)
from src.api.deps import get_llm
from src.api.metrics import Metrics
from tests.agent_fixtures import FakeLLM, turn
from tests.api_fixtures import KEY, app_client, search_turn
from tests.test_api_metrics import value

QUESTION = {"question": "How do I back up DynamoDB?"}


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _alert(clock: Clock, sinks=()) -> tuple[FailureWindow, Alert, list[dict]]:
    events: list[dict] = []

    async def keep(event: dict) -> None:
        events.append(event)

    window = FailureWindow(300, clock=clock)
    alert = Alert(window, min_calls=5, share=0.2, sinks=[keep, *sinks])
    return window, alert, events


async def test_it_fires_once_when_more_than_a_fifth_of_five_calls_failed():
    window, alert, events = _alert(Clock())
    for ok in (True, True, True, False, False):
        window.record(ok)
    assert await alert.evaluate() == "firing" and alert.firing
    assert await alert.evaluate() is None  # still true: not sent again
    [event] = events
    assert event["alert"] == "provider_failure_rate" and event["state"] == "firing"
    assert event["calls"] == 5 and event["failed_share"] == 0.4
    assert "status page" in event["what_to_do"] and event["ts"]


async def test_four_calls_never_fire():
    window, alert, events = _alert(Clock())
    for _ in range(4):
        window.record(False)
    assert await alert.evaluate() is None and events == []


async def test_exactly_a_fifth_does_not_fire():  # "more than 20 %"
    window, alert, events = _alert(Clock())
    for ok in (True, True, True, True, False):
        window.record(ok)
    assert window.stats() == (5, 0.2)
    assert await alert.evaluate() is None and events == []


async def test_it_resolves_once_when_the_window_moves_on():
    clock = Clock()
    window, alert, events = _alert(clock)
    for _ in range(5):
        window.record(False)
    assert await alert.evaluate() == "firing"
    clock.t += 301  # the failures leave the five minutes
    assert window.stats() == (0, 0.0)
    assert await alert.evaluate() == "resolved" and not alert.firing
    assert await alert.evaluate() is None
    assert [e["state"] for e in events] == ["firing", "resolved"]


async def test_each_sink_gets_the_event_and_a_failing_sink_stops_no_other(
    tmp_path, caplog
):
    async def broken(_event: dict) -> None:
        raise OSError("the disk is full")

    path = tmp_path / "var" / "alerts.jsonl"
    window, alert, events = _alert(Clock(), sinks=[broken, file_sink(path), log_sink])
    for _ in range(5):
        window.record(False)
    with caplog.at_level(logging.WARNING):
        assert await alert.evaluate() == "firing"
    assert len(events) == 1
    [line] = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]
    assert line["state"] == "firing" and line["calls"] == 5
    errors = [r for r in caplog.records if r.name == "api.alert"]
    assert errors and errors[0].levelno == logging.ERROR
    assert any("the disk is full" in r.getMessage() for r in caplog.records)


async def test_the_webhook_posts_the_event_as_json_and_a_failure_is_logged(caplog):
    sent = []

    def post(url: str, body: bytes) -> None:
        sent.append((url, json.loads(body)))

    await webhook_sink("https://hooks.example.com/x", post=post)({"state": "firing"})
    assert sent == [("https://hooks.example.com/x", {"state": "firing"})]

    def down(_url: str, _body: bytes) -> None:
        raise OSError("connection refused")

    with caplog.at_level(logging.WARNING):
        await webhook_sink("https://hooks.example.com/x", post=down)({"state": "x"})
    assert any("connection refused" in r.getMessage() for r in caplog.records)


def test_provider_health_counts_a_failure_in_the_window_and_the_metrics():
    metrics = Metrics()
    health = ProviderHealth(FailureWindow(300, clock=Clock()), metrics)
    health.record(True)
    health.record(False, unavailable())
    assert health.window.stats() == (2, 0.5)
    text = metrics.render().decode()
    assert value(text, "aaa_provider_errors_total", kind="5xx") == 1


# through the API ----------------------------------------------------------------------------------


def _ask(tmp_path, *turns):
    model = FakeLLM(*turns)
    with app_client(tmp_path) as (c, app):
        app.dependency_overrides[get_llm] = lambda: model
        r = c.post("/v1/ask", json=QUESTION, headers=KEY)
        res = app.state.resources
        text = c.get("/metrics").text
    return r, res, text


def test_an_answered_request_counts_each_model_call_as_a_success(tmp_path):
    r, res, _ = _ask(tmp_path, search_turn(), turn("Use backups [S1]."))
    assert r.status_code == 200
    assert res.health.window.stats() == (2, 0.0)


def test_a_provider_failure_through_the_api_is_counted_once_not_per_attempt(tmp_path):
    # the model client retried inside its call (three attempts) and gave up: one failure
    error = unavailable()
    error.attempts = 3
    r, res, text = _ask(tmp_path, error)
    # step 36 (§12): an outage with nothing cached is 503 provider_unavailable, not a 200
    assert r.json()["error"]["code"] == "provider_unavailable"
    assert res.health.window.stats() == (1, 1.0)
    assert value(text, "aaa_provider_errors_total", kind="5xx") == 1
    # the attempts of a call that failed are attempts too (step 35 review, finding 2)
    assert value(text, "aaa_model_attempts_total") == 3


def test_a_rate_limit_of_the_provider_is_a_failure_of_kind_429(tmp_path):
    _r, res, text = _ask(tmp_path, rate_limited())
    assert res.health.window.stats() == (1, 1.0)
    assert value(text, "aaa_provider_errors_total", kind="429") == 1


def test_a_refused_model_key_is_not_a_provider_failure(tmp_path):
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    refused = anthropic.AuthenticationError(
        "invalid x-api-key", response=httpx2.Response(401, request=request), body=None
    )
    r, res, text = _ask(tmp_path, refused)
    # step 36 (§12 "Not an outage"): 503 not_configured, not a 200
    assert r.json()["error"]["code"] == "not_configured"
    assert res.health.window.stats() == (0, 0.0)
    assert value(text, "aaa_provider_errors_total", kind="other") == 0


def test_provider_timeouts_that_used_up_the_time_are_counted_as_a_failure(tmp_path):
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    out_of_time = DeadlineExceeded("no time left for the model call (60 s given)")
    out_of_time.__cause__ = anthropic.APITimeoutError(request=request)
    r, res, text = _ask(tmp_path, out_of_time)
    # P9 (plan 40.5.5): a run that only waited for the model is an outage
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "provider_unavailable"
    assert res.health.window.stats() == (1, 1.0)
    assert value(text, "aaa_provider_errors_total", kind="timeout") == 1


def test_a_time_limit_whose_cause_is_not_the_provider_is_not_counted(tmp_path):
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    out_of_time = DeadlineExceeded("no time left for the model call (60 s given)")
    out_of_time.__cause__ = anthropic.AuthenticationError(
        "invalid x-api-key", response=httpx2.Response(401, request=request), body=None
    )
    _r, res, _ = _ask(tmp_path, out_of_time)
    assert res.health.window.stats() == (0, 0.0)


def test_the_time_limit_alone_is_not_a_provider_failure(tmp_path):
    # the request's own time ran out before a call could start: not the provider's fault
    _r, res, _ = _ask(tmp_path, DeadlineExceeded("no time left for the model call"))
    assert res.health.window.stats() == (0, 0.0)


def test_the_service_writes_its_alert_next_to_the_traces(tmp_path):
    import dataclasses

    from tests.api_fixtures import settings

    # step 36: the circuit would open after three failures and spare the next calls; this test is
    # about the alert's sink, so the circuit opens later than its five calls
    s = settings(tmp_path)
    s = dataclasses.replace(s, api=s.api.model_copy(update={"circuit_failures": 10}))
    model = FakeLLM(unavailable())
    with app_client(tmp_path, settings=s) as (c, app):
        app.dependency_overrides[get_llm] = lambda: model
        for _ in range(5):
            c.post("/v1/ask", json=QUESTION, headers=KEY)
        res = app.state.resources
        assert c.portal.call(res.alert.evaluate) == "firing"
    [line] = [json.loads(x) for x in (tmp_path / "alerts.jsonl").open()]
    assert line["state"] == "firing" and line["calls"] == 5
    assert line["failed_share"] == 1.0


@pytest.mark.parametrize("url", [None, "https://hooks.example.com/x"])
def test_the_webhook_is_a_sink_only_when_its_url_is_set(tmp_path, url):
    from src.api.alerts import sinks_for
    from tests.api_fixtures import settings

    s = settings(tmp_path)
    import dataclasses

    s = dataclasses.replace(s, alert_webhook_url=url)
    assert len(sinks_for(s)) == (3 if url else 2)
