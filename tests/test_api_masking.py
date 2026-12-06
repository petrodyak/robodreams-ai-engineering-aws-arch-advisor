"""Masks at the model input, in the trace, in the log and on the way out (spec §10 "PII", Task 34.2)."""

import json
import logging

from fakeredis import FakeAsyncRedis, FakeRedis, FakeServer

from src.agent.loop import CallRecord
from src.agent.tools import ToolOutcome
from src.agent.tracing import Tracer
from src.api.approvals import ApprovalStore
from src.api.deps import get_llm
from src.api.guardrails.pii import redact
from src.api.logs import install_redaction
from src.api.runs import admit, handle_ask
from tests.agent_fixtures import FakeLLM, turn
from tests.api_fixtures import DEMO, KEY, app_client, resources, search_turn
from tests.test_api_approvals import ARCH, read_arch, record_turn
from tests.test_api_stream import parse

PHONE = "+380671234567"
TAX_ID = "1234567899"  # checksum holds (tests/test_api_pii.py)
MAIL = "olena@example.com"
QUESTION = (
    f"My phone is {PHONE}, tax id {TAX_ID}, mail {MAIL}. How do I back up DynamoDB?"
)
RAW = (PHONE, TAX_ID, MAIL)


def _trace_text(tmp_path) -> str:
    return (tmp_path / "traces" / "api.jsonl").read_text()


def _ask(tmp_path, model, question=QUESTION, **fields):
    with app_client(tmp_path, **fields) as (c, app):
        app.dependency_overrides[get_llm] = lambda: model
        return c.post("/v1/ask", json={"question": question}, headers=KEY)


def test_the_model_the_trace_and_the_log_see_masks_only(tmp_path, caplog):
    model = FakeLLM(search_turn(), turn("Use backups [S1]."))
    with caplog.at_level(logging.DEBUG):
        r = _ask(tmp_path, model)
    assert r.status_code == 200
    sent = json.dumps(model.requests, default=str)
    for text in (sent, _trace_text(tmp_path), caplog.text):
        for value in RAW:
            assert value not in text
    for mask in ("<PHONE_1>", "<TAX_ID_1>", "<EMAIL_1>"):
        assert mask in sent and mask in _trace_text(tmp_path)


def test_a_log_line_with_personal_data_comes_out_masked(tmp_path, caplog):
    # the positive control for the log: a line that does hold a phone is masked
    with app_client(tmp_path), caplog.at_level(logging.WARNING):
        logging.getLogger("some.module").warning("call %s", PHONE)
        logging.getLogger("src.api").warning(f"mail {MAIL}")
    assert "<PHONE_1>" in caplog.text and PHONE not in caplog.text
    assert "<EMAIL_1>" in caplog.text and MAIL not in caplog.text


def test_shut_down_restores_the_record_factory(tmp_path):
    before = logging.getLogRecordFactory()
    with app_client(tmp_path):
        assert logging.getLogRecordFactory() is not before
    assert logging.getLogRecordFactory() is before


def test_a_record_keeps_numbers_and_the_shape_of_its_arguments(caplog):
    # uvicorn's access formatter unpacks record.args: they stay a tuple, an int stays an int
    restore = install_redaction(redact)
    try:
        with caplog.at_level(logging.INFO):
            logging.getLogger("uvicorn.access").info(
                '%s - "%s %s" %d', "127.0.0.1:5000", "POST", "/v1/ask", 200
            )
    finally:
        restore()
    record = caplog.records[-1]
    assert record.args == ("127.0.0.1:5000", "POST", "/v1/ask", 200)
    assert record.getMessage() == '127.0.0.1:5000 - "POST /v1/ask" 200'


def test_an_argument_that_is_not_a_string_is_masked_through_its_text(caplog):
    restore = install_redaction(redact)
    try:
        with caplog.at_level(logging.WARNING):
            logging.getLogger("x").warning("failed: %s", ValueError(f"bad {PHONE}"))
    finally:
        restore()
    assert PHONE not in caplog.text and "<PHONE_1>" in caplog.text


def test_the_answer_comes_back_with_the_clients_own_values(tmp_path):
    model = FakeLLM(search_turn(), turn("Call <PHONE_1> after the backup [S1]."))
    r = _ask(tmp_path, model)
    assert r.json()["answer"] == f"Call {PHONE} after the backup [S1]."
    line = json.loads(_trace_text(tmp_path).splitlines()[-1])
    assert line["answer"] == "Call <PHONE_1> after the backup [S1]."


class RecordingSink:
    def __init__(self):
        self.calls = []

    def __getattr__(self, method):
        return lambda *args: self.calls.append((method, args))


def _one_request(tracer: Tracer) -> None:
    with tracer.request(0, f"phone {PHONE}", {"team": "payments"}) as t:
        t.model_call(turn(f"call {PHONE}"))
        t.tool_call(
            CallRecord(
                step=1,
                name="search_corpus",
                input={"query": f"mail {MAIL}"},
                outcome=ToolOutcome(text=f"tax id {TAX_ID}", is_error=False),
                ms=3,
            )
        )
        t.line["answer"] = f"done, {PHONE}"


def test_both_exits_of_the_tracer_are_redacted(tmp_path):
    sink = RecordingSink()
    tracer = Tracer(tmp_path / "t.jsonl", langfuse=sink, redact=redact)
    _one_request(tracer)
    written = (tmp_path / "t.jsonl").read_text()
    sent = json.dumps(sink.calls, default=str)
    assert [m for m, _ in sink.calls] == ["start", "model_call", "tool_call", "end"]
    for text in (written, sent):
        for value in RAW:
            assert value not in text
        assert "<PHONE_1>" in text and "<EMAIL_1>" in text and "<TAX_ID_1>" in text


def test_a_tracer_without_redact_writes_as_in_hw3(tmp_path):
    sink = RecordingSink()
    tracer = Tracer(tmp_path / "t.jsonl", langfuse=sink)
    _one_request(tracer)
    written = (tmp_path / "t.jsonl").read_text()
    assert PHONE in written and MAIL in written and TAX_ID in written
    assert PHONE in json.dumps(sink.calls, default=str)


def test_two_clients_with_different_phones_share_one_entry_and_get_their_own_values(
    tmp_path,
):
    server = FakeServer()
    model = FakeLLM(search_turn(), turn("Back up, then call <PHONE_1> [S1]."))
    with app_client(tmp_path, redis=FakeAsyncRedis(server=server)) as (c, app):
        app.dependency_overrides[get_llm] = lambda: model
        first = c.post(
            "/v1/ask",
            json={"question": "Call +380671234567: how do I back up DynamoDB?"},
            headers=KEY,
        ).json()
        second = c.post(
            "/v1/ask",
            json={"question": "Call +380501234567: how do I back up DynamoDB?"},
            headers=KEY,
        ).json()
    assert first["cached"] is False and second["cached"] is True
    assert first["answer"] == "Back up, then call +380671234567 [S1]."
    assert second["answer"] == "Back up, then call +380501234567 [S1]."
    [key] = FakeRedis(server=server).keys("aaa:cache:*")
    stored = FakeRedis(server=server).get(key).decode()
    assert "<PHONE_1>" in stored and "+380" not in stored


class PiecesLLM(FakeLLM):
    """Sends the answer text in the pieces given, as a stream would."""

    def __init__(self, pieces, *turns):
        super().__init__(*turns)
        self.pieces = pieces

    async def call(self, *args, on_token=None, **kwargs):
        item = await super().call(*args, **kwargs)
        if item.text and on_token is not None:
            for piece in self.pieces:
                on_token(piece)
        return item


def test_the_stream_never_sends_half_a_mask(tmp_path):
    pieces = ["Call <PHO", "NE_1> after the ", "backup [S1]."]
    model = PiecesLLM(
        pieces, search_turn(), turn("Call <PHONE_1> after the backup [S1].")
    )
    with app_client(tmp_path) as (c, app):
        app.dependency_overrides[get_llm] = lambda: model
        r = c.post("/v1/ask/stream", json={"question": QUESTION}, headers=KEY)
    events = parse(r.text)
    tokens = [e.data["text"] for e in events if e.event == "token"]
    assert "".join(tokens) == f"Call {PHONE} after the backup [S1]."
    assert not any("<PHO" in t or "NE_1>" in t for t in tokens)
    assert events[-1].event == "done"
    assert events[-1].data["answer"] == f"Call {PHONE} after the backup [S1]."


def test_the_stream_sends_a_held_tail_before_done(tmp_path):
    # the answer ends with something that looks like the start of a mask
    pieces = ["Back up [S1]. <AB"]
    model = PiecesLLM(pieces, search_turn(), turn("Back up [S1]. <AB"))
    with app_client(tmp_path) as (c, app):
        app.dependency_overrides[get_llm] = lambda: model
        r = c.post("/v1/ask/stream", json={"question": QUESTION}, headers=KEY)
    events = parse(r.text)
    tokens = [e.data["text"] for e in events if e.event == "token"]
    assert "".join(tokens) == "Back up [S1]. <AB"
    assert events[-1].event == "done"


async def test_a_proposal_is_stored_masked_and_returned_unmasked(tmp_path):
    res = resources(tmp_path)
    question = f"Review {ARCH}; the owner is {MAIL}."
    adm = await admit(question, DEMO, res=res, endpoint="/v1/ask")
    llm = FakeLLM(
        read_arch(),
        search_turn(),
        record_turn(summary="No backup plan; tell <EMAIL_1>."),
        turn("Proposed."),
    )
    response = await handle_ask(adm, res=res, llm=llm)
    assert response.pending_approvals[0].summary == f"No backup plan; tell {MAIL}."
    await res.teams.close()
    var = res.settings.api.var_dir
    [stored] = ApprovalStore(var / "data-platform.approvals.db").pending()
    assert stored.summary == "No backup plan; tell <EMAIL_1>."


def test_the_service_tracer_redacts(tmp_path):
    # the fixture builds the tracer as build_resources does
    assert resources(tmp_path).tracer.redact is redact
