"""`POST /v1/ask`: schema, keys, demo mode, errors, trace (spec §3, §7, Task 31.4)."""

import asyncio
import json
from datetime import UTC, datetime

import pytest
from fakeredis import FakeAsyncRedis, FakeRedis, FakeServer

from src.api.deps import AdmissionDep, get_llm
from src.api.errors import ApiError
from src.api.main import create_app
from src.api.routes.ask import run_until_gone
from src.api.schemas import MAX_QUESTION_CHARS, AskResponse
from src.api.settings import load_settings
from tests.agent_fixtures import FakeLLM, turn
from tests.api_fixtures import (
    KEY,
    app_client,
    ask_then_leave,
    resources,
    search_turn,
)

QUESTION = {"question": "How do I back up DynamoDB?"}


def answering(*turns):
    return lambda: FakeLLM(*turns)


@pytest.fixture
def client(tmp_path):
    with app_client(tmp_path) as (c, app):
        app.dependency_overrides[get_llm] = answering(
            search_turn(), turn("Use backups [S1].")
        )
        yield c


def test_ask_answers_with_the_schema_of_the_spec(client):
    r = client.post("/v1/ask", json=QUESTION, headers=KEY)
    body = r.json()
    assert r.status_code == 200 and set(body) == set(AskResponse.model_fields)
    assert body["stop"] == "answer" and body["trace_id"] == r.headers["X-Trace-Id"]
    assert body["answer"] == "Use backups [S1]."
    assert [s["label"] for s in body["sources"]] == ["S1"]
    assert body["partial"] is False and body["cached"] is False
    assert body["usage"] == {"input_tokens": 2000, "output_tokens": 200, "steps": 2}
    assert body["cost_usd"] == pytest.approx(0.002)


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"question": ""},
        {"question": "   "},
        {"question": "x" * (MAX_QUESTION_CHARS + 1)},
        {"question": "q", "extra": 1},
        {"question": 5},
    ],
)
def test_a_body_that_does_not_fit_is_422_never_500(client, body):
    r = client.post("/v1/ask", json=body, headers=KEY)
    assert r.status_code == 422
    assert "detail" in r.json() and r.headers["X-Trace-Id"]


def test_a_body_that_is_not_json_is_422(client):
    r = client.post(
        "/v1/ask",
        content=b"not json",
        headers={**KEY, "Content-Type": "application/json"},
    )
    assert r.status_code == 422


def test_the_schema_limit_is_the_config_value():
    assert load_settings({}).api.max_question_chars == MAX_QUESTION_CHARS


def test_no_key_is_401_and_a_wrong_key_is_401(tmp_path):
    with app_client(tmp_path, demo=False) as (c, _app):
        missing = c.post("/v1/ask", json=QUESTION)
        wrong = c.post("/v1/ask", json=QUESTION, headers={"X-API-Key": "nope"})
    assert missing.status_code == 401 and wrong.status_code == 401
    assert missing.json()["error"]["code"] == "missing_key"
    assert wrong.json()["error"]["code"] == "unknown_key"
    for r in (missing, wrong):
        assert r.json()["error"]["trace_id"] == r.headers["X-Trace-Id"]
        assert "Retry-After" not in r.headers


def test_demo_mode_answers_a_request_without_a_key(client, tmp_path):
    r = client.post("/v1/ask", json=QUESTION)
    assert r.status_code == 200
    line = json.loads((tmp_path / "traces" / "api.jsonl").read_text().splitlines()[-1])
    assert line["key_name"] == "demo" and line["team"] == "data-platform"


def test_the_request_wrote_one_trace_line_with_the_key_name_not_the_key(
    client, tmp_path
):
    r = client.post("/v1/ask", json=QUESTION, headers=KEY)
    text = (tmp_path / "traces" / "api.jsonl").read_text()
    [line] = [json.loads(x) for x in text.splitlines()]
    assert line["trace_id"] == r.headers["X-Trace-Id"]
    assert (line["key_name"], line["endpoint"], line["team"]) == (
        "pay-ci",
        "/v1/ask",
        "payments",
    )
    assert line["stop"] == "answer" and line["session_id"] > 0
    assert "k-pay-0123456789" not in text


def test_a_refused_request_still_has_its_trace_line(tmp_path):
    with app_client(tmp_path) as (c, app):
        app.dependency_overrides[get_llm] = lambda: None
        r = c.post("/v1/ask", json=QUESTION, headers=KEY)
    assert r.status_code == 503
    [line] = [
        json.loads(x)
        for x in (tmp_path / "traces" / "api.jsonl").read_text().splitlines()
    ]
    assert (
        line["stop"] == "not_configured" and line["trace_id"] == r.headers["X-Trace-Id"]
    )


def test_the_model_is_replaced_through_dependency_overrides(client):
    r = client.post("/v1/ask", json=QUESTION, headers=KEY)
    assert r.json()["answer"] == "Use backups [S1]."


def test_an_unexpected_exception_is_500_internal_with_a_trace_id(tmp_path):
    with app_client(tmp_path) as (c, app):
        app.dependency_overrides[get_llm] = broken
        r = c.post("/v1/ask", json=QUESTION, headers=KEY)
    assert r.status_code == 500
    error = r.json()["error"]
    assert error["code"] == "internal" and error["trace_id"] == r.headers["X-Trace-Id"]
    assert "boom" not in error["message"]  # the cause is in the log, not in the body


def test_a_bug_after_the_admission_is_500_and_its_trace_line_says_error(tmp_path):
    with app_client(tmp_path) as (c, app):
        app.dependency_overrides[get_llm] = answering(search_turn(), turn("Hi [S1]."))
        res = app.state.resources
        res.index.chunks = None  # the sources lookup fails after the run: a bug
        r = c.post("/v1/ask", json=QUESTION, headers=KEY)
    assert r.status_code == 500
    [line] = [
        json.loads(x)
        for x in (tmp_path / "traces" / "api.jsonl").read_text().splitlines()
    ]
    assert line["stop"] == "error" and line["trace_id"] == r.headers["X-Trace-Id"]


def test_a_failed_model_call_is_an_answer_with_stop_error_until_step_36(tmp_path):
    with app_client(tmp_path) as (c, app):
        app.dependency_overrides[get_llm] = answering(RuntimeError("provider down"))
        r = c.post("/v1/ask", json=QUESTION, headers=KEY)
    assert r.status_code == 200 and r.json()["stop"] == "error"


def broken():
    raise RuntimeError("boom")


@pytest.mark.parametrize(
    ("raised", "status", "stop"),
    [
        (RuntimeError("a bug after the admission"), 500, "error"),
        (ApiError(429, "rate_limited", "slow down"), 429, "rate_limited"),
    ],
)
def test_whatever_fails_after_the_admission_the_trace_line_is_written(
    tmp_path, raised, status, stop
):  # review I1: code of steps 32 and 34 will run between the admission and handle_ask
    with app_client(tmp_path) as (c, app):

        @app.post("/v1/after-admission")
        async def after_admission(adm: AdmissionDep):
            raise raised

        r = c.post("/v1/after-admission", json=QUESTION, headers=KEY)
    assert r.status_code == status
    lines = (tmp_path / "traces" / "api.jsonl").read_text().splitlines()
    [line] = [json.loads(x) for x in lines]
    assert line["trace_id"] == r.headers["X-Trace-Id"] and line["stop"] == stop


# patch 40.3 (review of 07.12, S11c): the agent's partial answer ends with "Type: message" of the
# exception (kept for the CLI); the service's client gets the fact and the trace id, not the text
def test_a_failed_call_does_not_put_the_exception_text_in_the_answer(tmp_path, caplog):
    failure = RuntimeError("boom at /srv/app/secret.py line 12")
    with app_client(tmp_path) as (c, app):
        app.dependency_overrides[get_llm] = answering(failure)
        with caplog.at_level("WARNING", logger="src.api"):
            r = c.post("/v1/ask", json=QUESTION, headers=KEY)
    body = r.json()
    assert r.status_code == 200 and body["stop"] == "error"
    for piece in ("boom", "RuntimeError", "secret.py"):
        assert piece not in body["answer"]
    assert "the model call failed" in body["answer"]
    assert "the trace id names it in the service log" in body["answer"]
    logged = [x.getMessage() for x in caplog.records]
    assert any(
        r.headers["X-Trace-Id"] in x and "RuntimeError: boom at /srv/app/secret.py" in x
        for x in logged
    )


class Blocking(FakeLLM):
    """Waits forever inside the model call; records whether it was cancelled."""

    def __init__(self):
        super().__init__(turn("never"))
        self.cancelled = asyncio.Event()

    async def call(self, *args, **kwargs):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled.set()
            raise


async def test_a_question_whose_client_left_is_cancelled(tmp_path):  # P10
    server = FakeServer()
    res = resources(tmp_path, llm=object(), redis=FakeAsyncRedis(server=server))
    app = create_app(res.settings)
    app.state.resources = res  # the lifespan is not run: the resources are given
    model = Blocking()
    app.dependency_overrides[get_llm] = lambda: model
    call = ask_then_leave(app, QUESTION)
    try:
        await asyncio.wait_for(model.cancelled.wait(), 1.5)
        await asyncio.wait_for(call, 5)
        assert (res.slots.running, res.slots.waiting) == (0, 0)
        # the cancel after the run started settles the floor of patch 40.4: $0.001
        day = datetime.now(UTC).date().isoformat()
        spent = FakeRedis(server=server).get(f"aaa:budget:pay-ci:{day}")
        assert int(spent or 0) == 1_000
    finally:
        call.cancel()
        await asyncio.gather(call, return_exceptions=True)
        await res.teams.close()


class GoneRequest:
    """The part of a Request that `run_until_gone` reads: the client is gone."""

    def __init__(self):
        self.scope = {"trace_id": "t"}

    async def is_disconnected(self) -> bool:
        return True


async def test_the_run_gets_one_cancel_whatever_cancels_the_request():
    # a native cancel of the request while the run settles must not cancel the run a second time
    cancels = 0
    in_cleanup = asyncio.Event()
    finish_cleanup = asyncio.Event()

    async def work():
        nonlocal cancels
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancels += 1
            in_cleanup.set()
            try:
                await finish_cleanup.wait()  # a slow `release`
            except asyncio.CancelledError:
                cancels += 1  # a second cancel cut the cleanup
                raise
            raise

    caller = asyncio.create_task(run_until_gone(GoneRequest(), work()))
    await asyncio.wait_for(
        in_cleanup.wait(), 2
    )  # the disconnect path cancelled the run once
    caller.cancel()  # the request itself is cancelled, as uvicorn does on a late shutdown
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    finish_cleanup.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(caller, 2)
    assert cancels == 1
