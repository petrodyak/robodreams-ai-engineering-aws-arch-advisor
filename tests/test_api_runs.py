"""Teams, run slots and one agent run through the service (spec §7, D28, D46, Task 31.3)."""

import asyncio
import dataclasses

import pytest
from pydantic import ValidationError

from src.agent.store import Store
from src.api.errors import ApiError
from src.api.runs import MCP_RETRY_S, RunSlots, Teams, run_agent
from tests.agent_fixtures import FakeLLM, FakeMcpClient, turn
from tests.api_fixtures import (
    DEMO,
    PAY,
    fake_mcp,
    resources,
    search_turn,
    settings,
)


@pytest.fixture
def res(tmp_path):
    return resources(tmp_path)


async def _run(res, llm, question="How do I back up a data lake?", caller=PAY, **kw):
    with res.tracer.request(0, question, {}) as trace:
        return await run_agent(question, caller, res=res, llm=llm, trace=trace, **kw)


async def test_two_first_requests_of_one_team_open_one_runtime(tmp_path):
    started = []

    def factory(team):
        started.append(team)
        return fake_mcp(team)

    teams = Teams(settings(tmp_path), mcp_factory=factory)
    a, b = await asyncio.gather(teams.get("payments"), teams.get("payments"))
    assert a is b and started == ["payments"]
    await teams.close()


async def test_each_team_has_its_own_database_file(tmp_path):
    teams = Teams(settings(tmp_path), mcp_factory=fake_mcp)
    await teams.get("payments")
    await teams.get("data-platform")
    var = tmp_path / "var" / "api"
    assert sorted(p.name for p in var.glob("*.db")) == [
        "data-platform.db",
        "payments.db",
    ]
    await teams.close()


async def test_a_teams_store_holds_its_seed(tmp_path):
    teams = Teams(settings(tmp_path), mcp_factory=fake_mcp)
    rt = await teams.get("data-platform")
    assert rt.store.facts()["region"] == "eu-central-1"
    assert rt.store.rules() == [
        "End each answer with a short checklist of the next steps."
    ]
    await teams.close()


async def test_close_closes_the_mcp_sessions(tmp_path):
    client = FakeMcpClient()
    teams = Teams(settings(tmp_path), mcp_factory=lambda t: fake_mcp(t, client))
    await teams.get("payments")
    await teams.close()
    assert client.closed


async def test_an_mcp_server_that_does_not_start_leaves_the_local_tools(tmp_path):
    teams = Teams(
        settings(tmp_path),
        mcp_factory=lambda t: fake_mcp(t, FakeMcpClient(fail_start=True)),
    )
    rt = await teams.get("payments")
    assert rt.mcp is None and rt.store.facts() == {"region": "eu-west-1"}
    await teams.close()


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


async def test_a_failed_mcp_start_is_not_retried_by_every_waiting_request(tmp_path):
    # review I2: each retry holds the team's lock and a run slot for up to the start timeout
    starts = []

    def factory(team):
        starts.append(team)
        return fake_mcp(team, FakeMcpClient(fail_start=True))

    clock = Clock()
    teams = Teams(settings(tmp_path), mcp_factory=factory, clock=clock)
    runtimes = await asyncio.gather(*(teams.get("payments") for _ in range(4)))
    assert starts == ["payments"] and all(rt.mcp is None for rt in runtimes)
    clock.now += MCP_RETRY_S - 1
    await teams.get("payments")
    assert starts == ["payments"]
    clock.now += 1  # the cool-down is over: the next request tries once more
    await teams.get("payments")
    assert starts == ["payments", "payments"]
    await teams.close()


def _kill_server_processes() -> None:
    import os
    import signal
    import subprocess

    out = subprocess.run(
        ["pgrep", "-P", str(os.getpid())], capture_output=True, text=True, check=False
    ).stdout
    for pid in out.split():
        os.kill(int(pid), signal.SIGKILL)


async def test_the_next_request_after_a_dead_server_gets_a_new_one(tmp_path):
    from src.agent.mcp_client import McpTools
    from src.agent.tools import execute

    teams = Teams(settings(tmp_path), mcp_factory=McpTools)
    first = (await teams.get("data-platform")).mcp
    _kill_server_processes()
    await asyncio.sleep(0.5)
    dead = await execute(
        "list_architectures",
        {},
        first.entries([], arch_hashes={}),
        timeout=5,
    )
    assert dead.is_error and not first.alive  # the request that met it ends honestly
    runtime = await teams.get("data-platform")
    assert runtime.mcp is not first and runtime.mcp.alive
    ok = await execute(
        "list_architectures",
        {},
        runtime.mcp.entries([], arch_hashes={}),
        timeout=10,
    )
    assert not ok.is_error and "lakehouse-iceberg" in ok.text
    await teams.close()


def test_a_broken_seed_stops_the_start_not_every_request_of_its_team(tmp_path):
    # review M8: the seeds of every team in API_KEYS are read when the service starts
    (tmp_path / "payments.json").write_text('{"facts": {"region": "Frankfurt"}}')
    with pytest.raises(ValidationError):
        Teams(settings(tmp_path), mcp_factory=fake_mcp, seed_dir=tmp_path)


async def test_the_seeds_read_at_the_start_are_the_ones_applied(tmp_path):
    (tmp_path / "payments.json").write_text('{"facts": {"region": "us-east-1"}}')
    teams = Teams(settings(tmp_path), mcp_factory=fake_mcp, seed_dir=tmp_path)
    (tmp_path / "payments.json").write_text('{"facts": {"region": "Frankfurt"}}')
    rt = await teams.get("payments")
    assert rt.store.facts() == {"region": "us-east-1"}
    await teams.close()


async def test_a_run_answers_with_its_sources(res):
    run = await _run(res, FakeLLM(search_turn(), turn("Use backups [S1].")))
    assert run.result.stop == "answer"
    assert [s["label"] for s in run.sources] == ["S1"]
    s1 = run.sources[0]
    assert s1["url"].startswith("https://example.org/") and s1["title"]
    assert " > " in s1["section"] or s1["section"]
    assert not run.wrote
    await res.teams.close()


async def test_sources_follow_the_first_occurrence_and_skip_unknown_labels(res):
    llm = FakeLLM(
        search_turn("back up encryption deploy"),
        turn("Encrypt [S2, S1]; back up [S1]; see [S9]."),
    )
    run = await _run(res, llm)
    assert [s["label"] for s in run.sources] == ["S2", "S1"]
    await res.teams.close()


async def test_a_run_writes_no_episode_and_no_fact(res):
    question = "Our region is eu-west-2. How do I back up?"
    llm = FakeLLM(
        turn(tool_uses=[("remember", {"key": "region", "value": "eu-west-2"})]),
        turn("Noted."),
    )
    run = await _run(res, llm, question=question)
    outcome = run.result.state.calls[0].outcome
    assert outcome.text.startswith("NOT DONE")
    assert run.wrote  # remember is a tool that writes, refused
    await res.teams.close()
    store = Store(res.settings.api.var_dir / "payments.db")
    assert store.facts() == {"region": "eu-west-1"} and store.episodes() == []


RECORD = {
    "architecture_id": "lakehouse-iceberg",
    "best_practice": "REL09-BP01",
    "severity": "high",
    "summary": "No backup plan for the Iceberg tables.",
    "source": "S1",
}


async def test_record_finding_is_not_done_before_the_queue_exists(res):
    llm = FakeLLM(turn(tool_uses=[("record_finding", RECORD)]), turn("Done."))
    run = await _run(res, llm, caller=DEMO)
    assert run.result.state.calls[0].outcome.text.startswith("NOT DONE")
    await res.teams.close()
    assert Store(res.settings.api.var_dir / "data-platform.db").findings() == []


async def test_autonomy_auto_in_the_agent_config_does_not_reach_the_service(tmp_path):
    s = settings(tmp_path)
    s = dataclasses.replace(s, agent=s.agent.model_copy(update={"autonomy": "auto"}))
    res = resources(tmp_path, s)
    # remember writes under auto as soon as the value is in the question, so this test fails if
    # the service ever takes its autonomy from config/agent.yaml (record_finding would not: it
    # also needs the architecture read in the session)
    question = "Our region is eu-west-2. How do I back up?"
    llm = FakeLLM(
        turn(tool_uses=[("remember", {"key": "region", "value": "eu-west-2"})]),
        turn("Noted."),
    )
    run = await _run(res, llm, question=question)
    assert run.result.state.calls[0].outcome.text.startswith("NOT DONE")
    await res.teams.close()
    assert Store(s.api.var_dir / "payments.db").facts() == {"region": "eu-west-1"}


async def test_max_seconds_replaces_the_agent_limit(res):
    llm = FakeLLM(turn("Hello."))
    run = await _run(res, llm, max_seconds=0)
    assert run.result.stop == "max_seconds"
    await res.teams.close()


async def test_no_index_is_503_not_ready(tmp_path):
    res = resources(tmp_path, index=None)
    with pytest.raises(ApiError) as caught:
        await _run(res, FakeLLM(turn("Hello.")))
    assert (caught.value.status, caught.value.code) == (503, "not_ready")
    assert caught.value.retry_after


async def test_no_model_is_503_not_configured_without_retry_after(res):
    with pytest.raises(ApiError) as caught:
        await _run(res, None)
    assert (caught.value.status, caught.value.code) == (503, "not_configured")
    assert caught.value.retry_after is None


async def test_no_slot_in_time_is_503_busy(tmp_path):
    slots = RunSlots(1, 0.05)
    async with slots.slot("a", 9):
        assert slots.running == 1
        with pytest.raises(ApiError) as caught:
            async with slots.slot("a", 9):
                pass
    assert (caught.value.status, caught.value.code) == (503, "busy")
    assert caught.value.retry_after == 1
    assert (slots.running, slots.waiting) == (0, 0)


async def test_a_waiting_request_gets_the_slot_that_frees(tmp_path):
    slots = RunSlots(1, 1.0)
    order = []

    async def first():
        async with slots.slot("a", 9):
            await asyncio.sleep(0.05)
            order.append("first")

    async def second():
        await asyncio.sleep(0.01)
        async with slots.slot("a", 9):
            order.append("second")

    await asyncio.gather(first(), second())
    assert order == ["first", "second"]


async def test_a_cancelled_run_frees_its_slot(tmp_path):
    slots = RunSlots(1, 0.05)
    entered = asyncio.Event()

    async def hold():
        async with slots.slot("a", 9):
            entered.set()
            await asyncio.sleep(10)

    task = asyncio.create_task(hold())
    await entered.wait()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert slots.running == 0
    async with slots.slot("a", 9):
        assert slots.running == 1


# Task 40.4.4 (S7c, P12): a key holds at most its share of the run slots ---------------------------


async def test_a_key_cannot_hold_every_run_slot():
    slots = RunSlots(4, 0.05)
    async with slots.slot("a", 2), slots.slot("a", 2):
        with pytest.raises(ApiError) as caught:
            async with slots.slot("a", 2):
                pass
        assert (caught.value.status, caught.value.code) == (503, "busy")
        assert "this key" in caught.value.message and caught.value.retry_after == 1
        assert slots.waiting == 0  # refused at once, it never waited for a global slot
        async with slots.slot("b", 2):  # another key is admitted beside it
            assert slots.running == 3 and slots.held == {"a": 2, "b": 1}
    assert slots.held == {} and (slots.running, slots.waiting) == (0, 0)


async def test_a_key_waiting_for_a_slot_holds_it():
    # a key's waiting requests count as well: it cannot queue more than its share either
    slots = RunSlots(1, 1.0)
    async with slots.slot("b", 2):
        waiter = asyncio.create_task(slots.slot("a", 1).__aenter__())
        await asyncio.sleep(0.01)
        assert slots.waiting == 1 and slots.held["a"] == 1
        with pytest.raises(ApiError, match="this key"):
            async with slots.slot("a", 1):
                pass
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)
    assert slots.held == {}


async def test_the_bench_key_holds_four():
    from src.api.settings import load_settings

    s = load_settings({})  # the shipped config/api.yaml
    assert s.limits_for("bench").max_runs == 4
    assert s.limits_for("anyone").max_runs == 2  # the default
    slots = RunSlots(s.api.max_concurrent_runs, 0.05)
    limit = s.limits_for("bench").max_runs
    async with (
        slots.slot("bench", limit),
        slots.slot("bench", limit),
        slots.slot("bench", limit),
        slots.slot("bench", limit),
    ):
        assert slots.running == 4
        with pytest.raises(ApiError, match="this key"):
            async with slots.slot("bench", limit):
                pass


async def test_a_slot_is_given_back_after_an_error_and_a_cancel():
    slots = RunSlots(1, 0.05)
    with pytest.raises(RuntimeError):
        async with slots.slot("a", 1):
            raise RuntimeError("a run failed")
    assert slots.held == {} and slots.running == 0

    entered = asyncio.Event()

    async def hold():
        async with slots.slot("a", 1):
            entered.set()
            await asyncio.sleep(10)

    task = asyncio.create_task(hold())
    await entered.wait()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert slots.held == {} and slots.running == 0

    async with slots.slot(
        "b", 1
    ):  # a refusal after the wait gives the key's count back too
        with pytest.raises(ApiError, match="requests are running"):
            async with slots.slot("a", 1):
                pass
    assert slots.held == {}
    async with slots.slot("a", 1):
        assert slots.held == {"a": 1}


async def test_a_teams_server_is_started_with_the_added_registry(tmp_path, monkeypatch):
    # patch 40.13: the service's own factory hands the server the folder of added architectures
    started = []

    def recorder(team, **kwargs):
        started.append((team, kwargs))
        return fake_mcp(team)

    monkeypatch.setattr("src.api.runs.McpTools", recorder)
    s = settings(tmp_path)
    teams = Teams(s)
    await teams.get("payments")
    await teams.close()
    assert started == [("payments", {"added_registry": s.added_registry})]
