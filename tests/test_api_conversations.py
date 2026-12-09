"""A conversation over the API: `new_conversation` starts one, `conversation_id` continues it
(step 41, design `2026-12-08-hw4-conversation-design.md` §5.1, §5.4, §5.5; spec D48).

The model is one `Scripted` fake shared by the requests of a test, so a test reads what a follow-up
sent to the model. The MCP server is the fake of `tests/agent_fixtures.py`: `get_architecture`
returns LAKEHOUSE (or what a test puts in `Changing.data`) for every id but `payments-core`.
"""

import asyncio
import dataclasses
import json
import re
import sqlite3
from datetime import UTC, datetime

import anthropic
import httpx
import pytest
from fakeredis import FakeServer

from src.agent.store import Store
from src.api.approvals import registry_busy
from src.api.conversations import Conversation, Taken, new_token, verified
from src.api.deps import get_llm
from src.api.errors import ApiError
from src.api.limits import TOTAL, _budget_key
from src.api.main import create_app
from src.api.runs import FAILED_CALL, TeamRuntime, Teams, admit, handle_ask
from src.api.seed import rebuild_sandbox
from tests.agent_fixtures import LAKEHOUSE, FakeLLM, FakeMcpClient, turn
from tests.api_fixtures import (
    KEY,
    PAY,
    app_client,
    ask_then_leave,
    fake_mcp,
    resources,
    search_turn,
    settings,
)

QUESTION = {"question": "How do I back up DynamoDB?"}
QUESTION_TEXT = QUESTION["question"]
REQUEST = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
DEMO_KEY = {"X-API-Key": "k-demo-0123456789"}
ARCH = "lakehouse-iceberg"
ANSWER = [search_turn(), turn("Use backups [S1].")]
READ_AND_ANSWER = [
    turn(tool_uses=[("get_architecture", {"architecture_id": ARCH})]),
    search_turn(),
    turn("Reviewed [S1]."),
]
RECORD = [
    turn(
        tool_uses=[
            (
                "record_finding",
                {
                    "architecture_id": ARCH,
                    "best_practice": "REL09-BP01",
                    "severity": "high",
                    "summary": "No backup plan.",
                    "source": "S1",
                },
            )
        ]
    ),
    turn("Proposed [S1]."),
]


class Scripted(FakeLLM):
    """One script of turns per request (the last script repeats); records every call.

    A call is the first of a request when no tool result follows the request's question, the last
    message whose content is a string.
    """

    def __init__(self, *scripts: list):
        super().__init__(turn("unused"))
        self.scripts = [list(s) for s in scripts]
        self.request = -1

    @property
    def calls(self) -> list[dict]:
        return self.requests

    async def call(self, system, tools, messages, **kwargs):
        question = max(
            i
            for i, m in enumerate(messages)
            if m["role"] == "user" and isinstance(m["content"], str)
        )
        step = (len(messages) - 1 - question) // 2
        if step == 0:
            self.request += 1
        script = self.scripts[min(self.request, len(self.scripts) - 1)]
        self.turns = [script[min(step, len(script) - 1)]]
        return await super().call(system, tools, messages, **kwargs)


class Changing(FakeMcpClient):
    """The fake registry whose architecture a test may change between two requests."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.data = LAKEHOUSE

    async def call_tool(self, name, arguments=None, read_timeout_seconds=None):
        result = await super().call_tool(name, arguments, read_timeout_seconds)
        if name == "get_architecture" and not result.is_error:
            result.structured_content = self.data
        return result


def text_of(messages: list[dict]) -> str:
    return json.dumps(messages, ensure_ascii=False)


def trace_text(tmp_path) -> str:
    return (tmp_path / "traces" / "api.jsonl").read_text()


def ask(client, question: str = QUESTION["question"], headers=KEY, **fields) -> dict:
    r = client.post("/v1/ask", json={"question": question, **fields}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def code_of(r) -> tuple[int, str]:
    return r.status_code, r.json()["error"]["code"]


@pytest.fixture
def llm():
    return Scripted(ANSWER)


@pytest.fixture
def client(tmp_path, llm):
    with app_client(tmp_path) as (c, app):
        app.dependency_overrides[get_llm] = lambda: llm
        yield c


# what a client sends and gets (design §5.1) ------------------------------------------------------


def test_a_request_without_a_conversation_is_unchanged(client, tmp_path):
    body = client.post("/v1/ask", json=QUESTION, headers=KEY).json()
    assert body["conversation_id"] is None
    assert body["answer"] == "Use backups [S1]."
    store = Store(tmp_path / "var" / "api" / "payments.db")
    rows = store._conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0]
    store.close()
    assert rows == 0


def test_a_first_turn_returns_a_token(client):
    body = ask(client, new_conversation=True)
    assert re.fullmatch(r"[A-Za-z0-9_-]{16}", body["conversation_id"])


def test_new_token_is_16_url_safe_characters_and_random():
    tokens = {new_token() for _ in range(50)}
    assert len(tokens) == 50
    assert all(re.fullmatch(r"[A-Za-z0-9_-]{16}", t) for t in tokens)


def test_a_follow_up_sees_the_first_turn_and_keeps_the_token(client, llm):
    token = ask(client, "How do I back up DynamoDB?", new_conversation=True)[
        "conversation_id"
    ]
    body = ask(client, "And how often?", conversation_id=token)
    assert body["conversation_id"] == token
    assert "How do I back up DynamoDB?" in text_of(llm.calls[-1]["messages"])
    assert "Use backups [S1]." in text_of(llm.calls[-1]["messages"])


def test_a_follow_up_runs_in_the_session_of_the_first_turn(client, tmp_path):
    token = ask(client, new_conversation=True)["conversation_id"]
    ask(client, "And how often?", conversation_id=token)
    lines = [json.loads(x) for x in trace_text(tmp_path).splitlines()]
    assert lines[0]["session_id"] == lines[1]["session_id"] > 0
    store = Store(tmp_path / "var" / "api" / "payments.db")
    sid = store.conversation_session(token)
    assert sid == lines[0]["session_id"] and store.exchanges(sid) == 2
    store.close()


def test_both_fields_are_a_422(client):
    r = client.post(
        "/v1/ask",
        json={**QUESTION, "new_conversation": True, "conversation_id": "A" * 16},
        headers=KEY,
    )
    assert r.status_code == 422


@pytest.mark.parametrize("bad", ["short", "x" * 17, "bad token here!!", 5])
def test_a_token_of_another_form_is_a_422(client, bad):
    r = client.post("/v1/ask", json={**QUESTION, "conversation_id": bad}, headers=KEY)
    assert r.status_code == 422


def test_new_conversation_must_be_a_boolean(client):
    r = client.post(
        "/v1/ask", json={**QUESTION, "new_conversation": "yes"}, headers=KEY
    )
    assert r.status_code == 422


def test_an_unknown_token_is_a_404(client):
    r = client.post(
        "/v1/ask", json={**QUESTION, "conversation_id": "A" * 16}, headers=KEY
    )
    assert code_of(r) == (404, "conversation_not_found")


def test_another_teams_token_is_the_same_404(client):  # Review Focus 5
    token = ask(client, new_conversation=True)["conversation_id"]  # payments
    other = client.post(
        "/v1/ask", json={**QUESTION, "conversation_id": token}, headers=DEMO_KEY
    )
    unknown = client.post(
        "/v1/ask", json={**QUESTION, "conversation_id": "A" * 16}, headers=DEMO_KEY
    )
    assert code_of(other) == code_of(unknown) == (404, "conversation_not_found")
    assert other.json()["error"]["message"] == unknown.json()["error"]["message"]


def test_a_token_after_the_database_was_rebuilt_is_a_404(tmp_path, llm):
    # Review Focus 1: the sandbox team's files are renamed at every start (D47)
    with app_client(tmp_path) as (c, app):
        app.dependency_overrides[get_llm] = lambda: llm
        token = ask(c, headers=DEMO_KEY, new_conversation=True)["conversation_id"]
    rebuild_sandbox("data-platform", tmp_path / "var" / "api")
    with app_client(tmp_path) as (c, app):
        app.dependency_overrides[get_llm] = lambda: llm
        r = c.post(
            "/v1/ask", json={**QUESTION, "conversation_id": token}, headers=DEMO_KEY
        )
    assert code_of(r) == (404, "conversation_not_found")


def test_a_purged_conversation_is_a_404_not_a_500(client, tmp_path):
    # the session purges sessions older than 30 days before it resumes: the admission does it
    # first, so an expired token is unknown, never an IntegrityError
    token = ask(client, new_conversation=True)["conversation_id"]
    store = Store(tmp_path / "var" / "api" / "payments.db")
    with store._conn:
        store._conn.execute("UPDATE sessions SET started_at = '2000-01-01T00:00:00'")
    store.close()
    r = client.post("/v1/ask", json={**QUESTION, "conversation_id": token}, headers=KEY)
    assert code_of(r) == (404, "conversation_not_found")


def test_the_turn_cap_is_a_409(client):
    res = client.app.state.resources
    res.settings = dataclasses.replace(
        res.settings,
        api=res.settings.api.model_copy(update={"max_conversation_turns": 2}),
    )
    token = ask(client, new_conversation=True)["conversation_id"]
    ask(client, "And how often?", conversation_id=token)
    r = client.post("/v1/ask", json={**QUESTION, "conversation_id": token}, headers=KEY)
    assert code_of(r) == (409, "conversation_full")


def test_the_refusals_are_statuses_on_the_stream_too(client):
    r = client.post(
        "/v1/ask/stream", json={**QUESTION, "conversation_id": "A" * 16}, headers=KEY
    )
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "conversation_not_found"


def test_the_done_event_carries_the_token(client):
    token = ask(client, new_conversation=True)["conversation_id"]
    r = client.post(
        "/v1/ask/stream",
        json={"question": "And how often?", "conversation_id": token},
        headers=KEY,
    )
    assert r.status_code == 200
    done = [b for b in r.text.strip().split("\n\n") if "event: done" in b][-1]
    data = json.loads(done.split("data: ", 1)[1])
    assert data["conversation_id"] == token


def test_the_done_event_of_a_first_turn_carries_a_new_token(client):
    r = client.post(
        "/v1/ask/stream", json={**QUESTION, "new_conversation": True}, headers=KEY
    )
    done = [b for b in r.text.strip().split("\n\n") if "event: done" in b][-1]
    data = json.loads(done.split("data: ", 1)[1])
    assert re.fullmatch(r"[A-Za-z0-9_-]{16}", data["conversation_id"])


# no cache for a follow-up (design §5.4) ----------------------------------------------------------


def test_a_follow_up_is_never_answered_from_the_cache_nor_written_to_it(client, llm):
    token = ask(client, new_conversation=True)[
        "conversation_id"
    ]  # its answer is cached
    first = ask(client, conversation_id=token)  # the same text as the cached question
    second = ask(client, "And how often?", conversation_id=token)
    assert first["cached"] is False and second["cached"] is False
    # the follow-up's text without a conversation was never stored by the follow-up
    plain = ask(client, "And how often?")
    assert plain["cached"] is False and plain["conversation_id"] is None
    assert len(llm.calls) == 8  # four runs of two calls each


def test_a_follow_up_in_an_outage_is_a_503_without_a_stored_answer(tmp_path):
    # the first turn's answer is in the cache; the same text as a follow-up has no stored answer
    down = anthropic.APIConnectionError(request=REQUEST)
    llm = Scripted(ANSWER, [down])
    with app_client(tmp_path) as (c, app):
        app.dependency_overrides[get_llm] = lambda: llm
        token = ask(c, new_conversation=True)["conversation_id"]
        r = c.post("/v1/ask", json={**QUESTION, "conversation_id": token}, headers=KEY)
        plain = c.post("/v1/ask", json=QUESTION, headers=KEY)
    assert code_of(r) == (503, "provider_unavailable")
    # the control: the text has a stored answer, which a request without a conversation gets
    assert plain.status_code == 200 and plain.json()["cached"] is True
    assert plain.json()["conversation_id"] is None


# a first turn answered from the cache (design §5.3, §5.4) ----------------------------------------


def payments_store(tmp_path) -> Store:
    return Store(tmp_path / "var" / "api" / "payments.db")


def count(store: Store, table: str) -> int:
    return store._conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def test_a_first_turn_can_be_a_cache_hit_and_still_starts_a_conversation(client, llm):
    ask(client, QUESTION_TEXT)  # fills the cache, no conversation
    body = ask(client, QUESTION_TEXT, new_conversation=True)
    assert body["cached"] is True and body["conversation_id"]
    calls = len(llm.calls)
    follow = ask(
        client, "Which source says so?", conversation_id=body["conversation_id"]
    )
    assert len(llm.calls) > calls and follow["cached"] is False
    assert "Use backups [S1]." in text_of(llm.calls[-1]["messages"])


def test_a_follow_up_after_a_hit_continues_the_cached_labels(client, llm, tmp_path):
    # the first search labels S1..S5; a search for compaction finds one more chunk
    llm.scripts = [
        ANSWER,
        [
            search_turn("Iceberg compaction small files"),
            turn("Compact the files [S6] and back them up [S1]."),
        ],
    ]
    first = ask(client, QUESTION_TEXT)
    hit = ask(client, QUESTION_TEXT, new_conversation=True)
    store = payments_store(tmp_path)
    sid = store.conversation_session(hit["conversation_id"])
    cached = store.label_map(sid)
    store.close()
    assert len(cached) == 5 and cached["S1"] == "wa-reliability#0000"
    follow = ask(client, "And compaction?", conversation_id=hit["conversation_id"])
    store = payments_store(tmp_path)
    labels = store.label_map(sid)
    store.close()
    # the new chunk is labelled after the highest cached label; the cached ones are kept
    assert labels == {**cached, "S6": "pg-iceberg#0000"}
    titles = {s["label"]: s["title"] for s in follow["sources"]}
    assert titles["S1"] == first["sources"][0]["title"] == "wa-reliability title"
    assert titles["S6"] == "pg-iceberg title"


def test_a_hit_leaves_the_exchange_a_run_would_have_left(client, tmp_path):
    ask(client, "Mail ann@example.com about backups")
    hit = ask(client, "Mail ann@example.com about backups", new_conversation=True)
    ran = json.loads(trace_text(tmp_path).splitlines()[0])["session_id"]
    store = payments_store(tmp_path)
    run = store.history(ran)
    seeded = store.history(store.conversation_session(hit["conversation_id"]))
    store.close()
    # the masked question, the cached answer, the meta keys of a run (this request's trace id)
    assert [(m.role, m.text) for m in seeded] == [(m.role, m.text) for m in run]
    assert seeded[0].text == "Mail <EMAIL_1> about backups"
    assert seeded[1].meta.keys() == run[1].meta.keys()
    assert seeded[1].meta["trace_id"] == hit["trace_id"] != run[1].meta["trace_id"]
    assert seeded[1].meta["stop"] == "answer" and seeded[1].meta["partial"] is False
    assert seeded[1].meta["rejected"] == seeded[1].meta["recorded"] == []


def test_a_cached_answer_with_a_mask_is_seeded_masked(client, llm, tmp_path):
    # ADR-0019: the client gets its own address back, the store keeps only the mask
    llm.scripts = [[search_turn(), turn("Mail <EMAIL_1> about backups [S1].")]]
    question = "Mail ann@example.com about backups"
    ask(client, question)
    hit = ask(client, question, new_conversation=True)
    assert hit["cached"] is True
    assert hit["answer"] == "Mail ann@example.com about backups [S1]."
    store = payments_store(tmp_path)
    seeded = store.history(store.conversation_session(hit["conversation_id"]))
    store.close()
    assert seeded[1].text == "Mail <EMAIL_1> about backups [S1]."
    assert all("example.com" not in m.text for m in seeded)


def test_a_failed_seed_still_serves_the_hit_without_a_conversation(
    client, tmp_path, monkeypatch, caplog
):  # the cache fails open (spec §8)
    ask(client, QUESTION_TEXT)

    def broken(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr("src.api.conversations.seed", broken)
    with caplog.at_level("WARNING"):
        body = ask(client, QUESTION_TEXT, new_conversation=True)
    assert body["cached"] is True and body["conversation_id"] is None
    assert body["answer"] == "Use backups [S1]."
    [line] = [
        r.getMessage() for r in caplog.records if "conversation" in r.getMessage()
    ]
    assert "OperationalError" in line and "DynamoDB" not in line
    store = payments_store(tmp_path)
    assert count(store, "conversations") == 0
    store.close()


def test_a_streamed_first_turn_that_is_a_hit_carries_a_token(client):
    ask(client, QUESTION_TEXT)
    r = client.post(
        "/v1/ask/stream", json={**QUESTION, "new_conversation": True}, headers=KEY
    )
    assert r.status_code == 200
    done = [b for b in r.text.strip().split("\n\n") if "event: done" in b][-1]
    data = json.loads(done.split("data: ", 1)[1])
    assert data["cached"] is True
    assert re.fullmatch(r"[A-Za-z0-9_-]{16}", data["conversation_id"])


def test_two_conversations_from_one_hit_do_not_share_a_session(client, tmp_path):
    ask(client, QUESTION_TEXT)
    one = ask(client, QUESTION_TEXT, new_conversation=True)
    two = ask(client, QUESTION_TEXT, new_conversation=True)
    assert one["cached"] is True and two["cached"] is True
    assert one["conversation_id"] != two["conversation_id"]
    store = payments_store(tmp_path)
    sessions = {
        store.conversation_session(one["conversation_id"]),
        store.conversation_session(two["conversation_id"]),
    }
    assert len(sessions) == 2
    assert all(store.exchanges(s) == 1 for s in sessions)
    assert all(len(store.label_map(s)) == 5 for s in sessions)
    store.close()


def test_a_follow_up_after_a_hit_records_without_a_second_read(tmp_path):  # scope B
    # the cached run read the architecture: the seeded session holds the read, verified again
    llm = Scripted(READ_AND_ANSWER, RECORD)
    with registry_client(tmp_path, Changing()) as (c, app):
        app.dependency_overrides[get_llm] = lambda: llm
        ask(c, f"Review {ARCH}.")
        hit = ask(c, f"Review {ARCH}.", new_conversation=True)
        assert hit["cached"] is True
        body = ask(
            c, "Record REL09-BP01 as high", conversation_id=hit["conversation_id"]
        )
    assert [a["best_practice"] for a in body["pending_approvals"]] == ["REL09-BP01"]


def test_a_follow_up_is_never_a_hit_and_never_stored(client, llm):
    one = ask(client, QUESTION_TEXT, new_conversation=True)["conversation_id"]
    two = ask(client, QUESTION_TEXT, new_conversation=True)["conversation_id"]  # a hit
    calls = len(llm.calls)
    first = ask(client, "And how often?", conversation_id=one)
    second = ask(client, "And how often?", conversation_id=two)
    assert first["cached"] is False and second["cached"] is False
    assert len(llm.calls) == calls + 4  # two model runs of two calls each
    plain = ask(client, "And how often?")
    assert plain["cached"] is False and plain["conversation_id"] is None


def test_the_same_question_twice_without_a_conversation_is_still_a_hit(
    client, tmp_path
):  # the pitch, step 2
    first = ask(client, QUESTION_TEXT)
    store = payments_store(tmp_path)
    sessions = count(store, "sessions")
    store.close()
    second = ask(client, QUESTION_TEXT)
    assert first["cached"] is False and second["cached"] is True
    assert first["conversation_id"] is None and second["conversation_id"] is None
    assert second["answer"] == first["answer"] and second["sources"] == first["sources"]
    store = payments_store(tmp_path)
    # a hit without a conversation opens no session and binds no token
    assert count(store, "sessions") == sessions and count(store, "conversations") == 0
    store.close()


def test_a_degraded_first_turn_starts_no_conversation(tmp_path):  # ruling 2, spec §12
    from tests.test_api_failover import AttemptingLLM, _answered_once, _app

    server = FakeServer()
    _answered_once(tmp_path, server)
    # under FAULTS the admission serves no hit: the run meets the outage, the fallback answers
    cm, c, _ = _app(tmp_path, server, AttemptingLLM(turn("never")), faults="503:model")
    r = c.post("/v1/ask", json={**QUESTION, "new_conversation": True}, headers=KEY)
    cm.__exit__(None, None, None)
    body = r.json()
    assert r.status_code == 200 and (body["cached"], body["degraded"]) == (True, True)
    assert body["conversation_id"] is None
    store = payments_store(tmp_path)
    assert count(store, "conversations") == 0
    store.close()


def test_a_follow_up_in_an_outage_is_a_503(tmp_path):
    # a conversation started from a hit; its follow-up of the cached text has no stored answer
    down = anthropic.APIConnectionError(request=REQUEST)
    llm = Scripted(ANSWER, [down])
    with app_client(tmp_path) as (c, app):
        app.dependency_overrides[get_llm] = lambda: llm
        ask(c, QUESTION_TEXT)
        token = ask(c, QUESTION_TEXT, new_conversation=True)["conversation_id"]
        r = c.post("/v1/ask", json={**QUESTION, "conversation_id": token}, headers=KEY)
    assert code_of(r) == (503, "provider_unavailable")


def test_seed_writes_the_exchange_the_labels_and_the_reads():
    from src.api.conversations import seed  # Task 6

    store = Store(":memory:")
    meta = {"stop": "answer", "trace_id": "t1", "partial": False}
    sid = seed(
        store,
        "payments",
        question="Q?",
        answer="A [S1].",
        meta=meta,
        labels={"S1": "c1", "S2": "c2"},
        architectures={"b-two": "h2", "a-one": "h1"},
    )
    assert [(m.role, m.text) for m in store.history(sid)] == [
        ("user", "Q?"),
        ("assistant", "A [S1]."),
    ]
    assert store.history(sid)[1].meta == meta
    assert store.label_map(sid) == {"S1": "c1", "S2": "c2"}
    assert list(store.architectures(sid).items()) == [("b-two", "h2"), ("a-one", "h1")]
    empty = {"meta": {}, "labels": {}, "architectures": {}}
    assert seed(store, "payments", question="Q?", answer="A", **empty) != sid
    store.close()


# the masks of a follow-up (design §5.4, Review Focus 4) ------------------------------------------


def test_a_follow_up_numbers_its_masks_after_the_history(client, llm, tmp_path):
    token = ask(client, "Mail ann@example.com about backups", new_conversation=True)[
        "conversation_id"
    ]
    body = ask(client, "And bob@example.com?", conversation_id=token)
    sent = text_of(llm.calls[-1]["messages"])
    assert "<EMAIL_1>" in sent and "<EMAIL_2>" in sent and "example.com" not in sent
    assert body["conversation_id"] == token
    # the trace keeps the question as the model got it
    last = json.loads(trace_text(tmp_path).splitlines()[-1])
    assert last["question"] == "And <EMAIL_2>?"


def test_a_follow_up_gives_the_client_its_own_value_back(tmp_path):
    llm = Scripted(ANSWER, [search_turn(), turn("Mail <EMAIL_2> about it [S1].")])
    with app_client(tmp_path) as (c, app):
        app.dependency_overrides[get_llm] = lambda: llm
        token = ask(c, "Mail ann@example.com about backups", new_conversation=True)[
            "conversation_id"
        ]
        body = ask(c, "And bob@example.com?", conversation_id=token)
    assert body["answer"] == "Mail bob@example.com about it [S1]."


def test_a_follow_up_without_new_masks_keeps_the_first_masking(client, llm, tmp_path):
    token = ask(client, "Mail ann@example.com about backups", new_conversation=True)[
        "conversation_id"
    ]
    ask(client, "And how often?", conversation_id=token)
    last = json.loads(trace_text(tmp_path).splitlines()[-1])
    assert last["question"] == "And how often?"


# the architectures of a conversation (design §5.4, scope B, Review Focus 3) ----------------------


def registry_client(tmp_path, mcp_client):
    teams = Teams(settings(tmp_path), mcp_factory=lambda t: fake_mcp(t, mcp_client))
    return app_client(tmp_path, teams=teams)


def test_a_follow_up_records_without_a_second_read(tmp_path):  # scope B
    llm = Scripted(READ_AND_ANSWER, RECORD)
    with registry_client(tmp_path, Changing()) as (c, app):
        app.dependency_overrides[get_llm] = lambda: llm
        token = ask(c, f"Review {ARCH}.", new_conversation=True)["conversation_id"]
        body = ask(c, "Record REL09-BP01 as high", conversation_id=token)
    assert [a["best_practice"] for a in body["pending_approvals"]] == ["REL09-BP01"]
    # turn 2 called the model without get_architecture
    names = [
        b["name"]
        for m in llm.calls[-1]["messages"]
        if isinstance(m["content"], list)
        for b in m["content"]
        if b.get("type") == "tool_use"
    ]
    assert names == ["record_finding"]


def test_a_changed_architecture_must_be_read_again(tmp_path):  # Review Focus 3
    registry = Changing()
    llm = Scripted(READ_AND_ANSWER, RECORD)
    with registry_client(tmp_path, registry) as (c, app):
        app.dependency_overrides[get_llm] = lambda: llm
        token = ask(c, f"Review {ARCH}.", new_conversation=True)["conversation_id"]
        registry.data = {**LAKEHOUSE, "description": "Edited after the first turn."}
        body = ask(c, "Record REL09-BP01 as high", conversation_id=token)
    assert body["pending_approvals"] == []
    assert "read the architecture with get_architecture first" in text_of(
        llm.calls[-1]["messages"]
    )
    store = Store(tmp_path / "var" / "api" / "payments.db")
    assert store.architectures(store.conversation_session(token)) == {}
    store.close()


def test_a_registry_that_does_not_answer_is_not_a_failure(tmp_path):  # Review Focus 3
    # the registry answers the first turn's read, then dies: the check of the follow-up fails
    llm = Scripted(READ_AND_ANSWER, RECORD)
    with registry_client(tmp_path, Changing(die_after=1)) as (c, app):
        app.dependency_overrides[get_llm] = lambda: llm
        token = ask(c, f"Review {ARCH}.", new_conversation=True)["conversation_id"]
        r = c.post(
            "/v1/ask",
            json={"question": "Record REL09-BP01 as high", "conversation_id": token},
            headers=KEY,
        )
    assert r.status_code == 200 and r.json()["pending_approvals"] == []
    assert "read the architecture with get_architecture first" in text_of(
        llm.calls[-1]["messages"]
    )


async def test_verified_keeps_the_current_reads_in_their_order(monkeypatch):
    store = Store(":memory:")
    sid = store.new_session("payments")
    for arch, h in [
        ("a-one", "h1"),
        ("b-two", "old"),
        ("c-three", "h3"),
        ("d-four", "h4"),
    ]:
        store.note_architecture(sid, arch, h)
    current = {"a-one": "h1", "b-two": "new", "c-three": "h3"}  # d-four is gone

    async def fake_hash(team, architecture_id, *, timeout):
        return current.get(architecture_id)

    monkeypatch.setattr("src.api.conversations.current_hash", fake_hash)
    runtime = TeamRuntime("payments", store, None, None)
    kept = await verified(runtime, sid, timeout=1)
    assert list(kept.items()) == [("a-one", "h1"), ("c-three", "h3")]
    assert list(store.architectures(sid).items()) == list(kept.items())
    store.close()


async def test_verified_stops_at_the_first_registry_that_does_not_answer(monkeypatch):
    # a hung registry costs one timeout: the reads after it count as not read
    store = Store(":memory:")
    sid = store.new_session("payments")
    for arch in ("a-one", "b-two", "c-three", "d-four"):
        store.note_architecture(sid, arch, "h")
    asked: list[str] = []

    async def busy_from_b(team, architecture_id, *, timeout):
        asked.append(architecture_id)
        if architecture_id == "b-two":
            raise registry_busy()
        return "h"

    monkeypatch.setattr("src.api.conversations.current_hash", busy_from_b)
    runtime = TeamRuntime("payments", store, None, None)
    assert await verified(runtime, sid, timeout=1) == {"a-one": "h"}
    assert asked == ["a-one", "b-two"]
    assert store.architectures(sid) == {"a-one": "h"}
    store.close()


async def test_verified_keeps_the_order_of_the_reads(monkeypatch):
    store = Store(":memory:")
    sid = store.new_session("payments")
    for arch in ("a-one", "b-two", "c-three"):
        store.note_architecture(sid, arch, "h")
    store.note_architecture(sid, "a-one", "h")  # read again: now the last

    async def same(team, architecture_id, *, timeout):
        return "h"

    monkeypatch.setattr("src.api.conversations.current_hash", same)
    runtime = TeamRuntime("payments", store, None, None)
    assert list(await verified(runtime, sid, timeout=1)) == [
        "b-two",
        "c-three",
        "a-one",
    ]
    store.close()


# busy: one request at a time in a conversation (design §5.4, Review Focus 2) ----------------------


def test_taken_holds_a_conversation_until_it_is_freed():
    taken = Taken()
    assert taken.take("payments", 3) is True
    assert taken.take("payments", 3) is False
    assert taken.take("data-platform", 3) is True  # session ids are per team database
    taken.free("payments", 3)
    assert taken.take("payments", 3) is True
    taken.free("payments", 99)  # freeing what is not taken does nothing


async def test_the_admission_frees_its_conversation_when_it_closes_once(tmp_path):
    res = resources(tmp_path, llm=object())
    token = await first_turn(res)
    adm = await admit(
        "And how often?", PAY, res=res, endpoint="/v1/ask", conversation_id=token
    )
    sid = adm.conversation.session_id
    assert adm.conversation.token == token
    assert res.taken.take("payments", sid) is False  # held by the admission
    adm.close()
    assert res.taken.take("payments", sid) is True  # freed
    adm.close()  # a second close does nothing: it does not free what another request took
    assert res.taken.take("payments", sid) is False
    await res.teams.close()


async def test_admit_refuses_a_conversation_that_is_taken(tmp_path):
    res = resources(tmp_path, llm=object())
    token = await first_turn(res)
    sid = (await res.teams.get("payments")).store.conversation_session(token)
    assert res.taken.take("payments", sid)
    with pytest.raises(ApiError) as caught:
        await admit(
            "And how often?", PAY, res=res, endpoint="/v1/ask", conversation_id=token
        )
    assert (caught.value.status, caught.value.code) == (409, "conversation_busy")
    # the refusal does not free the conversation the other request holds
    assert res.taken.take("payments", sid) is False
    await res.teams.close()


async def test_a_busy_conversation_is_a_409_status_on_the_stream(tmp_path):
    res, _app, http = service(tmp_path, Scripted(ANSWER))
    async with http:
        r = await http.post(
            "/v1/ask", json={**QUESTION, "new_conversation": True}, headers=KEY
        )
        token = r.json()["conversation_id"]
        sid = (await res.teams.get("payments")).store.conversation_session(token)
        assert res.taken.take("payments", sid)  # another request is running
        busy = await http.post(
            "/v1/ask/stream",
            json={"question": "And how often?", "conversation_id": token},
            headers=KEY,
        )
    assert code_of(busy) == (409, "conversation_busy")
    assert "event:" not in busy.text  # refused before the stream started
    await res.teams.close()


async def test_a_refusal_after_the_take_frees_the_conversation(tmp_path, monkeypatch):
    res = resources(tmp_path, llm=object())
    token = await first_turn(res)
    sid = (await res.teams.get("payments")).store.conversation_session(token)

    async def no_budget(*_args, **_kwargs):
        raise ApiError(429, "budget_exceeded", "spent")

    monkeypatch.setattr("src.api.runs.reserve", no_budget)
    with pytest.raises(ApiError):
        await admit(
            "And how often?", PAY, res=res, endpoint="/v1/ask", conversation_id=token
        )
    assert res.taken.take("payments", sid) is True
    await res.teams.close()


async def first_turn(res) -> str:
    """A conversation of the payments team, through the service's own two calls."""
    from src.api.runs import handle_ask

    adm = await admit(
        QUESTION["question"], PAY, res=res, endpoint="/v1/ask", new_conversation=True
    )
    response = await handle_ask(adm, res=res, llm=Scripted(ANSWER))
    return response.conversation_id


class Held(Scripted):
    """Holds the first call of a chosen request until the test lets it go."""

    def __init__(self, *scripts, hold_request: int):
        super().__init__(*scripts)
        self.hold_request = hold_request
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def call(self, system, tools, messages, **kwargs):
        before = self.request
        result = await super().call(system, tools, messages, **kwargs)
        if self.request != before and self.request == self.hold_request:
            self.entered.set()
            await self.release.wait()
        return result


def service(tmp_path, llm):
    res = resources(tmp_path, llm=object())
    app = create_app(res.settings)
    app.state.resources = res  # the lifespan is not run: the resources are given
    app.dependency_overrides[get_llm] = lambda: llm
    http = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    )
    return res, app, http


async def test_a_second_request_in_a_running_conversation_is_a_409(tmp_path):
    llm = Held(ANSWER, hold_request=1)
    res, _app, http = service(tmp_path, llm)
    async with http:
        r = await http.post(
            "/v1/ask", json={**QUESTION, "new_conversation": True}, headers=KEY
        )
        token = r.json()["conversation_id"]
        body = {"question": "And how often?", "conversation_id": token}
        first = asyncio.create_task(http.post("/v1/ask", json=body, headers=KEY))
        await asyncio.wait_for(llm.entered.wait(), 5)
        second = await http.post("/v1/ask", json=body, headers=KEY)
        assert code_of(second) == (409, "conversation_busy")
        llm.release.set()
        assert (await first).status_code == 200
        third = await http.post("/v1/ask", json=body, headers=KEY)
        assert third.status_code == 200 and third.json()["conversation_id"] == token
    await res.teams.close()


async def test_a_request_that_fails_frees_the_conversation(tmp_path):
    llm = Scripted(ANSWER)
    res, _app, http = service(tmp_path, llm)
    async with http:
        r = await http.post(
            "/v1/ask", json={**QUESTION, "new_conversation": True}, headers=KEY
        )
        token = r.json()["conversation_id"]
        body = {"question": "And how often?", "conversation_id": token}
        chunks, res.index.chunks = (
            res.index.chunks,
            None,
        )  # the sources lookup fails: a bug
        failed = await http.post("/v1/ask", json=body, headers=KEY)
        assert failed.status_code == 500
        res.index.chunks = chunks
        again = await http.post("/v1/ask", json=body, headers=KEY)
        assert again.status_code == 200 and again.json()["conversation_id"] == token
    await res.teams.close()


# the raw ASGI request of a client that reads the first event and leaves (as test_api_stream.py)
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
        (b"host", b"testserver"),
        (b"content-type", b"application/json"),
        (b"x-api-key", b"k-pay-0123456789"),
    ],
    "client": ("test", 1),
    "server": ("test", 80),
}


class Hanging(FakeLLM):
    """Sends one piece of text, then waits until it is cancelled."""

    def __init__(self):
        super().__init__(turn("never"))
        self.cancelled = False

    async def call(self, *args, on_token=None, **kwargs):
        if on_token is not None:
            on_token("The answer")
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


async def test_a_stream_the_client_left_frees_the_conversation(tmp_path):
    llm = Scripted(ANSWER)
    res, app, http = service(tmp_path, llm)
    async with http:
        r = await http.post(
            "/v1/ask", json={**QUESTION, "new_conversation": True}, headers=KEY
        )
        token = r.json()["conversation_id"]
        hanging = Hanging()
        app.dependency_overrides[get_llm] = lambda: hanging
        payload = json.dumps(
            {"question": "And how often?", "conversation_id": token}
        ).encode()
        gone = asyncio.Event()
        sent = False

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": payload, "more_body": False}
            await gone.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.body" and message.get("body"):
                gone.set()  # the client reads one event and closes the connection

        await asyncio.wait_for(app(SCOPE, receive, send), 5)
        assert hanging.cancelled
        app.dependency_overrides[get_llm] = lambda: llm
        again = await http.post(
            "/v1/ask",
            json={"question": "And how often?", "conversation_id": token},
            headers=KEY,
        )
        assert again.status_code == 200
    await res.teams.close()


# the history holds what the client got (step 41 review, M2 and M3) ------------------------------

DOWN = anthropic.APIConnectionError(request=REQUEST)
REFUSED = anthropic.AuthenticationError(
    "invalid x-api-key", response=httpx.Response(401, request=REQUEST), body=None
)
WRONG = anthropic.BadRequestError(
    "a request built wrongly", response=httpx.Response(400, request=REQUEST), body=None
)
FOLLOW_UP = "And how often?"


def turns_of(tmp_path, token: str) -> list[str]:
    """The stored messages of a conversation, read after the service closed its store."""
    store = payments_store(tmp_path)
    texts = [m.text for m in store.history(store.conversation_session(token))]
    store.close()
    return texts


@pytest.mark.parametrize(
    "failure, status",
    [(DOWN, 503), (REFUSED, 503), (WRONG, 500)],
    ids=["provider_unavailable", "not_configured", "a_bug"],
)
def test_a_follow_up_without_its_answer_leaves_no_turn(tmp_path, failure, status):
    llm = Scripted(ANSWER, [failure], ANSWER)
    with app_client(tmp_path) as (c, app):
        app.dependency_overrides[get_llm] = lambda: llm
        token = ask(c, new_conversation=True)["conversation_id"]
        failed = c.post(
            "/v1/ask",
            json={"question": FOLLOW_UP, "conversation_id": token},
            headers=KEY,
        )
        assert failed.status_code == status
        third = ask(c, "And where are they kept?", conversation_id=token)
    assert third["conversation_id"] == token
    # the next turn's model reads the first turn only: no failed question, no exception's text
    given = text_of(llm.calls[-2]["messages"])
    assert FOLLOW_UP not in given and type(failure).__name__ not in given
    # two turns toward the cap, not three
    questions = turns_of(tmp_path, token)[0::2]
    assert questions == [QUESTION_TEXT, "And where are they kept?"]


def test_a_failed_turn_after_its_run_leaves_no_turn(tmp_path, monkeypatch):
    # the run stored its exchange; a failure after it (a 500) takes it back
    llm = Scripted(ANSWER)
    with app_client(tmp_path) as (c, app):
        app.dependency_overrides[get_llm] = lambda: llm
        token = ask(c, new_conversation=True)["conversation_id"]

        def broken(*_args, **_kwargs):
            raise RuntimeError("after the run")

        monkeypatch.setattr("src.api.runs.cited_sources", broken)
        failed = c.post(
            "/v1/ask",
            json={"question": FOLLOW_UP, "conversation_id": token},
            headers=KEY,
        )
    assert failed.status_code == 500
    assert turns_of(tmp_path, token) == [QUESTION_TEXT, "Use backups [S1]."]


def test_an_answer_served_with_a_failed_call_is_stored_as_served(tmp_path):
    # a failure that is neither an outage nor a refusal: the partial answer is served (patch 40.3)
    failure = RuntimeError("internal detail of the client")
    llm = Scripted(ANSWER, [failure])
    with app_client(tmp_path) as (c, app):
        app.dependency_overrides[get_llm] = lambda: llm
        token = ask(c, new_conversation=True)["conversation_id"]
        body = ask(c, FOLLOW_UP, conversation_id=token)
    assert body["stop"] == "error" and FAILED_CALL in body["answer"]
    question, stored = turns_of(tmp_path, token)[2:]
    assert question == FOLLOW_UP
    assert FAILED_CALL in stored and "internal detail" not in stored
    assert "RuntimeError" not in stored


def test_a_failed_bind_still_serves_the_run_without_a_conversation(
    client, monkeypatch, caplog, tmp_path
):  # fails open, as a failed seed does (M3)
    def broken(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(Store, "add_conversation", broken)
    monkeypatch.setattr("src.api.conversations.new_token", lambda: "TOKENtoken012345")
    with caplog.at_level("WARNING"):
        body = ask(client, new_conversation=True)
    assert body["cached"] is False and body["conversation_id"] is None
    assert body["answer"] == "Use backups [S1]."
    [line] = [
        r.getMessage() for r in caplog.records if "conversation" in r.getMessage()
    ]
    assert "OperationalError" in line and body["trace_id"] in line
    assert "TOKENtoken012345" not in caplog.text and "DynamoDB" not in line
    store = payments_store(tmp_path)
    assert count(store, "conversations") == 0
    store.close()


# the token is a capability: never in a trace, a log line or a metric (design §5.1) ---------------


def test_the_token_is_in_no_trace_and_no_log(client, tmp_path, caplog):
    with caplog.at_level("DEBUG"):
        token = ask(client, new_conversation=True)["conversation_id"]
        ask(client, conversation_id=token)
        metrics = client.get("/metrics").text
    assert token not in trace_text(tmp_path) and token not in caplog.text
    assert token not in metrics


def test_the_token_is_not_in_the_repr_of_a_conversation():
    token = new_token()
    assert token not in repr(Conversation(3, token))


# a follow-up that ends without its answer frees its conversation and leaves no turn (patch 40.4) --


async def spent(res, name: str) -> int:
    raw = await res.redis.get(_budget_key(name, datetime.now(UTC)))
    return int(raw or 0)


async def test_a_follow_up_refused_by_the_key_slot_bound_is_freed_without_a_turn(
    tmp_path,
):
    res = resources(tmp_path, llm=object())
    token = await first_turn(res)
    store = (await res.teams.get("payments")).store
    sid = store.conversation_session(token)
    before = await spent(res, "pay-ci")
    res.slots.held["pay-ci"] = res.settings.limits_for("pay-ci").max_runs
    adm = await admit(
        FOLLOW_UP, PAY, res=res, endpoint="/v1/ask", conversation_id=token
    )
    with pytest.raises(ApiError) as caught:
        await handle_ask(adm, res=res, llm=Scripted(ANSWER))
    assert (caught.value.status, caught.value.code) == (503, "busy")
    assert adm.run_started is False
    assert res.taken.take("payments", sid) is True  # freed
    assert store.exchanges(sid) == 1  # no turn
    assert await spent(res, "pay-ci") == before  # the reservation went back whole
    assert await spent(res, TOTAL) == before
    await res.teams.close()


class HangsOnFollowUp(Scripted):
    """Answers the first turn, then waits for ever in the follow-up's first call."""

    def __init__(self, *scripts):
        super().__init__(*scripts)
        self.entered = asyncio.Event()

    async def call(self, system, tools, messages, **kwargs):
        last = messages[-1]
        if last["role"] == "user" and last["content"] == FOLLOW_UP:
            self.entered.set()
            await asyncio.Event().wait()
        return await super().call(system, tools, messages, **kwargs)


async def test_a_follow_up_cancelled_after_its_run_started_pays_the_floor_and_is_freed(
    tmp_path,
):
    res = resources(tmp_path, llm=object())
    llm = HangsOnFollowUp(ANSWER)
    adm0 = await admit(
        QUESTION_TEXT, PAY, res=res, endpoint="/v1/ask", new_conversation=True
    )
    token = (await handle_ask(adm0, res=res, llm=llm)).conversation_id
    store = (await res.teams.get("payments")).store
    sid = store.conversation_session(token)
    before = await spent(res, "pay-ci")
    adm = await admit(
        FOLLOW_UP, PAY, res=res, endpoint="/v1/ask", conversation_id=token
    )
    task = asyncio.create_task(handle_ask(adm, res=res, llm=llm))
    await asyncio.wait_for(llm.entered.wait(), 5)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert adm.run_started
    floor = round(res.settings.api.cancelled_call_usd * 1_000_000)
    assert await spent(res, "pay-ci") == before + floor
    assert store.exchanges(sid) == 1  # no turn
    assert res.taken.take("payments", sid) is True  # freed
    await res.teams.close()


async def test_a_follow_up_whose_client_left_leaves_no_turn_and_frees_its_conversation(
    tmp_path,
):
    # review of task 40.5.4: the cancel of `run_until_gone` runs the cleanup of `handle_ask`
    llm = HangsOnFollowUp(ANSWER)
    res, app, http = service(tmp_path, llm)
    async with http:
        r = await http.post(
            "/v1/ask", json={**QUESTION, "new_conversation": True}, headers=KEY
        )
    token = r.json()["conversation_id"]
    store = (await res.teams.get("payments")).store
    sid = store.conversation_session(token)
    call = ask_then_leave(app, {"question": FOLLOW_UP, "conversation_id": token})
    await asyncio.wait_for(llm.entered.wait(), 5)
    await asyncio.wait_for(
        call, 5
    )  # the client is gone: the run is cancelled, not waited for
    assert store.exchanges(sid) == 1  # no turn
    assert (
        res.taken.take("payments", sid) is True
    )  # freed: the next follow-up is no 409
    await res.teams.close()
