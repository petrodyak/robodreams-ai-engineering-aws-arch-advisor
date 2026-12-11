"""`POST /v1/ask/stream`: the SSE events of spec §3 (Task 31.5)."""

import asyncio
import json
from dataclasses import dataclass

import pytest

from src.agent.recording import NOTHING
from src.api.deps import get_llm
from src.api.main import create_app
from src.api.runs import RunSlots
from src.api.schemas import AskResponse
from tests.agent_fixtures import FakeLLM, turn
from tests.api_fixtures import KEY, app_client, resources, search_turn

QUESTION = {"question": "How do I back up DynamoDB?"}


@dataclass
class Event:
    event: str
    data: dict


def parse(text: str) -> list[Event]:
    events = []
    for block in text.strip().split("\n\n"):
        fields = dict(
            line.split(": ", 1)
            for line in block.splitlines()
            if line and not line.startswith(":")  # a keep-alive comment
        )
        if fields:
            events.append(
                Event(fields.get("event", "message"), json.loads(fields["data"]))
            )
    return events


def sse(client, body=QUESTION, headers=KEY):
    r = client.post("/v1/ask/stream", json=body, headers=headers)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    return r, parse(r.text)


@pytest.fixture
def make_client(tmp_path):
    def make(*turns):
        cm = app_client(tmp_path)
        client, app = cm.__enter__()
        app.dependency_overrides[get_llm] = lambda: FakeLLM(*turns)
        opened.append(cm)
        return client

    opened = []
    yield make
    for cm in opened:
        cm.__exit__(None, None, None)


def test_the_stream_sends_step_token_done_in_order(make_client):
    client = make_client(search_turn(), turn("Use backups [S1]."))
    _r, events = sse(client)
    assert [e.event for e in events] == ["step", "token", "done"]
    assert events[0].data == {"tool": "search_corpus"}
    assert events[1].data == {"text": "Use backups [S1]."}
    assert events[-1].data["answer"] == "Use backups [S1]."


def test_done_carries_the_same_fields_as_ask(make_client):
    client = make_client(search_turn(), turn("Use backups [S1]."))
    r, events = sse(client)
    done = events[-1].data
    assert set(done) == set(AskResponse.model_fields)
    assert done["trace_id"] == r.headers["X-Trace-Id"]
    assert [s["label"] for s in done["sources"]] == ["S1"]


def test_text_before_a_tool_call_is_voided_by_retry(make_client):
    first = turn(
        "Let me look.",
        tool_uses=[
            (
                "search_corpus",
                {"query": "back up", "doc_types": None, "published_from": None},
            )
        ],
    )
    client = make_client(first, turn("Use backups [S1]."))
    _r, events = sse(client)
    assert [e.event for e in events] == ["token", "retry", "step", "token", "done"]
    assert events[1].data["reason"]


def test_a_failure_after_the_start_is_an_error_event_not_a_broken_stream(tmp_path):
    # no run slot frees in time: the refusal comes after the status line went out
    with app_client(tmp_path, slots=RunSlots(0, 0.01)) as (client, _app):
        _r, events = sse(client)
    assert [e.event for e in events] == ["error"]
    assert events[0].data == {
        "code": "busy",
        "message": events[0].data["message"],
        "retry_after": 1,
    }


def test_no_model_key_is_503_before_any_event(tmp_path):  # review M3, spec §3
    with app_client(tmp_path, llm=None) as (client, _app):
        r = client.post("/v1/ask/stream", json=QUESTION, headers=KEY)
    assert r.status_code == 503 and r.json()["error"]["code"] == "not_configured"
    assert "Retry-After" not in r.headers
    [line] = (tmp_path / "traces" / "api.jsonl").read_text().splitlines()
    assert json.loads(line)["stop"] == "not_configured"


def test_the_trace_line_is_written_when_the_stream_ends_not_before(
    make_client, tmp_path
):
    client = make_client(search_turn(), turn("Use backups [S1]."))
    sse(client)
    [line] = (tmp_path / "traces" / "api.jsonl").read_text().splitlines()
    line = json.loads(line)
    assert line["stop"] == "answer" and len(line["model_calls"]) == 2


def test_a_bug_inside_the_run_is_an_error_event_internal(tmp_path):
    with app_client(tmp_path) as (client, app):
        app.dependency_overrides[get_llm] = lambda: FakeLLM(
            search_turn(), turn("Hi [S1].")
        )
        app.state.resources.index.chunks = None  # the sources lookup fails: a bug
        _r, events = sse(client)
    assert events[-1].event == "error" and events[-1].data["code"] == "internal"


def test_a_refused_key_is_401_before_any_event(tmp_path):
    with app_client(tmp_path, demo=False) as (client, _app):
        r = client.post("/v1/ask/stream", json=QUESTION)
    assert r.status_code == 401 and r.json()["error"]["code"] == "missing_key"


def test_a_body_that_does_not_fit_is_422_before_any_event(make_client):
    client = make_client(turn("Hello."))
    r = client.post("/v1/ask/stream", json={"question": ""}, headers=KEY)
    assert r.status_code == 422


# the raw ASGI request of a client that reads the first event and leaves
SCOPE = {
    "type": "http",
    "asgi": {"version": "3.0"},
    "http_version": "1.1",
    "method": "POST",
    "scheme": "http",
    "path": "/v1/ask/stream",
    "raw_path": b"/v1/ask/stream",
    "query_string": b"",
    "root_path": "",
    "headers": [
        # every HTTP/1.1 request has a Host (patch 40.3: the host check)
        (b"host", b"testserver"),
        (b"content-type", b"application/json"),
        (b"x-api-key", b"k-pay-0123456789"),
    ],
    "client": ("test", 1),
    "server": ("test", 80),
}


class Hanging(FakeLLM):
    """Sends one piece of text, then waits forever; records whether it was cancelled."""

    def __init__(self):
        super().__init__(turn("never"))
        self.cancelled = False

    async def call(self, *args, on_token=None, **kwargs):
        if on_token is not None:
            on_token("The architecture")
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


async def test_a_client_that_leaves_cancels_the_run(tmp_path):  # Review Focus 1
    res = resources(tmp_path, llm=object())
    app = create_app(res.settings)
    app.state.resources = res  # the lifespan is not run: the resources are given
    model = Hanging()
    app.dependency_overrides[get_llm] = lambda: model

    body = json.dumps(QUESTION).encode()
    gone = asyncio.Event()
    sent = False
    chunks: list[bytes] = []

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.body" and message.get("body"):
            chunks.append(message["body"])
            gone.set()  # the client reads one event and closes the connection

    await asyncio.wait_for(app(SCOPE, receive, send), 5)
    await res.teams.close()

    assert b"event: token" in chunks[0]
    assert model.cancelled
    assert (res.slots.running, res.slots.waiting) == (0, 0)
    lines = (tmp_path / "traces" / "api.jsonl").read_text().splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["stop"] == "error"


class SlowToStop(Hanging):
    """Needs a moment to stop: the model call's connection is closed on cancellation."""

    def __init__(self):
        super().__init__()
        self.stopped = False

    async def call(self, *args, **kwargs):
        try:
            await super().call(*args, **kwargs)
        except asyncio.CancelledError:
            await asyncio.sleep(0.05)
            self.stopped = True
            raise


async def test_the_stream_waits_for_the_run_to_stop_when_the_client_leaves(tmp_path):
    # review M2: the wait in the stream's finally is not itself cancelled
    res = resources(tmp_path, llm=object())
    app = create_app(res.settings)
    app.state.resources = res
    model = SlowToStop()
    app.dependency_overrides[get_llm] = lambda: model
    body = json.dumps(QUESTION).encode()
    gone = asyncio.Event()
    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.body" and message.get("body"):
            gone.set()

    await asyncio.wait_for(app(SCOPE, receive, send), 5)
    assert model.stopped  # the run had stopped when the request ended
    await res.teams.close()


def test_the_stream_ends_with_the_report_of_a_request_to_record(make_client):
    # review of patch 34.1, finding 8: the code's report is a token of its own and is in `done`
    client = make_client(turn("I can record it if you ask."))
    question = {"question": "Record the backup finding for lakehouse-iceberg."}
    _r, events = sse(client, question)
    assert [e.event for e in events] == ["token", "token", "done"]
    assert events[1].data == {"text": f"\n\n{NOTHING}"}
    assert events[-1].data["answer"] == f"I can record it if you ask.\n\n{NOTHING}"
