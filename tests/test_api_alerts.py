"""The alert on model-call failures (spec §11 "Alert"; Task 35.3)."""

import asyncio
import json
import logging
from types import SimpleNamespace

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


async def _no_wait(_seconds: float) -> None:
    pass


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
        await webhook_sink("https://hooks.example.com/x", post=down, sleep=_no_wait)(
            {"state": "x"}
        )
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


# patch 40.6.5: the hold, the service alert, the webhook's retries -------------------------------


async def test_an_alert_does_not_resolve_while_the_circuit_is_open():
    clock = Clock()
    window, alert, events = _alert(clock)
    for _ in range(5):
        window.record(False)
    assert await alert.evaluate() == "firing"
    clock.t += 301  # an open circuit makes no calls: the window is empty
    assert window.stats() == (0, 0.0)
    assert await alert.evaluate(held=True) is None and alert.firing
    assert [e["state"] for e in events] == ["firing"]


async def test_it_resolves_after_the_circuit_closed_and_the_window_is_clean():
    clock = Clock()
    window, alert, events = _alert(clock)
    for _ in range(5):
        window.record(False)
    await alert.evaluate()
    clock.t += 301
    assert await alert.evaluate(held=True) is None
    assert await alert.evaluate(held=False) == "resolved" and not alert.firing
    assert [e["state"] for e in events] == ["firing", "resolved"]
    assert {e["condition"] for e in events} == {"provider"}


def test_the_service_alert_fires_on_its_own_500s(tmp_path):
    from src.api.middleware import TraceIdMiddleware

    with app_client(tmp_path) as (c, app):
        res = app.state.resources
        events: list[dict] = []

        async def keep(event: dict) -> None:
            events.append(event)

        res.service_alert.sinks = [keep]
        before = res.service_alert.window.stats()[0]
        # 499 (the client left) and 404 are responses that are not 500 or 503: they are ok
        for status in (200, 200, 499, 404, 200, 500, 500, 503, 500, 500):
            scope = {
                "app": app,
                "trace_id": "t",
                "method": "GET",
                "request_line": 1,
                "route": SimpleNamespace(path="/v1/ask"),
            }
            TraceIdMiddleware._observe(scope, status, 0.01)
        calls, share = res.service_alert.window.stats()
        assert calls - before == 10 and share == 0.5
        assert c.portal.call(res.service_alert.evaluate) == "firing"
        # the provider alert's window is not the service's
        assert res.alert.window.stats() == (0, 0.0)
    [event] = events
    assert event["condition"] == "service" and event["alert"] == "service_error_rate"
    assert event["failed_share"] == 0.5
    assert event["what_to_do"] != res.alert.what_to_do


@pytest.mark.parametrize(
    ("status", "code", "counted"),
    [
        (500, None, True),
        (503, "not_configured", True),  # someone must set the key
        (503, None, True),  # a 503 whose code is not known is a failure
        (503, "busy", False),  # load shedding is a refusal on purpose
        (503, "provider_unavailable", False),  # the provider alert's job
        (429, None, False),
    ],
)
def test_the_service_alert_counts_only_what_is_the_services_failure(
    tmp_path, status, code, counted
):
    from src.api.middleware import TraceIdMiddleware

    with app_client(tmp_path) as (_c, app):
        window = app.state.resources.service_alert.window
        scope = {
            "app": app,
            "trace_id": "t",
            "method": "GET",
            "request_line": 1,
            "route": SimpleNamespace(path="/v1/ask"),
        }
        if code:
            scope["error_code"] = code
        TraceIdMiddleware._observe(scope, status, 0.01)
        assert window.stats()[1] == (1.0 if counted else 0.0)


@pytest.mark.parametrize(
    ("fields", "index_error", "counted"),
    [
        ({"index": None}, None, False),  # the index is loading: compose is waiting
        ({}, None, True),  # the index is loaded: this is Redis down (fails closed)
        ({"index": None}, "the index did not load", True),  # the service cannot start
    ],
    ids=["loading", "redis_down", "index_error"],
)
def test_not_ready_counts_unless_the_index_is_still_loading(
    tmp_path, fields, index_error, counted
):
    from src.api.middleware import TraceIdMiddleware

    with app_client(tmp_path, **fields) as (_c, app):
        res = app.state.resources
        res.index_error = index_error
        scope = {
            "app": app,
            "trace_id": "t",
            "method": "GET",
            "request_line": 1,
            "route": SimpleNamespace(path="/v1/ask"),
            "error_code": "not_ready",
        }
        TraceIdMiddleware._observe(scope, 503, 0.01)
        assert res.service_alert.window.stats() == (1, 1.0 if counted else 0.0)


def test_only_the_apis_own_routes_are_in_the_service_window(tmp_path):
    from src.api.middleware import TraceIdMiddleware

    with app_client(tmp_path) as (_c, app):
        window = app.state.resources.service_alert.window
        before = window.stats()[0]
        for route, status in [("/healthz", 200)] * 8 + [("/v1/ask", 500)] * 2:
            scope = {
                "app": app,
                "trace_id": "t",
                "method": "GET",
                "request_line": 1,
                "route": SimpleNamespace(path=route),
            }
            TraceIdMiddleware._observe(scope, status, 0.01)
        # a path no route matched (a 404) is outside it too
        TraceIdMiddleware._observe(
            {"app": app, "trace_id": "t", "method": "GET", "request_line": 1}, 404, 0.01
        )
        calls, share = window.stats()
        assert calls - before == 2 and share == 1.0


def test_through_the_middleware_not_configured_counts_and_loading_does_not(tmp_path):
    with app_client(tmp_path, llm=None) as (c, app):
        window = app.state.resources.service_alert.window
        r = c.post("/v1/ask", json=QUESTION, headers=KEY)
        assert r.status_code == 503 and r.json()["error"]["code"] == "not_configured"
        assert window.stats() == (1, 1.0)
    with app_client(tmp_path, index=None) as (c, app):
        window = app.state.resources.service_alert.window
        r = c.post("/v1/ask", json=QUESTION, headers=KEY)
        assert r.status_code == 503 and r.json()["error"]["code"] == "not_ready"
        assert window.stats() == (1, 0.0)
        # `/healthz` is outside the service window altogether
        r = c.get("/healthz")
        assert r.status_code == 503 and r.json()["error"]["code"] == "not_ready"
        assert window.stats() == (1, 0.0)


def _loop_for(monkeypatch, rounds: int):
    """Make `alert_loop`'s sleep end the loop (CancelledError) after `rounds` rounds."""
    from src.api import alerts

    left = [rounds]

    async def sleep(_s: float) -> None:
        left[0] -= 1
        if left[0] <= 0:
            raise asyncio.CancelledError

    monkeypatch.setattr(alerts.asyncio, "sleep", sleep)


async def test_a_held_that_raises_stops_neither_the_loop_nor_a_firing_alert(
    monkeypatch,
):
    from src.api.alerts import alert_loop

    clock = Clock()
    window, alert, events = _alert(clock)
    for _ in range(5):
        window.record(False)
    await alert.evaluate()
    clock.t += 301  # the window is empty: only `held` could keep it firing

    asked = []

    async def held() -> bool:
        asked.append(1)
        raise OSError("redis is gone")

    _loop_for(monkeypatch, 3)
    with pytest.raises(asyncio.CancelledError):
        await alert_loop(alert, 30, held=held)
    # asked every round, the loop went on, and "not held" let the clean window resolve it
    assert len(asked) == 3 and not alert.firing
    assert [e["state"] for e in events] == ["firing", "resolved"]


async def test_the_also_alerts_are_evaluated_each_round(monkeypatch):
    from src.api.alerts import alert_loop

    _w, provider, _e = _alert(Clock())
    service_window, service, service_events = _alert(Clock())
    for _ in range(5):
        service_window.record(False)
    _loop_for(monkeypatch, 2)
    with pytest.raises(asyncio.CancelledError):
        await alert_loop(provider, 30, also=(service,))
    assert service.firing and len(service_events) == 1  # evaluated, and once only


async def test_a_webhook_is_tried_three_times():
    calls, naps = [], []

    def post(url: str, body: bytes) -> None:
        calls.append(url)
        if len(calls) < 3:
            raise OSError("connection reset")

    async def nap(seconds: float) -> None:
        naps.append(seconds)

    await webhook_sink("https://hooks.example.com/x", post=post, sleep=nap)({"a": 1})
    assert len(calls) == 3 and naps == [1, 3]


async def test_a_dead_webhook_is_an_error_line_and_the_file_has_the_alert(
    tmp_path, caplog
):
    calls = []

    def down(url: str, body: bytes) -> None:
        calls.append(url)
        raise OSError("connection refused")

    async def nap(_seconds: float) -> None:
        pass

    path = tmp_path / "alerts.jsonl"
    hook = webhook_sink("https://h.example/x", post=down, sleep=nap)
    window, alert, _events = _alert(Clock(), sinks=[file_sink(path), hook])
    for _ in range(5):
        window.record(False)
    with caplog.at_level(logging.WARNING):
        assert await alert.evaluate() == "firing"
    assert len(calls) == 3
    lines = [r for r in caplog.records if r.name == "src.api"]
    assert [r.levelno for r in lines] == [
        logging.ERROR
    ]  # one line, not one per attempt
    assert "connection refused" in lines[0].getMessage()
    [line] = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]
    assert line["state"] == "firing" and line["condition"] == "provider"


async def test_an_alert_line_is_printed_with_time_and_level_once(capsys):
    from src.api.logs import configure_logging

    stop = configure_logging()
    try:
        await log_sink({"state": "firing", "alert": "service_error_rate"})
    finally:
        stop()
    shown = capsys.readouterr()
    lines = [
        x for x in (shown.out + shown.err).splitlines() if "service_error_rate" in x
    ]
    assert len(lines) == 1
    # a time, then the level and the logger's name, as on the service's own lines
    assert " ERROR api.alert " in lines[0] and lines[0][:4].isdigit()
