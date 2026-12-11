"""The answer cache (spec §8 "Cache", Task 32.3)."""

import dataclasses
import json
import logging
import shutil
from datetime import UTC, datetime

import pytest
from fakeredis import FakeAsyncRedis, FakeRedis, FakeServer
from redis.exceptions import ConnectionError as RedisConnectionError

from src.agent.config import load_agent_config
from src.agent.faults import parse_faults
from src.agent.recording import NOTHING
from src.api.cache import (
    AnswerCache,
    bump_state,
    cache_key,
    corpus_hash,
    normalise,
    state_version,
    team_files_hash,
)
from src.api.deps import get_llm
from src.api.runs import RunSlots, Teams
from src.api.seed import SEED_DIR
from tests.agent_fixtures import FakeLLM, turn
from tests.api_fixtures import (
    KEY,
    PAY,
    app_client,
    resources,
    search_turn,
    settings,
    test_index,
)
from tests.test_api_stream import parse

QUESTION = {"question": "How do I back up DynamoDB?"}
AGENT = load_agent_config()
PARTS = {
    "team": "payments",
    "question": "How do I back up DynamoDB?",
    "agent": AGENT,
    "corpus_hash": "c1",
    "files_hash": "f1",
    "seed_hash": "s1",
    "state_version": 0,
}


# the key ------------------------------------------------------------------------------------------


def test_whitespace_and_case_do_not_change_the_key():
    assert (
        normalise("  How do I\n back up   DynamoDB? ") == "how do i back up dynamodb?"
    )
    other = {**PARTS, "question": "how do I back up\tdynamodb?  "}
    assert cache_key(**PARTS) == cache_key(**other)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("team", "data-platform"),
        ("model", "claude-sonnet-5-5"),
        ("effort", "high"),
        ("prompt_version", "v2"),
        ("tools_version", "v0"),
        ("k", 99),
        ("corpus_hash", "c2"),
        ("files_hash", "f2"),
        ("seed_hash", "s2"),
        ("state_version", 1),
    ],
)
def test_each_part_of_the_key_changes_it(field, value):
    if field in ("model", "effort", "prompt_version", "tools_version", "k"):
        changed = {**PARTS, "agent": AGENT.model_copy(update={field: value})}
    else:
        changed = {**PARTS, field: value}
    assert cache_key(**changed) != cache_key(**PARTS)


def test_the_key_is_a_hash_that_names_no_question():
    key = cache_key(**PARTS)
    assert len(key) == 64 and "dynamodb" not in key


def test_the_team_files_hash_follows_the_architecture_files(tmp_path):
    (tmp_path / "payments").mkdir()
    (tmp_path / "payments" / "a.json").write_text('{"x": 1}')
    first = team_files_hash("payments", tmp_path)
    (tmp_path / "payments" / "a.json").write_text('{"x": 2}')
    assert first != team_files_hash("payments", tmp_path)
    assert team_files_hash("payments", tmp_path) == team_files_hash(
        "payments", tmp_path
    )


def _registry(tmp_path):
    (tmp_path / "r" / "payments").mkdir(parents=True)
    (tmp_path / "r" / "payments" / "a.json").write_text('{"x": 1}')
    return tmp_path / "r", tmp_path / "a"


def test_the_team_files_hash_is_unchanged_without_added_files(tmp_path):  # 40.13
    registry, added = _registry(tmp_path)
    shipped = team_files_hash("payments", registry)
    assert team_files_hash("payments", registry, added) == shipped  # no folder
    (added / "payments").mkdir(parents=True)
    assert team_files_hash("payments", registry, added) == shipped  # an empty one


def test_the_team_files_hash_follows_the_added_files(tmp_path):  # 40.13
    registry, added = _registry(tmp_path)
    (added / "payments").mkdir(parents=True)
    before = team_files_hash("payments", registry, added)
    (added / "payments" / "x.json").write_text('{"y": 1}')
    one = team_files_hash("payments", registry, added)
    (added / "payments" / "x.json").write_text('{"y": 2}')
    two = team_files_hash("payments", registry, added)
    assert len({before, one, two}) == 3


def test_another_teams_added_file_does_not_move_the_hash(tmp_path):  # 40.13
    registry, added = _registry(tmp_path)
    before = team_files_hash("payments", registry, added)
    (added / "data-platform").mkdir(parents=True)
    (added / "data-platform" / "x.json").write_text('{"y": 1}')
    assert team_files_hash("payments", registry, added) == before


def test_the_corpus_hash_follows_the_indexed_chunks():
    index = test_index()
    first = corpus_hash(index)
    index.chunks = index.chunks[:-1]
    assert len(first) == 64 and corpus_hash(index) != first


async def test_the_state_version_starts_at_zero_and_bumps():
    r = FakeAsyncRedis()
    assert await state_version(r, "payments") == 0
    assert await bump_state(r, "payments") == 1
    assert await state_version(r, "payments") == 1
    assert await state_version(r, "data-platform") == 0


# the store ----------------------------------------------------------------------------------------


async def test_an_entry_past_its_ttl_is_a_miss_but_found_when_stale_is_allowed():
    cache = AnswerCache(FakeAsyncRedis(), ttl_s=60, stale_s=600)
    await cache.put("k", {"answer": "A"}, now=1000.0)
    fresh = await cache.get("k", now=1030.0)
    assert fresh.body == {"answer": "A"} and fresh.age_s == 30 and not fresh.stale
    assert await cache.get("k", now=1061.0) is None
    stale = await cache.get("k", allow_stale=True, now=1061.0)
    assert stale.stale and stale.age_s == 61


async def test_an_entry_is_kept_for_ttl_plus_stale_only():
    r = FakeAsyncRedis()
    await AnswerCache(r, ttl_s=60, stale_s=600).put("k", {"a": 1}, now=1000.0)
    assert 600 < await r.ttl("aaa:cache:k") <= 660


# through the API ----------------------------------------------------------------------------------


def _client(tmp_path, server, *turns, **fields):
    cm = app_client(tmp_path, redis=FakeAsyncRedis(server=server), **fields)
    client, app = cm.__enter__()
    model = FakeLLM(*turns)
    app.dependency_overrides[get_llm] = lambda: model
    return cm, client, model


def _cache_keys(server) -> list:
    return FakeRedis(server=server).keys("aaa:cache:*")


def test_the_second_identical_question_is_a_hit_and_calls_no_model(tmp_path):
    server = FakeServer()
    cm, c, model = _client(tmp_path, server, search_turn(), turn("Use backups [S1]."))
    first = c.post("/v1/ask", json=QUESTION, headers=KEY).json()
    calls = len(model.requests)
    second_r = c.post(
        "/v1/ask", json={"question": "  how do i back up dynamodb? "}, headers=KEY
    )
    cm.__exit__(None, None, None)
    second = second_r.json()
    assert len(model.requests) == calls  # no model call for the hit
    assert first["cached"] is False and second["cached"] is True
    assert second["answer"] == first["answer"] and second["sources"] == first["sources"]
    assert second["cost_usd"] == 0 and second["usage"] == {
        "input_tokens": 0,
        "output_tokens": 0,
        "steps": 0,
    }
    assert second["trace_id"] == second_r.headers["X-Trace-Id"] != first["trace_id"]
    assert second["cached_age_s"] is not None and second["cached_age_s"] >= 0
    lines = [json.loads(x) for x in (tmp_path / "traces" / "api.jsonl").open()]
    assert lines[1]["stop"] == "answer" and lines[1]["totals"]["cached"] is True
    assert lines[1]["model_calls"] == []


def test_a_cache_hit_spends_nothing(tmp_path):  # listed in Task 32.2
    from tests.test_api_limits import _spent_today

    server = FakeServer()
    cm, c, _model = _client(tmp_path, server, search_turn(), turn("Use backups [S1]."))
    first = c.post("/v1/ask", json=QUESTION, headers=KEY).json()
    spent = _spent_today(server)
    c.post("/v1/ask", json=QUESTION, headers=KEY)
    cm.__exit__(None, None, None)
    assert spent == round(first["cost_usd"] * 1_000_000)
    assert _spent_today(server) == spent  # the hit's reservation was given back whole


def test_a_hit_counts_against_the_rate_limit(tmp_path):
    server = FakeServer()
    cm, c, _model = _client(tmp_path, server, search_turn(), turn("Use backups [S1]."))
    c.post("/v1/ask", json=QUESTION, headers=KEY)
    c.post("/v1/ask", json=QUESTION, headers=KEY)
    cm.__exit__(None, None, None)
    [counter] = FakeRedis(server=server).keys("aaa:rl:pay-ci:*")
    assert int(FakeRedis(server=server).get(counter)) == 2


def test_the_stream_serves_a_hit_as_done_with_no_token(tmp_path):
    server = FakeServer()
    cm, c, model = _client(tmp_path, server, search_turn(), turn("Use backups [S1]."))
    c.post("/v1/ask", json=QUESTION, headers=KEY)
    calls = len(model.requests)
    r = c.post("/v1/ask/stream", json=QUESTION, headers=KEY)
    cm.__exit__(None, None, None)
    events = parse(r.text)
    assert [e.event for e in events] == ["done"]
    assert events[0].data["cached"] is True and len(model.requests) == calls


def test_another_team_does_not_get_the_answer(tmp_path):
    server = FakeServer()
    cm, c, model = _client(tmp_path, server, search_turn(), turn("Use backups [S1]."))
    c.post("/v1/ask", json=QUESTION, headers=KEY)  # payments
    calls = len(model.requests)
    other = c.post(
        "/v1/ask", json=QUESTION
    ).json()  # no key: the demo key, data-platform
    cm.__exit__(None, None, None)
    assert other["cached"] is False and len(model.requests) > calls


def test_a_new_prompt_version_misses_a_warm_cache(tmp_path):
    server = FakeServer()
    s = settings(tmp_path)
    cm, c, _m = _client(tmp_path, server, search_turn(), turn("Use backups [S1]."))
    c.post("/v1/ask", json=QUESTION, headers=KEY)
    cm.__exit__(None, None, None)
    older = dataclasses.replace(
        s, agent=s.agent.model_copy(update={"prompt_version": "v2"})
    )
    cm, c, model = _client(
        tmp_path, server, search_turn(), turn("Use backups [S1]."), settings=older
    )
    r = c.post("/v1/ask", json=QUESTION, headers=KEY).json()
    cm.__exit__(None, None, None)
    assert r["cached"] is False and model.requests


def test_a_restart_of_the_sandbox_misses_its_old_answers(tmp_path):
    server = FakeServer()
    cm, c, _m = _client(tmp_path, server, search_turn(), turn("Use backups [S1]."))
    c.post("/v1/ask", json=QUESTION)  # the demo key: the sandbox team
    cm.__exit__(None, None, None)
    FakeRedis(server=server).incr("aaa:state:data-platform")  # what the next start does
    cm, c, model = _client(tmp_path, server, search_turn(), turn("Use backups [S1]."))
    r = c.post("/v1/ask", json=QUESTION).json()
    cm.__exit__(None, None, None)
    assert r["cached"] is False and model.requests


def _never_cached(tmp_path, case):
    server = FakeServer()
    s = settings(tmp_path)
    turns = [search_turn(), turn("Use backups [S1].")]
    fields = {}
    question = QUESTION
    if case == "partial":  # the step limit stops the run before an answer
        limits = s.agent.limits.model_copy(update={"max_steps": 1})
        fields["settings"] = dataclasses.replace(
            s, agent=s.agent.model_copy(update={"limits": limits})
        )
    elif case == "error":
        turns = [RuntimeError("the model failed")]
    elif (
        case == "wrote"
    ):  # a tool with a side effect was called (refused under read_only)
        turns = [
            turn(tool_uses=[("remember", {"key": "region", "value": "eu-west-2"})]),
            turn("Noted."),
        ]
    elif case == "fault_set":
        fields["settings"] = dataclasses.replace(s, faults=parse_faults("duplicate"))
    elif case == "asked_to_record":
        # patch 34.1: the model answered a request to record without calling the tool. The same
        # request sent again must reach the model, not replay "nothing was recorded" for the TTL
        question = {"question": "Record the backup finding for lakehouse-iceberg."}
        turns = [turn("I can record it if you ask.")]
    cm, c, _model = _client(tmp_path, server, *turns, **fields)
    r = c.post("/v1/ask", json=question, headers=KEY)
    cm.__exit__(None, None, None)
    return r, server


@pytest.mark.parametrize(
    "case", ["partial", "error", "wrote", "fault_set", "asked_to_record"]
)
def test_what_is_never_cached(tmp_path, case):
    r, server = _never_cached(tmp_path, case)
    assert r.status_code == 200
    assert _cache_keys(server) == []


def test_a_complete_answer_is_cached(tmp_path):  # the control of the test above
    server = FakeServer()
    cm, c, _m = _client(tmp_path, server, search_turn(), turn("Use backups [S1]."))
    c.post("/v1/ask", json=QUESTION, headers=KEY)
    cm.__exit__(None, None, None)
    assert len(_cache_keys(server)) == 1


def test_cache_off_in_the_environment_neither_reads_nor_writes(tmp_path):
    server = FakeServer()
    off = dataclasses.replace(settings(tmp_path), cache_enabled=False)
    cm, c, model = _client(
        tmp_path, server, search_turn(), turn("Use backups [S1]."), settings=off
    )
    c.post("/v1/ask", json=QUESTION, headers=KEY)
    calls = len(model.requests)
    r = c.post("/v1/ask", json=QUESTION, headers=KEY).json()
    cm.__exit__(None, None, None)
    assert r["cached"] is False and len(model.requests) == 2 * calls
    assert _cache_keys(server) == []


class DiesAfterTheAdmission(FakeAsyncRedis):
    """The admission's three pipelines work; every later command fails.

    The three: the bucket of every route (patch 40.4), the rate limit, the reservation.
    """

    pipelines = 0

    def pipeline(self, *args, **kwargs):
        self.pipelines += 1
        if self.pipelines > 3:  # the settlement's INCRBY + EXPIRE
            raise RedisConnectionError("Redis went away")
        return super().pipeline(*args, **kwargs)

    async def get(self, *args, **kwargs):
        raise RedisConnectionError("Redis went away")

    async def set(self, *args, **kwargs):
        raise RedisConnectionError("Redis went away")

    async def incrby(self, *args, **kwargs):
        raise RedisConnectionError("Redis went away")


def test_redis_dying_after_the_admission_still_answers(
    tmp_path, caplog
):  # Review Focus 3
    with (
        caplog.at_level(logging.WARNING),
        app_client(tmp_path, redis=DiesAfterTheAdmission(server=FakeServer())) as (
            c,
            app,
        ),
    ):
        app.dependency_overrides[get_llm] = lambda: FakeLLM(
            search_turn(), turn("Use backups [S1].")
        )
        r = c.post("/v1/ask", json=QUESTION, headers=KEY)
    assert r.status_code == 200 and r.json()["answer"] == "Use backups [S1]."
    text = caplog.text
    assert "cache" in text and "not settled" in text


def test_a_hit_takes_no_run_slot(tmp_path):
    server = FakeServer()
    cm, c, _m = _client(tmp_path, server, search_turn(), turn("Use backups [S1]."))
    c.post("/v1/ask", json=QUESTION, headers=KEY)
    cm.__exit__(None, None, None)
    # no slot at all: a miss would be 503 busy, a hit is served without one
    cm, c, _m = _client(tmp_path, server, turn("x"), slots=RunSlots(0, 0.01))
    r = c.post("/v1/ask", json=QUESTION, headers=KEY)
    cm.__exit__(None, None, None)
    assert r.status_code == 200 and r.json()["cached"] is True


# review fixes ---------------------------------------------------------------------------------------


def _warm(tmp_path, server):
    """One answered question of pay-ci: the cache holds its entry."""
    cm, c, _m = _client(tmp_path, server, search_turn(), turn("Use backups [S1]."))
    c.post("/v1/ask", json=QUESTION, headers=KEY)
    cm.__exit__(None, None, None)


# the response fields of an entry (CACHED_FIELDS), as format 1 stored them
ANSWERED = {"answer": "A", "sources": [], "stop": "answer", "partial": False}


def test_an_entry_holds_the_runs_labels_and_architectures_out_of_the_response(
    tmp_path,
):  # step 41, design §5.3
    server = FakeServer()
    cm, c, _m = _client(tmp_path, server, search_turn(), turn("Use backups [S1]."))
    first = c.post("/v1/ask", json=QUESTION, headers=KEY).json()
    second = c.post("/v1/ask", json=QUESTION, headers=KEY).json()
    cm.__exit__(None, None, None)
    [key] = _cache_keys(server)
    body = json.loads(FakeRedis(server=server).get(key))["body"]
    assert set(body) == {*ANSWERED, "labels", "architectures"}
    assert body["labels"]["S1"] == "wa-reliability#0000" and len(body["labels"]) == 5
    assert body["architectures"] == {}
    assert second["cached"] is True
    for response in (first, second):
        assert "labels" not in response and "architectures" not in response


def test_an_entry_of_the_old_format_is_a_miss(tmp_path, monkeypatch):  # step 41
    server = FakeServer()
    monkeypatch.setattr("src.api.cache.CACHE_FORMAT", 1)
    # an entry under the key of format 1, its body complete: only the key can make it a miss
    _warm(tmp_path, server)
    [old] = _cache_keys(server)
    monkeypatch.undo()
    cm, c, model = _client(tmp_path, server, search_turn(), turn("Use backups [S1]."))
    r = c.post("/v1/ask", json=QUESTION, headers=KEY)
    cm.__exit__(None, None, None)
    assert r.status_code == 200 and r.json()["cached"] is False and model.requests
    # the answer is stored again under the key of the current format, next to the old one
    keys = _cache_keys(server)
    assert len(keys) == 2 and old in keys


@pytest.mark.parametrize(
    "entry",
    [
        "not json",
        json.dumps({"body": {"answer": "A"}}),  # no "at"
        json.dumps(
            {"at": 1.0e12, "body": {"answer": "A", "sources": "x"}}
        ),  # old schema
        # step 41: a body without the run's labels and architectures, or with them misshapen
        json.dumps({"at": 1.0e12, "body": {**ANSWERED}}),
        json.dumps(
            {
                "at": 1.0e12,
                "body": {**ANSWERED, "labels": {"x": 1}, "architectures": {}},
            }
        ),
        json.dumps(
            {
                "at": 1.0e12,
                "body": {**ANSWERED, "labels": {}, "architectures": ["a"]},
            }
        ),
    ],
)
def test_a_corrupt_entry_is_a_miss_not_a_500(tmp_path, entry, caplog):  # review I1
    server = FakeServer()
    _warm(tmp_path, server)
    sync = FakeRedis(server=server)
    [key] = sync.keys("aaa:cache:*")
    sync.set(key, entry)
    with caplog.at_level(logging.WARNING):
        cm, c, model = _client(
            tmp_path, server, search_turn(), turn("Use backups [S1].")
        )
        r = c.post("/v1/ask", json=QUESTION, headers=KEY)
        cm.__exit__(None, None, None)
    assert r.status_code == 200 and r.json()["cached"] is False and model.requests
    assert "cache" in caplog.text


def test_the_key_carries_the_entry_format(monkeypatch):  # review I1
    before = cache_key(**PARTS)
    monkeypatch.setattr("src.api.cache.CACHE_FORMAT", 99)
    assert cache_key(**PARTS) != before


def test_a_hit_is_served_when_the_daily_budget_is_spent(tmp_path):  # review M3, spec §8
    from tests.test_api_limits import _spent_today

    server = FakeServer()
    _warm(tmp_path, server)
    key = f"aaa:budget:pay-ci:{datetime.now(UTC).date().isoformat()}"
    FakeRedis(server=server).set(key, 1_000_000)  # pay-ci's $1.00 of today, all spent
    cm, c, _m = _client(tmp_path, server, turn("never asked"))
    r = c.post("/v1/ask", json=QUESTION, headers=KEY)
    cm.__exit__(None, None, None)
    assert r.status_code == 200 and r.json()["cached"] is True
    assert _spent_today(server) == 1_000_000


async def test_a_hit_reserves_nothing(tmp_path):  # review M3
    from src.api.runs import admit

    server = FakeServer()
    _warm(tmp_path, server)
    res = resources(tmp_path, llm=object(), redis=FakeAsyncRedis(server=server))
    adm = await admit(
        QUESTION["question"], PAY, res=res, endpoint="/v1/ask", use_cache=True
    )
    await res.teams.close()
    assert adm.cached is not None and adm.reservation is None


async def test_a_job_never_reads_the_cache(
    tmp_path,
):  # reviews are never cached (spec §8)
    from src.api.runs import admit

    server = FakeServer()
    _warm(tmp_path, server)
    res = resources(tmp_path, llm=object(), redis=FakeAsyncRedis(server=server))
    adm = await admit(QUESTION["question"], PAY, res=res, endpoint="job")
    await res.teams.close()
    assert adm.cached is None and adm.reservation is not None


def test_an_unreadable_architecture_file_skips_the_cache(
    tmp_path, monkeypatch, caplog
):  # M2
    def unreadable(*_args):
        raise PermissionError("the file is only in the cloud")

    monkeypatch.setattr("src.api.runs.team_files_hash", unreadable)
    server = FakeServer()
    with caplog.at_level(logging.WARNING):
        cm, c, _m = _client(tmp_path, server, search_turn(), turn("Use backups [S1]."))
        r = c.post("/v1/ask", json=QUESTION, headers=KEY)
        cm.__exit__(None, None, None)
    assert r.status_code == 200 and r.json()["answer"] == "Use backups [S1]."
    assert "cache" in caplog.text and _cache_keys(server) == []


def test_the_seed_is_hashed_once_when_it_is_applied(tmp_path):  # review M1
    seeds = tmp_path / "seeds"
    shutil.copytree(SEED_DIR, seeds)
    teams = Teams(settings(tmp_path), seed_dir=seeds)
    first = teams.seed_hash("payments")
    (seeds / "payments.json").write_text(
        (seeds / "payments.json").read_text().replace("}", " }", 1)
    )
    assert (
        teams.seed_hash("payments") == first
    )  # the store still holds the seed of the start


class SetFails(FakeAsyncRedis):
    async def set(self, *args, **kwargs):
        raise RedisConnectionError("Redis went away")


def test_a_failed_cache_write_is_logged_and_the_answer_returned(tmp_path, caplog):  # M8
    with (
        caplog.at_level(logging.WARNING),
        app_client(tmp_path, redis=SetFails(server=FakeServer())) as (c, app),
    ):
        app.dependency_overrides[get_llm] = lambda: FakeLLM(
            search_turn(), turn("Use backups [S1].")
        )
        r = c.post("/v1/ask", json=QUESTION, headers=KEY)
    assert r.status_code == 200 and r.json()["answer"] == "Use backups [S1]."
    assert "not written to the cache" in caplog.text


def test_the_trace_of_a_hit_names_the_configuration(tmp_path):  # review M7
    server = FakeServer()
    _warm(tmp_path, server)
    cm, c, _m = _client(tmp_path, server, turn("never asked"))
    c.post("/v1/ask", json=QUESTION, headers=KEY)
    cm.__exit__(None, None, None)
    hit = [json.loads(x) for x in (tmp_path / "traces" / "api.jsonl").open()][-1]
    assert hit["totals"]["cached"] is True
    for field in ("model", "effort", "prompt_version", "tools_version"):
        assert hit[field] == getattr(AGENT, field)


# review of patch 34.1, finding 6 -------------------------------------------------------------------

RECORD_IT = {"question": "Record the backup finding for lakehouse-iceberg."}


def test_a_question_that_only_mentions_a_record_is_cached(tmp_path):
    # "record" the noun: the answer gets the report's true line, and it is still a question
    server = FakeServer()
    cm, c, model = _client(
        tmp_path, server, search_turn(), turn("An alias record points at it [S1].")
    )
    question = {"question": "What is a Route 53 alias record?"}
    first = c.post("/v1/ask", json=question, headers=KEY).json()
    second = c.post("/v1/ask", json=question, headers=KEY).json()
    cm.__exit__(None, None, None)
    assert first["answer"].endswith(NOTHING)
    assert second["cached"] is True and second["answer"] == first["answer"]
    assert (
        len(model.requests) == 2
    )  # the search and the answer of the first request only


def test_a_request_to_record_never_reads_the_cache(tmp_path, monkeypatch):
    # an entry written before the rule existed (here: with the rule switched off) must not answer
    # a request to act for the rest of its TTL
    server = FakeServer()
    cm, c, model = _client(tmp_path, server, turn("I can record it if you ask."))
    with monkeypatch.context() as before_the_rule:
        for name in ("asks_to_record", "requests_a_record"):
            before_the_rule.setattr(
                f"src.api.runs.{name}", lambda _q: False, raising=False
            )
        c.post("/v1/ask", json=RECORD_IT, headers=KEY)
    assert len(_cache_keys(server)) == 1
    again = c.post("/v1/ask", json=RECORD_IT, headers=KEY).json()
    cm.__exit__(None, None, None)
    assert again["cached"] is False
    assert len(model.requests) == 2
