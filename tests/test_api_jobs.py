"""Reviews as jobs: `POST /v1/reviews`, `GET /v1/jobs/{id}`, `GET /v1/architectures` (spec §3, §9, Task 33.3).

`GET /v1/architectures/{id}` (patch 40.12): one architecture of the caller's team.
"""

import asyncio
import dataclasses
import json
import threading
import time
from datetime import UTC, datetime

import pytest
from fakeredis import FakeAsyncRedis, FakeRedis, FakeServer
from redis.exceptions import ConnectionError as RedisConnectionError

from src.agent.findings import canonical_hash
from src.api.auth import Caller
from src.api.deps import get_llm
from src.api.errors import ApiError
from src.api.jobs import ACTIVE, REVIEW_QUESTION, Job, Jobs, _key
from src.api.routes.reviews import kept_for
from src.api.runs import Teams
from src.api.schemas import AskResponse, Usage
from tests.agent_fixtures import LAKEHOUSE, FakeLLM, FakeMcpClient, turn
from tests.api_fixtures import KEY, PAY, app_client, fake_mcp, search_turn, settings

DEMO_KEY = {"X-API-Key": "k-demo-0123456789"}
REVIEW = {"architecture_id": "lakehouse-iceberg"}


def review_llm():
    return FakeLLM(
        turn(
            tool_uses=[("get_architecture", {"architecture_id": "lakehouse-iceberg"})]
        ),
        search_turn(),
        turn("Reliability: back up the tables [S1]."),
    )


def poll(c, job_id, headers=KEY, until=("done", "failed"), seconds=5.0) -> dict:
    deadline = time.monotonic() + seconds
    while True:
        body = c.get(f"/v1/jobs/{job_id}", headers=headers).json()
        if body.get("status") in until or time.monotonic() > deadline:
            return body
        time.sleep(0.02)


def response(answer="ok") -> AskResponse:
    return AskResponse(
        answer=answer,
        sources=[],
        stop="answer",
        partial=False,
        usage=Usage(input_tokens=0, output_tokens=0, steps=1),
        cost_usd=0.0,
        trace_id="tr",
    )


# the routes ------------------------------------------------------------------------------------------


def test_a_review_is_accepted_with_202_and_a_job_id(tmp_path):
    with app_client(tmp_path) as (c, app):
        app.dependency_overrides[get_llm] = review_llm
        r = c.post("/v1/reviews", json=REVIEW, headers=KEY)
    assert r.status_code == 202
    body = r.json()
    assert set(body) == {"job_id", "status"} and body["status"] == "queued"
    assert body["job_id"] and r.headers["X-Trace-Id"]


def test_the_job_ends_done_with_the_fields_of_ask(tmp_path):
    with app_client(tmp_path) as (c, app):
        app.dependency_overrides[get_llm] = review_llm
        job_id = c.post("/v1/reviews", json=REVIEW, headers=KEY).json()["job_id"]
        job = poll(c, job_id)
    assert job["status"] == "done" and job["error"] is None
    assert (job["id"], job["team"], job["key_name"], job["architecture_id"]) == (
        job_id,
        "payments",
        "pay-ci",
        "lakehouse-iceberg",
    )
    assert set(job["result"]) == set(AskResponse.model_fields)
    assert job["result"]["answer"] == "Reliability: back up the tables [S1]."
    assert job["result"]["trace_id"] == job["trace_id"]
    assert job["started_at"] and job["finished_at"]


def test_the_job_asks_the_hw3_review_question(tmp_path):
    llm = review_llm()
    with app_client(tmp_path) as (c, app):
        app.dependency_overrides[get_llm] = lambda: llm
        job_id = c.post("/v1/reviews", json=REVIEW, headers=KEY).json()["job_id"]
        poll(c, job_id)
    first = llm.requests[0]["messages"][-1]["content"]
    assert first.endswith(REVIEW_QUESTION.format(architecture_id="lakehouse-iceberg"))
    assert REVIEW_QUESTION.format(architecture_id="x") == "Review x."


def test_a_job_of_another_team_is_404_and_so_is_an_unknown_id(tmp_path):
    with app_client(tmp_path) as (c, app):
        app.dependency_overrides[get_llm] = review_llm
        job_id = c.post("/v1/reviews", json=REVIEW, headers=KEY).json()["job_id"]
        poll(c, job_id)
        other = c.get(f"/v1/jobs/{job_id}", headers=DEMO_KEY)
        unknown = c.get("/v1/jobs/0123456789abcdef", headers=KEY)
    for r in (other, unknown):
        assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"


@pytest.mark.parametrize(
    "stored", ['{"hello": "SECRET-USER-TEXT"}', "{SECRET-USER-TEXT not json"]
)
def test_a_job_record_of_another_shape_is_404_not_500(tmp_path, stored, caplog):  # F111
    server = FakeServer()
    FakeRedis(server=server).set("aaa:job:odd123", stored, ex=3600)
    with app_client(tmp_path, redis=FakeAsyncRedis(server=server)) as (c, _a):
        r = c.get("/v1/jobs/odd123", headers=KEY)
        unknown = c.get("/v1/jobs/0123456789abcdef", headers=KEY)
    assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"
    assert r.json()["error"]["code"] == unknown.json()["error"]["code"]
    warned = [x for x in caplog.records if x.levelname == "WARNING"]
    assert any("odd123" in x.getMessage() for x in warned)
    assert "SECRET-USER-TEXT" not in caplog.text  # the stored value may hold user text


async def test_an_unreadable_job_record_at_start_up_is_dropped_without_its_text(caplog):
    redis = FakeAsyncRedis(server=FakeServer())
    await redis.set(_key("odd123"), '{"hello": "SECRET-USER-TEXT"}', ex=3600)
    await redis.sadd(ACTIVE, "odd123")
    jobs = Jobs(redis, ttl_s=3600, max_running=1)
    assert await jobs.fail_interrupted() == 0
    warned = [x.getMessage() for x in caplog.records if x.levelname == "WARNING"]
    assert any("odd123" in m for m in warned)
    assert "SECRET-USER-TEXT" not in caplog.text  # pydantic repeats the stored value


def test_a_review_is_never_cached(tmp_path):
    server = FakeServer()
    with app_client(tmp_path, redis=FakeAsyncRedis(server=server)) as (c, app):
        app.dependency_overrides[get_llm] = review_llm  # a fresh fake model per request
        jobs_done = [
            poll(c, c.post("/v1/reviews", json=REVIEW, headers=KEY).json()["job_id"])
            for _ in range(2)
        ]
    for job in jobs_done:  # the second review ran the model as the first did
        assert job["result"]["cached"] is False and job["result"]["usage"]["steps"] == 3
        assert job["result"]["cost_usd"] > 0
    assert FakeRedis(server=server).keys("aaa:cache:*") == []


def test_a_request_that_hits_the_step_limit_ends_partial_with_its_stop_reason(tmp_path):
    s = settings(tmp_path)
    limits = s.agent.limits.model_copy(update={"max_steps": 2})
    s = dataclasses.replace(s, agent=s.agent.model_copy(update={"limits": limits}))
    with app_client(tmp_path, settings=s) as (c, app):
        app.dependency_overrides[get_llm] = lambda: FakeLLM(
            search_turn()
        )  # searches forever
        job = poll(c, c.post("/v1/reviews", json=REVIEW, headers=KEY).json()["job_id"])
    assert job["status"] == "done"
    assert job["result"]["stop"] == "max_steps" and job["result"]["partial"] is True


def test_a_review_spends_the_daily_budget_of_its_key(tmp_path):
    server = FakeServer()
    with app_client(tmp_path, redis=FakeAsyncRedis(server=server)) as (c, app):
        app.dependency_overrides[get_llm] = review_llm
        poll(c, c.post("/v1/reviews", json=REVIEW, headers=KEY).json()["job_id"])
    [key] = FakeRedis(server=server).keys("aaa:budget:pay-ci:*")
    assert (
        int(FakeRedis(server=server).get(key)) == 3000
    )  # three calls of $0.001, settled


def test_a_job_without_a_model_key_is_503_not_configured(tmp_path):
    with app_client(tmp_path, llm=None) as (c, _a):
        r = c.post("/v1/reviews", json=REVIEW, headers=KEY)
    assert r.status_code == 503 and r.json()["error"]["code"] == "not_configured"


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"architecture_id": "A"},
        {"architecture_id": "../payments-core"},
        {"architecture_id": "lakehouse-iceberg", "extra": 1},
        {"architecture_id": 5},
    ],
)
def test_a_bad_architecture_id_is_422(tmp_path, body):
    with app_client(tmp_path) as (c, app):
        app.dependency_overrides[get_llm] = review_llm
        r = c.post("/v1/reviews", json=body, headers=KEY)
    assert r.status_code == 422


def test_architectures_lists_only_the_callers_team(tmp_path):
    started = []

    def factory(team):
        started.append(team)
        return fake_mcp(team)

    teams = Teams(settings(tmp_path), mcp_factory=factory)
    with app_client(tmp_path, teams=teams) as (c, _a):
        r = c.get("/v1/architectures", headers=KEY)
    assert r.status_code == 200
    assert r.json() == {"architectures": [], "unreadable_files": []}
    assert started == [
        "payments"
    ]  # the server of the caller's team: it reads only its folder


def test_architectures_with_a_dead_registry_is_503(tmp_path):
    dead = Teams(
        settings(tmp_path),
        mcp_factory=lambda t: fake_mcp(t, FakeMcpClient(die_after=0)),
    )
    with app_client(tmp_path, teams=dead) as (c, _a):
        r = c.get("/v1/architectures", headers=KEY)
    assert r.status_code == 503 and r.json()["error"]["code"] == "busy"


# one architecture (patch 40.12): the fake MCP answers `get_architecture` with LAKEHOUSE for every
# id but `payments-core`, which is its 403


def test_one_architecture_is_the_registrys_document(tmp_path):
    with app_client(tmp_path, llm=None) as (c, _a):  # no model key is needed
        r = c.get("/v1/architectures/lakehouse-iceberg", headers=KEY)
    assert r.status_code == 200 and r.json() == LAKEHOUSE


@pytest.mark.parametrize("arch_id", ["payments-core", "streaming-ingest"])
def test_an_architecture_the_team_cannot_read_is_404(tmp_path, arch_id):
    # payments-core: the server's 403; streaming-ingest: the fake answers with another document
    with app_client(tmp_path) as (c, _a):
        r = c.get(f"/v1/architectures/{arch_id}", headers=KEY)
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "not_found"
    assert r.json()["error"]["message"] == f"no architecture {arch_id} for your team"


@pytest.mark.parametrize("arch_id", ["A", "ab", "Lakehouse", "a" * 41, "a_b_c"])
def test_a_bad_architecture_id_in_the_path_is_422(tmp_path, arch_id):
    with app_client(tmp_path) as (c, _a):
        assert c.get(f"/v1/architectures/{arch_id}", headers=KEY).status_code == 422


@pytest.mark.parametrize("client", [{"die_after": 0}, {"fail_start": True}])
def test_one_architecture_with_a_dead_registry_is_503(tmp_path, client):
    dead = Teams(
        settings(tmp_path),
        mcp_factory=lambda t: fake_mcp(t, FakeMcpClient(**client)),
    )
    with app_client(tmp_path, teams=dead) as (c, _a):
        r = c.get("/v1/architectures/lakehouse-iceberg", headers=KEY)
    assert r.status_code == 503 and r.json()["error"]["code"] == "busy"
    assert r.headers["Retry-After"] == "5"
    # the whole message: the tool's own text ("MCP server unavailable") stays inside, and no
    # approval is part of this call
    assert (
        r.json()["error"]["message"]
        == "the architecture registry does not answer; try again"
    )


def test_one_architecture_through_the_real_registry_keeps_the_teams_apart(tmp_path):
    # the real MCP server of each team (a process per team), over the repository's registry
    with app_client(tmp_path, teams=Teams(settings(tmp_path))) as (c, _a):
        own = c.get("/v1/architectures/lakehouse-iceberg", headers=DEMO_KEY)
        foreign = c.get("/v1/architectures/payments-core", headers=DEMO_KEY)
        missing = c.get("/v1/architectures/no-such-arch", headers=DEMO_KEY)
        other_team = c.get("/v1/architectures/lakehouse-iceberg", headers=KEY)
    assert own.status_code == 200 and own.json() == LAKEHOUSE
    # one answer whatever the reason: the message is compared whole, so no word of the tool's own
    # text ("access denied (403)", "not found in the registry of team …") can ride along. The body
    # is not searched as text: its trace id is random hex, and "403" is in one of a hundred.
    for r, arch_id in (
        (foreign, "payments-core"),
        (missing, "no-such-arch"),
        (other_team, "lakehouse-iceberg"),
    ):
        assert r.status_code == 404
        error = r.json()["error"]
        assert error["code"] == "not_found"
        assert error["message"] == f"no architecture {arch_id} for your team"


def test_a_restart_with_a_job_running_marks_it_failed(tmp_path):  # §16
    server = FakeServer()
    stuck = Job(
        id="abc123",
        key_name="pay-ci",
        team="payments",
        architecture_id="lakehouse-iceberg",
        status="running",
        created_at=datetime(2026, 12, 6, tzinfo=UTC),
    )
    r = FakeRedis(server=server)
    r.set("aaa:job:abc123", stuck.model_dump_json(), ex=3600)
    r.sadd("aaa:jobs:active", "abc123")
    with app_client(tmp_path, redis=FakeAsyncRedis(server=server)) as (c, _a):
        job = c.get("/v1/jobs/abc123", headers=KEY).json()
    assert job["status"] == "failed"
    assert job["error"]["code"] == "interrupted_by_restart" and job["finished_at"]
    assert r.smembers("aaa:jobs:active") == set()


# the Jobs object --------------------------------------------------------------------------------------


def jobs(max_running=2, ttl_s=3600) -> tuple[Jobs, FakeServer]:
    server = FakeServer()
    return Jobs(
        FakeAsyncRedis(server=server), ttl_s=ttl_s, max_running=max_running
    ), server


async def wait_for(condition, seconds=2.0):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "the condition did not come true"
        await asyncio.sleep(0.005)


async def test_at_most_max_running_jobs_run_and_the_rest_wait_as_queued():
    js, _ = jobs(max_running=2)
    gate = asyncio.Event()

    async def run():
        await gate.wait()
        return response()

    submitted = [
        await js.submit(PAY, "lakehouse-iceberg", run, job_id=f"j{i}") for i in range(3)
    ]
    await wait_for(lambda: js.running == 2)
    assert js.queued == 1
    statuses = [(await js.get(j.id, "payments")).status for j in submitted]
    assert sorted(statuses) == ["queued", "running", "running"]
    gate.set()
    await wait_for(lambda: js.running == 0 and js.queued == 0)
    assert [(await js.get(j.id, "payments")).status for j in submitted] == ["done"] * 3
    await js.close()


async def test_a_failed_job_keeps_the_error_code():
    js, _ = jobs()

    async def busy():
        raise ApiError(503, "busy", "4 requests are running", retry_after=5)

    async def bug():
        raise RuntimeError("a bug")

    a = await js.submit(PAY, "lakehouse-iceberg", busy, job_id="a")
    b = await js.submit(PAY, "lakehouse-iceberg", bug, job_id="b")
    await wait_for(lambda: js.running == 0 and js.queued == 0)
    failed_a, failed_b = await js.get(a.id, "payments"), await js.get(b.id, "payments")
    assert (failed_a.status, failed_a.error["code"]) == ("failed", "busy")
    assert (failed_b.status, failed_b.error["code"]) == ("failed", "internal")
    assert "a bug" not in json.dumps(
        failed_b.error
    )  # the cause is in the log, not the response
    await js.close()


async def test_a_record_expires_after_the_ttl_and_leaves_the_active_set_when_done():
    js, server = jobs(ttl_s=120)
    job = await js.submit(
        PAY, "lakehouse-iceberg", lambda: asyncio.sleep(0, response()), job_id="x"
    )
    await wait_for(lambda: js.running == 0 and js.queued == 0)
    r = FakeRedis(server=server)
    assert 0 < r.ttl(f"aaa:job:{job.id}") <= 120
    assert r.smembers("aaa:jobs:active") == set()
    await js.close()


async def test_another_teams_job_is_none():
    js, _ = jobs()
    job = await js.submit(
        PAY, "lakehouse-iceberg", lambda: asyncio.sleep(0, response()), job_id="x"
    )
    assert await js.get(job.id, "data-platform") is None
    assert await js.get("missing", "payments") is None
    await js.close()


async def test_close_cancels_a_running_job_and_leaves_it_for_the_next_start():
    js, server = jobs()
    started = asyncio.Event()

    async def forever():
        started.set()
        await asyncio.Event().wait()

    job = await js.submit(PAY, "lakehouse-iceberg", forever, job_id="x")
    await started.wait()
    await js.close()
    assert (await js.get(job.id, "payments")).status == "running"
    again = Jobs(FakeAsyncRedis(server=server), ttl_s=3600, max_running=2)
    assert await again.fail_interrupted() == 1
    assert (await again.get(job.id, "payments")).status == "failed"


async def test_fail_interrupted_with_redis_down_is_zero_not_a_crash(caplog):
    server = FakeServer()
    server.connected = False
    js = Jobs(FakeAsyncRedis(server=server), ttl_s=3600, max_running=2)
    assert await js.fail_interrupted() == 0
    assert "interrupted" in caplog.text


async def test_a_caller_is_recorded_by_its_name_only():
    js, server = jobs()
    caller = Caller(name="pay-ci", team="payments", demo=False)
    job = await js.submit(
        caller, "lakehouse-iceberg", lambda: asyncio.sleep(0, response()), job_id="x"
    )
    raw = FakeRedis(server=server).get(f"aaa:job:{job.id}").decode()
    assert "k-pay-0123456789" not in raw and '"key_name":"pay-ci"' in raw
    await js.close()


# review of step 33 ---------------------------------------------------------------------------------


async def test_a_job_cancelled_while_queued_calls_its_end_hook():  # review I1
    js, _ = jobs(max_running=1)
    gate = asyncio.Event()
    ended: list = []

    async def blocked():
        await gate.wait()
        return response()

    async def never_called():
        raise AssertionError("a job cancelled while queued does not run")

    async def on_end(error):
        ended.append(error)

    await js.submit(PAY, "lakehouse-iceberg", blocked, job_id="a", on_end=on_end)
    await js.submit(PAY, "lakehouse-iceberg", never_called, job_id="b", on_end=on_end)
    await wait_for(lambda: js.running == 1 and js.queued == 1)
    await js.close()
    assert len(ended) == 2 and all(isinstance(e, asyncio.CancelledError) for e in ended)


async def test_a_queued_job_cancelled_at_shut_down_gives_its_reservation_back(tmp_path):
    # review I1: the reservation of the admission is settled though handle_ask never ran
    from src.api.runs import abandon, admit
    from tests.api_fixtures import resources

    server = FakeServer()
    s = settings(tmp_path)
    s = dataclasses.replace(s, api=s.api.model_copy(update={"max_concurrent_jobs": 1}))
    res = resources(tmp_path, s, redis=FakeAsyncRedis(server=server))
    gate = asyncio.Event()

    async def blocked():
        await gate.wait()
        return response()

    first = await admit("Review a.", PAY, res=res, endpoint="/v1/reviews")
    second = await admit("Review b.", PAY, res=res, endpoint="/v1/reviews")
    for job_id, adm in (("a", first), ("b", second)):
        await res.jobs.submit(
            PAY,
            "lakehouse-iceberg",
            blocked,
            job_id=job_id,
            on_end=lambda error, adm=adm: abandon(adm, res, error),
        )
    await wait_for(lambda: res.jobs.running == 1 and res.jobs.queued == 1)
    await res.jobs.close()
    [key] = FakeRedis(server=server).keys("aaa:budget:pay-ci:*")
    assert int(FakeRedis(server=server).get(key)) == 0  # both reservations given back
    await res.teams.close()


async def test_a_malformed_job_record_does_not_stop_the_start(caplog):  # review M2
    js, server = jobs()
    r = FakeRedis(server=server)
    r.set("aaa:job:bad", "{not a job", ex=3600)
    r.sadd("aaa:jobs:active", "bad")
    assert await js.fail_interrupted() == 0
    assert r.smembers("aaa:jobs:active") == set()
    assert "bad" in caplog.text


async def test_a_job_closed_before_its_task_started_still_calls_its_end_hook():
    # review I1, the edge: a shut-down right after the submit, before the task ran one step
    js, _ = jobs()
    ended: list = []

    async def on_end(error):
        ended.append(error)

    await js.submit(
        PAY,
        "lakehouse-iceberg",
        lambda: asyncio.sleep(0, response()),
        job_id="a",
        on_end=on_end,
    )
    await js.close()
    assert len(ended) == 1


# Task 40.4.4 (S7c, P12): a key holds at most its share of the jobs --------------------------------

OTHER = Caller(name="other", team="payments", demo=False)


async def test_a_key_cannot_hold_every_job_slot():
    js, _ = jobs(max_running=2)
    gate = asyncio.Event()

    async def run():
        await gate.wait()
        return response()

    first = await js.submit(PAY, "lakehouse-iceberg", run, job_id="a", key_limit=1)
    with pytest.raises(ApiError) as caught:
        await js.submit(PAY, "lakehouse-iceberg", run, job_id="b", key_limit=1)
    assert (caught.value.status, caught.value.code) == (503, "busy")
    assert caught.value.retry_after and "this key" in caught.value.message
    assert await js.get("b", "payments") is None  # the refused job left no record
    await js.submit(OTHER, "lakehouse-iceberg", run, job_id="c", key_limit=1)
    assert js.held == {"pay-ci": 1, "other": 1}
    gate.set()
    await wait_for(lambda: js.held == {})
    assert (await js.get(first.id, "payments")).status == "done"
    await js.submit(
        PAY, "lakehouse-iceberg", run, job_id="d", key_limit=1
    )  # its turn again
    await wait_for(lambda: js.held == {})
    await js.close()


async def test_a_job_is_given_back_after_an_error_a_cancel_and_a_failed_record():
    js, _ = jobs(max_running=1)

    async def bug():
        raise RuntimeError("a bug")

    await js.submit(PAY, "lakehouse-iceberg", bug, job_id="a", key_limit=1)
    await wait_for(lambda: js.held == {})

    async def forever():
        await asyncio.sleep(10)
        return response()

    await js.submit(PAY, "lakehouse-iceberg", forever, job_id="b", key_limit=1)
    await js.close()  # the shut-down cancels it
    assert js.held == {}

    class NoWrite:
        def pipeline(self, *args, **kwargs):
            raise RedisConnectionError("Redis went away")

    broken = Jobs(NoWrite(), ttl_s=60, max_running=1)
    with pytest.raises(RedisConnectionError):
        await broken.submit(PAY, "lakehouse-iceberg", forever, job_id="c", key_limit=1)
    assert broken.held == {}


def test_a_second_review_of_a_key_is_busy_and_gives_its_reservation_back(tmp_path):
    server = FakeServer()
    gate = (
        threading.Event()
    )  # set from the test's thread; the app runs on the client's loop

    class Waits(FakeLLM):
        async def call(self, *args, **kwargs):
            while not gate.is_set():
                await asyncio.sleep(0.005)
            return await super().call(*args, **kwargs)

    with app_client(tmp_path, redis=FakeAsyncRedis(server=server)) as (c, app):
        app.dependency_overrides[get_llm] = lambda: Waits(*review_llm().turns)
        first = c.post("/v1/reviews", json=REVIEW, headers=KEY)
        r = FakeRedis(server=server)
        before = {k: r.get(k) for k in r.keys("aaa:budget:*")}
        second = c.post("/v1/reviews", json=REVIEW, headers=KEY)
        after = {k: r.get(k) for k in r.keys("aaa:budget:*")}
        gate.set()
    assert first.status_code == 202
    assert second.status_code == 503 and second.json()["error"]["code"] == "busy"
    assert after == before  # the refused review reserved nothing in the end


# Task 40.4.6 (P14): a review can be asked for twice without two jobs ------------------------------


def _counting_llm(calls: list):
    def factory():
        llm = review_llm()
        calls.append(llm)
        return llm

    return factory


def test_a_repeated_review_returns_the_first_job(tmp_path):
    llms: list = []
    server = FakeServer()
    with app_client(tmp_path, redis=FakeAsyncRedis(server=server)) as (c, app):
        app.dependency_overrides[get_llm] = _counting_llm(llms)
        headers = {**KEY, "Idempotency-Key": "click-1"}
        first = c.post("/v1/reviews", json=REVIEW, headers=headers)
        poll(c, first.json()["job_id"])
        budget = FakeRedis(server=server).get(f"aaa:budget:pay-ci:{_today()}")
        again = c.post("/v1/reviews", json=REVIEW, headers=headers)
        after = FakeRedis(server=server).get(f"aaa:budget:pay-ci:{_today()}")
    assert first.status_code == again.status_code == 202
    assert again.json() == {"job_id": first.json()["job_id"], "status": "done"}
    assert sum(len(llm.requests) > 0 for llm in llms) == 1  # the model was asked once
    assert after == budget  # the repeat reserved nothing


def test_the_same_key_of_another_team_is_another_job(tmp_path):
    with app_client(tmp_path) as (c, app):
        app.dependency_overrides[get_llm] = review_llm
        ours = c.post(
            "/v1/reviews", json=REVIEW, headers={**KEY, "Idempotency-Key": "k"}
        )
        theirs = c.post(
            "/v1/reviews", json=REVIEW, headers={**DEMO_KEY, "Idempotency-Key": "k"}
        )
        poll(c, ours.json()["job_id"])
        poll(c, theirs.json()["job_id"], headers=DEMO_KEY)
    assert ours.status_code == theirs.status_code == 202
    assert ours.json()["job_id"] != theirs.json()["job_id"]


def test_a_review_without_the_header_works_as_before(tmp_path):
    with app_client(tmp_path) as (c, app):
        app.dependency_overrides[get_llm] = review_llm
        a = c.post("/v1/reviews", json=REVIEW, headers=KEY).json()["job_id"]
        poll(c, a)
        b = c.post("/v1/reviews", json=REVIEW, headers=KEY).json()["job_id"]
        assert poll(c, b)["status"] == "done"
    assert a != b


@pytest.mark.parametrize(
    "value", ["", "a" * 65, "has space", "ключ".encode(), "a/b", "a.b"]
)
def test_a_malformed_key_is_422(tmp_path, value):
    with app_client(tmp_path) as (c, app):
        app.dependency_overrides[get_llm] = review_llm
        r = c.post(
            "/v1/reviews", json=REVIEW, headers={**KEY, "Idempotency-Key": value}
        )
    assert r.status_code == 422


def test_the_longest_key_is_accepted(tmp_path):
    with app_client(tmp_path) as (c, app):
        app.dependency_overrides[get_llm] = review_llm
        r = c.post(
            "/v1/reviews",
            json=REVIEW,
            headers={**KEY, "Idempotency-Key": "A-z_9" + "x" * 59},
        )
        poll(c, r.json()["job_id"])
    assert r.status_code == 202


def test_a_refused_first_review_takes_its_mark_away(tmp_path):
    # the budget is spent: the first is refused; a retry with the same key is admitted, not
    # pointed at a job that was never made
    server = FakeServer()
    r = FakeRedis(server=server)
    r.set(f"aaa:budget:pay-ci:{_today()}", 10**9)
    headers = {**KEY, "Idempotency-Key": "retry-me"}
    with app_client(tmp_path, redis=FakeAsyncRedis(server=server)) as (c, app):
        app.dependency_overrides[get_llm] = review_llm
        refused = c.post("/v1/reviews", json=REVIEW, headers=headers)
        assert r.get("aaa:idem:payments:retry-me") is None
        r.delete(f"aaa:budget:pay-ci:{_today()}")
        retried = c.post("/v1/reviews", json=REVIEW, headers=headers)
        poll(c, retried.json()["job_id"])
    assert refused.status_code == 429
    assert retried.status_code == 202
    assert r.get("aaa:idem:payments:retry-me").decode() == retried.json()["job_id"]


def test_redis_down_at_the_mark_is_503(tmp_path):
    class NoMark(FakeAsyncRedis):
        async def set(self, *args, **kwargs):
            raise RedisConnectionError("Redis went away")

    with app_client(tmp_path, redis=NoMark()) as (c, app):
        app.dependency_overrides[get_llm] = review_llm
        r = c.post("/v1/reviews", json=REVIEW, headers={**KEY, "Idempotency-Key": "k"})
    assert r.status_code == 503 and r.json()["error"]["code"] == "not_ready"
    assert r.headers["Retry-After"]


def _today() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


# patch 40.24: the last review of an architecture -----------------------------------------------------
# A job that ends `done` points `aaa:review:<team>:<architecture id>` at itself, kept as long as its
# record; `GET /v1/architectures/{id}/review` reads it. A failed job leaves the pointer alone.


async def test_a_done_job_points_its_team_and_architecture_at_itself():
    js, server = jobs(ttl_s=120)
    job = await js.submit(
        PAY, "lakehouse-iceberg", lambda: asyncio.sleep(0, response()), job_id="x"
    )
    await wait_for(lambda: js.running == 0 and js.queued == 0)
    r = FakeRedis(server=server)
    pointer = "aaa:review:payments:lakehouse-iceberg"
    assert r.get(pointer).decode() == job.id
    assert 0 < r.ttl(pointer) <= 120
    # one transaction, one expiry: the pointer never outlives its record (review of 40.24, M4)
    assert r.ttl(pointer) == r.ttl(_key(job.id))
    latest = await js.latest("payments", "lakehouse-iceberg")
    assert (latest.id, latest.status, latest.result.answer) == ("x", "done", "ok")
    await js.close()


async def test_a_failed_job_writes_no_pointer_and_keeps_the_last_done_one():
    js, _ = jobs()

    async def busy():
        raise ApiError(503, "busy", "4 requests are running", retry_after=5)

    await js.submit(PAY, "lakehouse-iceberg", busy, job_id="failed-first")
    await wait_for(lambda: js.running == 0 and js.queued == 0)
    assert await js.latest("payments", "lakehouse-iceberg") is None
    await js.submit(
        PAY, "lakehouse-iceberg", lambda: asyncio.sleep(0, response()), job_id="done"
    )
    await wait_for(lambda: js.running == 0 and js.queued == 0)
    await js.submit(PAY, "lakehouse-iceberg", busy, job_id="failed-after")
    await wait_for(lambda: js.running == 0 and js.queued == 0)
    assert (await js.latest("payments", "lakehouse-iceberg")).id == "done"
    await js.close()


async def test_a_later_done_job_replaces_the_pointer_and_architectures_stay_apart():
    js, _ = jobs()
    for job_id, arch in (("a1", "lakehouse-iceberg"), ("b1", "streaming-ingest")):
        await js.submit(PAY, arch, lambda: asyncio.sleep(0, response()), job_id=job_id)
        await wait_for(lambda: js.running == 0 and js.queued == 0)
    await js.submit(
        PAY, "lakehouse-iceberg", lambda: asyncio.sleep(0, response()), job_id="a2"
    )
    await wait_for(lambda: js.running == 0 and js.queued == 0)
    assert (await js.latest("payments", "lakehouse-iceberg")).id == "a2"
    assert (await js.latest("payments", "streaming-ingest")).id == "b1"
    await js.close()


async def test_the_last_review_of_another_team_or_of_an_unknown_architecture_is_none():
    js, _ = jobs()
    await js.submit(
        PAY, "lakehouse-iceberg", lambda: asyncio.sleep(0, response()), job_id="x"
    )
    await wait_for(lambda: js.running == 0 and js.queued == 0)
    assert await js.latest("data-platform", "lakehouse-iceberg") is None
    assert await js.latest("payments", "streaming-ingest") is None
    await js.close()


async def test_a_pointer_whose_record_is_gone_or_another_teams_is_none():
    js, server = jobs()
    r = FakeRedis(server=server)
    r.set("aaa:review:payments:lakehouse-iceberg", "gone")
    assert await js.latest("payments", "lakehouse-iceberg") is None
    other = Job(
        id="theirs",
        key_name="demo",
        team="data-platform",
        architecture_id="lakehouse-iceberg",
        status="done",
        created_at=datetime.now(UTC),
        result=response(),
    )
    r.set(_key("theirs"), other.model_dump_json())
    r.set("aaa:review:payments:lakehouse-iceberg", "theirs")
    assert await js.latest("payments", "lakehouse-iceberg") is None
    await js.close()


def test_the_last_review_route_returns_the_done_job(tmp_path):
    with app_client(tmp_path) as (c, app):
        app.dependency_overrides[get_llm] = review_llm
        job_id = c.post("/v1/reviews", json=REVIEW, headers=KEY).json()["job_id"]
        poll(c, job_id)
        r = c.get("/v1/architectures/lakehouse-iceberg/review", headers=KEY)
    assert r.status_code == 200
    job = r.json()
    assert (job["id"], job["status"], job["architecture_id"]) == (
        job_id,
        "done",
        "lakehouse-iceberg",
    )
    assert job["result"]["answer"] == "Reliability: back up the tables [S1]."
    assert job["finished_at"]


def test_no_review_yet_and_another_teams_review_are_404(tmp_path):
    with app_client(tmp_path) as (c, app):
        none_yet = c.get("/v1/architectures/lakehouse-iceberg/review", headers=KEY)
        app.dependency_overrides[get_llm] = review_llm
        job_id = c.post("/v1/reviews", json=REVIEW, headers=KEY).json()["job_id"]
        poll(c, job_id)
        other = c.get("/v1/architectures/lakehouse-iceberg/review", headers=DEMO_KEY)
    for r in (none_yet, other):
        assert r.status_code == 404
        assert r.json()["error"]["code"] == "not_found"
        assert r.json()["error"]["message"] == (
            "no finished review of lakehouse-iceberg for your team; "
            "a review is kept for 24 h"
        )


@pytest.mark.parametrize("arch_id", ["A", "ab", "Lakehouse", "a" * 41, "a_b_c"])
def test_a_bad_architecture_id_of_the_last_review_is_422(tmp_path, arch_id):
    with app_client(tmp_path) as (c, _a):
        r = c.get(f"/v1/architectures/{arch_id}/review", headers=KEY)
    assert r.status_code == 422


def test_the_last_review_with_redis_down_is_503(tmp_path):
    class NoPointer(FakeAsyncRedis):
        async def get(self, name, *args, **kwargs):
            if str(name).startswith("aaa:review:"):
                raise RedisConnectionError("Redis went away")
            return await super().get(name, *args, **kwargs)

    with app_client(tmp_path, redis=NoPointer()) as (c, _a):
        r = c.get("/v1/architectures/lakehouse-iceberg/review", headers=KEY)
    assert r.status_code == 503 and r.json()["error"]["code"] == "not_ready"
    assert r.headers["Retry-After"]


def test_the_last_review_needs_a_key(tmp_path):
    with app_client(tmp_path, demo=False) as (c, _a):
        r = c.get("/v1/architectures/lakehouse-iceberg/review")
    assert r.status_code == 401


async def test_a_pointer_to_a_failed_job_or_to_another_architecture_is_none():
    # review of 40.24, M3: the two guards of `latest` beyond the team
    js, server = jobs()
    r = FakeRedis(server=server)
    for job_id, status, arch in (
        ("failed", "failed", "lakehouse-iceberg"),
        ("elsewhere", "done", "streaming-ingest"),
    ):
        planted = Job(
            id=job_id,
            key_name="pay-ci",
            team="payments",
            architecture_id=arch,
            status=status,
            created_at=datetime.now(UTC),
            result=response() if status == "done" else None,
        )
        r.set(_key(job_id), planted.model_dump_json())
        r.set("aaa:review:payments:lakehouse-iceberg", job_id)
        assert await js.latest("payments", "lakehouse-iceberg") is None
    await js.close()


async def test_a_job_keeps_the_hash_of_the_architecture_it_was_posted_for():
    js, _ = jobs()
    job = await js.submit(
        PAY,
        "lakehouse-iceberg",
        lambda: asyncio.sleep(0, response()),
        job_id="x",
        architecture_hash="h1",
    )
    assert job.architecture_hash == "h1"
    await wait_for(lambda: js.running == 0 and js.queued == 0)
    assert (await js.latest("payments", "lakehouse-iceberg")).architecture_hash == "h1"
    await js.close()


def test_a_job_record_from_before_the_hash_still_reads():
    old = {
        "id": "x",
        "key_name": "pay-ci",
        "team": "payments",
        "architecture_id": "lakehouse-iceberg",
        "status": "done",
        "created_at": "2026-12-12T05:40:10+00:00",
    }
    assert Job.model_validate(old).architecture_hash is None


# the review of patch 40.24, I1: the page says when the architecture changed after its review


def test_a_review_records_the_hash_and_its_last_review_is_unchanged(tmp_path):
    with app_client(tmp_path) as (c, app):
        app.dependency_overrides[get_llm] = review_llm
        job_id = c.post("/v1/reviews", json=REVIEW, headers=KEY).json()["job_id"]
        job = poll(c, job_id)
        last = c.get("/v1/architectures/lakehouse-iceberg/review", headers=KEY).json()
    assert job["architecture_hash"] == canonical_hash(LAKEHOUSE)
    assert last["architecture_hash"] == canonical_hash(LAKEHOUSE)
    assert last["architecture_changed"] is False


def _review_then(tmp_path, monkeypatch, now) -> dict:
    """A review of lakehouse-iceberg, then its last review with the registry answering `now`."""
    with app_client(tmp_path) as (c, app):
        app.dependency_overrides[get_llm] = review_llm
        poll(c, c.post("/v1/reviews", json=REVIEW, headers=KEY).json()["job_id"])

        async def current(_team, _architecture_id, *, timeout):
            if isinstance(now, Exception):
                raise now
            return now

        monkeypatch.setattr("src.api.routes.reviews.current_hash", current)
        r = c.get("/v1/architectures/lakehouse-iceberg/review", headers=KEY)
    assert r.status_code == 200
    return r.json()


@pytest.mark.parametrize(
    ("now", "changed"),
    [
        ("another-hash", True),  # edited after the review (`PUT`)
        (None, True),  # no longer in the registry, or no valid architecture any more
        (ApiError(503, "busy", "the registry does not answer"), None),  # cannot tell
    ],
)
def test_the_last_review_says_whether_the_architecture_changed(
    tmp_path, monkeypatch, now, changed
):
    last = _review_then(tmp_path, monkeypatch, now)
    assert last["architecture_changed"] is changed
    assert last["result"]["answer"] == "Reliability: back up the tables [S1]."


def test_a_review_posted_while_the_registry_is_silent_has_no_hash(
    tmp_path, monkeypatch
):
    async def silent(_team, _architecture_id, *, timeout):
        raise ApiError(503, "busy", "the registry does not answer")

    monkeypatch.setattr("src.api.routes.reviews.current_hash", silent)
    with app_client(tmp_path) as (c, app):
        app.dependency_overrides[get_llm] = review_llm
        r = c.post("/v1/reviews", json=REVIEW, headers=KEY)
        job = poll(c, r.json()["job_id"])
        last = c.get("/v1/architectures/lakehouse-iceberg/review", headers=KEY).json()
    assert (
        r.status_code == 202 and job["status"] == "done"
    )  # the review is not held back
    assert job["architecture_hash"] is None
    assert last["architecture_changed"] is None  # nothing to compare with


@pytest.mark.parametrize(
    ("ttl", "said"),
    [(86400, "24 h"), (5400, "90 min"), (3600, "1 h"), (90, "90 s"), (45, "45 s")],
)
def test_how_long_a_review_is_kept_is_said_without_rounding(ttl, said):
    # review of 40.24, M5: 5400 s was "1 h"
    assert kept_for(ttl) == said
