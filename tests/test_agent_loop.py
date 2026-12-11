"""The agent loop: tool calls, limits, wrap-up and the partial result (spec §6; src/agent/loop.py)."""

from types import SimpleNamespace

import pytest
from pydantic import BaseModel, ConfigDict

from src.agent.config import Limits
from src.agent.loop import (
    WRAP_UP,
    CallRecord,
    LoopState,
    check_limits,
    needs_wrap_up,
    partial_result,
    run_turn,
)
from src.agent.tools import ToolEntry, ToolOutcome
from tests.agent_fixtures import FakeLLM, turn

LIMITS = Limits(
    max_steps=12,
    max_tokens=200_000,
    max_usd=0.05,
    max_seconds=240,
    tool_timeout_s=10,
    max_repeats=2,
    max_calls_per_tool={
        "search_corpus": 8,
        "get_architecture": 3,
        "get_service_quota": 4,
    },
)
SYSTEM = [{"type": "text", "text": "rules"}]
TOOLS = [{"name": "search_corpus"}]


class Query(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def registry(calls: list[str] | None = None, *, clock: Clock | None = None):
    seen = calls if calls is not None else []

    def search(args: Query) -> ToolOutcome:
        seen.append(args.query)
        return ToolOutcome(text=f"<document>{args.query}</document>", is_error=False)

    def failing(_args: Query) -> ToolOutcome:
        return ToolOutcome(text="ERROR: broken", is_error=True)

    def slow_confirm(args: Query) -> str:
        if clock is not None:
            clock.now += 300  # the person thinks for 5 minutes at the [y/N] prompt
        return "recorded"

    return {
        "search_corpus": ToolEntry(fn=search, args_model=Query, read_only=True),
        "broken": ToolEntry(fn=failing, args_model=Query, read_only=True),
        "record_finding": ToolEntry(fn=slow_confirm, args_model=Query, read_only=False),
        "get_architecture": ToolEntry(fn=search, args_model=Query, read_only=True),
    }


async def go(llm, *, reg=None, limits=LIMITS, clock=None, messages=None):
    msgs = (
        messages if messages is not None else [{"role": "user", "content": "question"}]
    )
    kwargs = {"clock": clock} if clock is not None else {}
    result = await run_turn(
        llm, SYSTEM, TOOLS, msgs, reg or registry(clock=clock), limits, **kwargs
    )
    return result, msgs


async def test_answer_without_tools():
    result, _ = await go(FakeLLM(turn("No tool needed.")))
    assert result.stop == "answer"
    assert result.answer == "No tool needed."
    assert result.partial is False
    assert result.state.steps == 1


async def test_parallel_tool_results_in_one_message():
    first = turn(
        tool_uses=[("search_corpus", {"query": "a"}), ("broken", {"query": "b"})]
    )
    llm = FakeLLM(first, turn("done"))
    result, msgs = await go(llm)
    assert msgs[1] == {"role": "assistant", "content": first.content}
    assert msgs[1]["content"] is first.content
    results = msgs[2]
    assert results["role"] == "user"
    assert [b["tool_use_id"] for b in results["content"]] == ["toolu_1", "toolu_2"]
    assert [b["type"] for b in results["content"]] == ["tool_result", "tool_result"]
    assert result.stop == "answer"
    assert len(msgs) == 4  # question, tool turn, results, final answer


async def test_error_result_flagged():
    llm = FakeLLM(turn(tool_uses=[("broken", {"query": "b"})]), turn("done"))
    _, msgs = await go(llm)
    block = msgs[2]["content"][0]
    assert block["is_error"] is True
    assert block["content"] == "ERROR: broken"


async def test_six_parallel_calls_run_in_block_order():
    calls: list[str] = []
    pillars = ["ops", "sec", "rel", "perf", "cost", "sus"]
    llm = FakeLLM(
        turn(tool_uses=[("search_corpus", {"query": p}) for p in pillars]),
        turn("review"),
    )
    result, msgs = await go(llm, reg=registry(calls))
    assert calls == pillars
    assert result.state.steps == 2
    assert len(msgs[2]["content"]) == 6


async def test_wrap_up_before_last_step():
    endless = turn(tool_uses=[("search_corpus", {"query": "x"})])
    script = [
        turn(tool_uses=[("search_corpus", {"query": f"q{i}"})]) for i in range(11)
    ]
    llm = FakeLLM(
        *script,
        turn(
            "Partial review: Reliability only.",
            [("search_corpus", {"query": "z"})],
            stop="tool_use",
        ),
        endless,
    )
    calls: list[str] = []
    result, _ = await go(llm, reg=registry(calls))
    wrap_requests = [
        i
        for i, r in enumerate(llm.requests)
        if any(m.get("content") == WRAP_UP for m in r["messages"])
    ]
    assert wrap_requests[0] == 11  # the 12th call carries it
    sent = [m for m in llm.requests[11]["messages"] if m.get("role") == "system"]
    assert len(sent) == 1
    assert result.answer == "Partial review: Reliability only."
    assert result.stop == "max_steps"
    assert result.partial is True
    assert "z" not in calls  # the wrap-up response's tool call is not run
    assert len(llm.requests) == 12


async def test_wrap_up_message_position():
    script = [
        turn(tool_uses=[("search_corpus", {"query": f"q{i}"})]) for i in range(11)
    ]
    llm = FakeLLM(*script, turn("final"))
    await go(llm)
    messages = llm.requests[11]["messages"]
    assert messages[-1] == {"role": "system", "content": WRAP_UP}
    assert messages[-2]["role"] == "user"
    assert messages[-2]["content"][0]["type"] == "tool_result"


async def test_max_steps_hard_partial():
    script = [
        turn(tool_uses=[("search_corpus", {"query": f"q{i}"})]) for i in range(12)
    ]
    llm = FakeLLM(*script)
    result, _ = await go(llm)
    assert len(llm.requests) == 12
    assert result.stop == "max_steps"
    assert result.partial is True
    assert result.answer.startswith("Stopped (max_steps)")
    assert '"q0"' in result.answer


async def test_partial_result_from_trace_only():
    state = LoopState(started=0.0)
    state.calls = [
        CallRecord(
            step=1,
            name="get_architecture",
            input={"architecture_id": "lakehouse-iceberg"},
            outcome=ToolOutcome(text="{...}", is_error=False),
            ms=3,
        ),
        CallRecord(
            step=1,
            name="search_corpus",
            input={"query": "data lake backup"},
            outcome=ToolOutcome(
                text="...", is_error=False, data={"labels": {"S1": "a#1"}}
            ),
            ms=3,
        ),
        CallRecord(
            step=2,
            name="get_service_quota",
            input={"service": "AWS Glue"},
            outcome=ToolOutcome(text="ERROR: service unavailable (503)", is_error=True),
            ms=3,
        ),
    ]
    text = partial_result(state, "max_usd")
    assert text.startswith("Stopped (max_usd)")
    assert "lakehouse-iceberg" in text
    assert '"data lake backup"' in text
    assert "S1" in text
    assert "get_service_quota" in text
    assert "Finding" not in text


async def test_max_usd_stops_before_call():
    llm = FakeLLM(
        turn(tool_uses=[("search_corpus", {"query": "q"})], usd=0.03),
        turn(tool_uses=[("search_corpus", {"query": "r"})], usd=0.03),
        turn("never"),
    )
    result, _ = await go(llm)
    assert len(llm.requests) == 2
    assert result.stop == "max_usd"
    assert result.partial is True


async def test_max_repeats():
    same = ("search_corpus", {"query": "same"})
    llm = FakeLLM(
        turn(tool_uses=[same]),
        turn(tool_uses=[same]),
        turn(tool_uses=[same]),
        turn("never"),
    )
    calls: list[str] = []
    result, _ = await go(llm, reg=registry(calls))
    assert calls == ["same", "same"]
    assert result.stop == "max_repeats"
    assert result.partial is True


async def test_truncated_response():
    calls: list[str] = []
    llm = FakeLLM(turn("half", [("search_corpus", {"query": "x"})], stop="max_tokens"))
    result, _ = await go(llm, reg=registry(calls))
    assert result.stop == "truncated"
    assert calls == []


async def test_confirm_wait_not_counted():
    clock = Clock()
    llm = FakeLLM(
        turn(tool_uses=[("record_finding", {"query": "x"})]), turn("recorded it")
    )
    result, _ = await go(llm, clock=clock)
    assert clock.now - 1000.0 >= 300
    assert result.stop == "answer"


async def test_max_seconds_counts_model_time():
    clock = Clock()

    class SlowLLM(FakeLLM):
        async def call(self, *a, **k):
            clock.now += 150
            return await super().call(*a, **k)

    llm = SlowLLM(
        turn(tool_uses=[("search_corpus", {"query": "a"})]),
        turn(tool_uses=[("search_corpus", {"query": "b"})]),
        turn("never"),
    )
    result, _ = await go(llm, clock=clock)
    assert result.stop == "max_seconds"
    assert len(llm.requests) == 2
    assert llm.requests[1]["timeout_s"] <= 90


async def test_max_calls_per_tool():
    script = [turn(tool_uses=[("search_corpus", {"query": f"q{i}"})]) for i in range(9)]
    llm = FakeLLM(*script, turn("answer with what I have"))
    calls: list[str] = []
    limits = LIMITS.model_copy(update={"max_steps": 20, "max_usd": 1.0})
    result, msgs = await go(llm, reg=registry(calls), limits=limits)
    assert len(calls) == 8
    ninth = msgs[18]["content"][0]
    assert (
        ninth["content"]
        == "budget for this tool is used up: answer with what you have or say not found"
    )
    assert result.stop == "answer"


async def test_refusal_stop():
    result, _ = await go(FakeLLM(turn(stop="refusal")))
    assert result.stop == "refusal"
    assert "refused" in result.answer


async def test_check_limits_and_wrap_up_thresholds():
    state = LoopState(started=0.0)
    assert check_limits(state, LIMITS, now=1.0) is None
    state.steps = 11
    assert needs_wrap_up(state, LIMITS) == "max_steps"
    state.steps = 12
    assert check_limits(state, LIMITS, now=1.0) == "max_steps"
    state = LoopState(started=0.0, usd=0.041)
    assert needs_wrap_up(state, LIMITS) == "max_usd"
    state = LoopState(started=0.0, tokens=200_000)
    assert check_limits(state, LIMITS, now=1.0) == "max_tokens"


async def test_price_tier_exceeded_is_counted_and_stops():
    # final review, finding 6: a call above Haiku's 100K tier was paid; count it, stop with `error`
    from src.agent.llm import PriceTierExceeded

    paid = turn("x", usd=0.07, input_tokens=120_000)

    class OverLLM(FakeLLM):
        async def call(self, *a, **k):
            await super().call(*a, **k)
            raise PriceTierExceeded(paid)

    result, _ = await go(OverLLM(turn("never")))
    assert result.stop == "error"
    assert result.partial is True
    assert result.state.steps == 1
    assert result.state.usd == 0.07


async def test_loop_critic_retry_once():
    seen: list[list[str]] = []

    def critic(answer: str, _state) -> list[str]:
        return ["label [S9] is not a label of this session"] if "[S9]" in answer else []

    def on_event(kind: str, data: dict) -> None:
        if kind == "critic":
            seen.append(data["problems"])

    llm = FakeLLM(turn("Back up [S9]."), turn("Still [S9]."), turn("never"))
    msgs = [{"role": "user", "content": "question"}]
    result = await run_turn(
        llm,
        SYSTEM,
        TOOLS,
        msgs,
        registry(),
        LIMITS,
        critic=critic,
        critic_retries=1,
        on_event=on_event,
    )
    assert len(llm.requests) == 2
    retry = llm.requests[1]["messages"]
    assert [m["role"] for m in retry[-3:]] == ["assistant", "user", "system"]
    assert (
        result.answer == "Still [S9]."
    )  # the second answer is shown even if it fails again
    assert result.stop == "answer"
    assert len(seen) == 2


async def test_loop_clean_answer_no_retry():
    llm = FakeLLM(turn("Fine [S1]."))
    result = await run_turn(
        llm,
        SYSTEM,
        TOOLS,
        [{"role": "user", "content": "q"}],
        registry(),
        LIMITS,
        critic=lambda *_: [],
        critic_retries=1,
    )
    assert len(llm.requests) == 1
    assert result.answer == "Fine [S1]."


async def test_no_critic_retry_when_the_next_call_is_wrap_up():
    # review I4: a retry queued right before the wrap-up or a limit would throw away a full answer
    script = [
        turn(tool_uses=[("search_corpus", {"query": f"q{i}"})]) for i in range(10)
    ]
    llm = FakeLLM(*script, turn("Answer with [S9]."), turn("never"))
    result = await run_turn(
        llm,
        SYSTEM,
        TOOLS,
        [{"role": "user", "content": "q"}],
        registry(),
        LIMITS,
        critic=lambda answer, _s: ["bad label"] if "[S9]" in answer else [],
        critic_retries=1,
    )
    assert len(llm.requests) == 11
    assert result.answer == "Answer with [S9]."
    assert result.stop == "answer"


# --- a model call that fails for good (patch 25.1) ---------------------------------------------


async def test_model_call_failure_keeps_the_work_done():
    """After its retries the API still fails: the request ends as a partial result, not a raise."""
    overloaded = RuntimeError("Overloaded")
    overloaded.attempts = 3  # what call_with_retry attaches to the error it re-raises
    llm = FakeLLM(
        turn(tool_uses=[("search_corpus", {"query": "data lake backup"})]),
        overloaded,
    )
    events = []
    result = await run_turn(
        llm,
        SYSTEM,
        TOOLS,
        [{"role": "user", "content": "q"}],
        registry(),
        LIMITS,
        on_event=lambda kind, data: events.append(kind),
    )
    assert result.stop == "error"
    assert result.partial
    assert result.state.steps == 1  # the failed call was not paid and is not a step
    assert '"data lake backup"' in result.answer  # the search that did run is reported
    assert "RuntimeError: Overloaded" in result.answer
    assert "3 attempts" in result.answer
    assert events[-1] == "stop"


async def test_model_call_failure_on_the_first_call():
    result = await run_turn(
        FakeLLM(ConnectionError("no route")),
        SYSTEM,
        TOOLS,
        [{"role": "user", "content": "q"}],
        registry(),
        LIMITS,
    )
    assert result.stop == "error"
    assert result.partial
    assert result.state.steps == 0
    assert "ConnectionError: no route" in result.answer


async def test_ctrl_c_in_a_model_call_is_not_swallowed():
    import pytest

    with pytest.raises(KeyboardInterrupt):
        await run_turn(
            FakeLLM(KeyboardInterrupt()),
            SYSTEM,
            TOOLS,
            [{"role": "user", "content": "q"}],
            registry(),
            LIMITS,
        )


async def test_loop_hands_the_model_call_the_time_left():
    clock = Clock()
    llm = FakeLLM(turn("done"))
    await run_turn(
        llm,
        SYSTEM,
        TOOLS,
        [{"role": "user", "content": "q"}],
        registry(),
        LIMITS,
        clock=clock,
    )
    assert (
        llm.requests[0]["deadline_s"] == 240
    )  # all of max_seconds; one attempt gets 120


async def test_deadline_in_a_model_call_stops_as_max_seconds():
    from src.agent.llm import DeadlineExceeded

    llm = FakeLLM(
        turn(tool_uses=[("search_corpus", {"query": "data lake backup"})]),
        DeadlineExceeded("no time left"),
    )
    result = await run_turn(
        llm, SYSTEM, TOOLS, [{"role": "user", "content": "q"}], registry(), LIMITS
    )
    assert result.stop == "max_seconds"
    assert result.partial
    assert '"data lake backup"' in result.answer


async def test_write_tool_is_capped_by_the_real_config():
    """Injected text asking for a finding per architecture cannot flood the person with [y/N]."""
    from src.agent.config import load_agent_config

    limits = load_agent_config().limits.model_copy(
        update={"max_steps": 20, "max_usd": 1.0}
    )
    script = [
        turn(tool_uses=[("record_finding", {"query": f"finding {i}"})])
        for i in range(7)
    ]
    llm = FakeLLM(*script, turn("recorded what I could"))
    result, msgs = await go(llm, limits=limits)
    assert result.state.per_tool["record_finding"] == 6
    seventh = msgs[14]["content"][0]
    assert seventh["content"].startswith("budget for this tool is used up")
    assert seventh["is_error"]


# --- review of patch 25.1 -------------------------------------------------------------------------


async def test_deadline_is_the_time_left_on_later_calls():
    clock = Clock()

    class SlowLLM(FakeLLM):
        async def call(self, *a, **k):
            clock.now += 150
            return await super().call(*a, **k)

    llm = SlowLLM(
        turn(tool_uses=[("search_corpus", {"query": "a"})]),
        turn("done"),
    )
    await go(llm, clock=clock)
    assert llm.requests[0]["deadline_s"] == 240
    assert llm.requests[1]["deadline_s"] == 90  # 240 - 150, not max_seconds again


async def test_only_a_failed_model_call_sets_the_result_error():
    """`error` on the result is what the eval runner reads: text of the answer is not a contract."""
    from src.agent.llm import PriceTierExceeded

    once = RuntimeError("Overloaded")
    once.attempts = 1
    failed, _ = await go(FakeLLM(once))
    assert failed.stop == "error"
    assert failed.error == "RuntimeError: Overloaded"
    assert "after 1 attempt (" in failed.answer
    assert "Ask again to continue." in failed.answer
    assert "narrower" not in failed.answer  # a narrower request does not fix a dead API

    answered, _ = await go(FakeLLM(turn("done")))
    assert answered.error is None

    class OverLLM(FakeLLM):
        async def call(self, *a, **k):
            await super().call(*a, **k)
            raise PriceTierExceeded(turn("x", usd=0.07, input_tokens=120_000))

    over, _ = await go(OverLLM(turn("never")))
    assert over.stop == "error"
    assert over.error is None  # the agent's own failure: paid, counted and scored
    assert "100K" in over.answer


async def test_no_tool_starts_after_the_deadline():
    # review v1, P2-09: the limits were read before a model call only, so the second tool of a
    # batch, here a write, started 10 s after `max_seconds`
    clock = Clock()
    ran: list[str] = []

    def slow_search(args: Query) -> ToolOutcome:
        clock.now += 250
        ran.append("search_corpus")
        return ToolOutcome(text="<document>a</document>", is_error=False)

    def write(args: Query) -> str:
        ran.append("record_finding")
        return "recorded"

    reg = {
        "search_corpus": ToolEntry(fn=slow_search, args_model=Query, read_only=True),
        "record_finding": ToolEntry(fn=write, args_model=Query, read_only=False),
    }
    llm = FakeLLM(
        turn(
            tool_uses=[
                ("search_corpus", {"query": "a"}),
                ("record_finding", {"query": "x"}),
            ]
        ),
        turn("never"),
    )
    result, _ = await go(llm, reg=reg, clock=clock)
    assert ran == ["search_corpus"]
    assert (result.stop, result.partial) == ("max_seconds", True)
    assert len(llm.requests) == 1
    assert "searches run" in result.answer


async def test_time_waited_at_a_confirmation_does_not_stop_the_batch():
    # review of patch 26.2: the person's five minutes at [y/N] are not the request's time, so the
    # tool after the write still runs
    clock = Clock()
    calls: list[str] = []
    llm = FakeLLM(
        turn(
            tool_uses=[
                ("record_finding", {"query": "x"}),
                ("search_corpus", {"query": "a"}),
            ]
        ),
        turn("done"),
    )
    result, _ = await go(llm, reg=registry(calls, clock=clock), clock=clock)
    assert clock.now - 1000.0 >= 300
    assert calls == ["a"]
    assert result.stop == "answer"


# --- HW 4: events for a streaming client, no_answer, the kept exception (step 30) ----------------


def msgs():
    return [{"role": "user", "content": "question"}]


async def test_an_empty_turn_stops_as_no_answer_not_as_an_answer():
    from src.agent.loop import NO_ANSWER

    r = await run_turn(FakeLLM(turn("")), SYSTEM, TOOLS, msgs(), registry(), LIMITS)
    assert (r.stop, r.partial) == ("no_answer", True)
    assert NO_ANSWER in r.answer


async def test_an_unknown_stop_reason_with_text_is_no_answer():
    llm = FakeLLM(turn("Half a thought", stop="pause_turn"))
    r = await run_turn(llm, SYSTEM, TOOLS, msgs(), registry(), LIMITS)
    assert (r.stop, r.partial) == ("no_answer", True)


async def test_a_stop_sequence_with_text_is_an_answer():
    llm = FakeLLM(turn("Done.", stop="stop_sequence"))
    r = await run_turn(llm, SYSTEM, TOOLS, msgs(), registry(), LIMITS)
    assert (r.stop, r.answer) == ("answer", "Done.")


async def test_events_tool_start_token_and_retry_in_order():
    events: list[tuple[str, dict]] = []
    llm = FakeLLM(
        turn("Let me search.", [("search_corpus", {"query": "backup"})]),
        turn("Back up daily."),
    )
    r = await run_turn(
        llm,
        SYSTEM,
        TOOLS,
        msgs(),
        registry(),
        LIMITS,
        on_event=lambda kind, data: events.append((kind, data)),
    )
    assert r.stop == "answer"
    kinds = [k for k, _ in events if k != "model_call"]
    assert kinds == ["token", "retry", "tool_start", "tool_call", "token", "stop"]
    tokens = [d["text"] for k, d in events if k == "token"]
    assert tokens == ["Let me search.", "Back up daily."]
    start = next(d for k, d in events if k == "tool_start")
    assert start == {"name": "search_corpus", "input": {"query": "backup"}}


async def test_the_critic_sending_an_answer_back_emits_retry_with_its_first_problem():
    events: list[tuple[str, dict]] = []

    def critic(answer: str, _state) -> list[str]:
        return ["first problem", "second problem"] if "bad" in answer else []

    llm = FakeLLM(turn("bad answer"), turn("good answer"))
    r = await run_turn(
        llm,
        SYSTEM,
        TOOLS,
        msgs(),
        registry(),
        LIMITS,
        critic=critic,
        on_event=lambda kind, data: events.append((kind, data)),
    )
    assert r.answer == "good answer"
    assert [d for k, d in events if k == "retry"] == [{"reason": "first problem"}]


async def test_a_failed_model_call_keeps_its_exception():
    boom = RuntimeError("down")
    r = await run_turn(FakeLLM(boom), SYSTEM, TOOLS, msgs(), registry(), LIMITS)
    assert r.stop == "error"
    assert r.exception is boom
    assert r.error == "RuntimeError: down"


async def test_a_deadline_inside_a_model_call_keeps_its_exception():
    from src.agent.llm import DeadlineExceeded

    late = DeadlineExceeded("no time left")
    r = await run_turn(FakeLLM(late), SYSTEM, TOOLS, msgs(), registry(), LIMITS)
    assert r.stop == "max_seconds"
    assert r.exception is late


async def test_an_answer_has_no_exception():
    r = await run_turn(
        FakeLLM(turn("Fine.")), SYSTEM, TOOLS, msgs(), registry(), LIMITS
    )
    assert r.exception is None


def _record_call(status: str) -> CallRecord:
    return CallRecord(
        step=2,
        name="record_finding",
        input={"architecture_id": "lakehouse-iceberg", "best_practice": "REL09-BP01"},
        outcome=ToolOutcome(text="…", is_error=False, data={"status": status}),
        ms=3,
    )


def test_the_partial_result_names_a_proposal_and_is_unchanged_without_one():
    # Task 33.1: the line is added only when a call proposed an approval
    without = LoopState(started=0.0)
    without.calls = [_record_call("recorded")]
    text = partial_result(without, "max_steps")
    assert "proposed for approval" not in text
    assert (
        "- recorded in the findings registry: REL09-BP01 on lakehouse-iceberg" in text
    )
    proposed = LoopState(started=0.0)
    proposed.calls = [_record_call("pending")]
    lines = partial_result(proposed, "max_steps").splitlines()
    assert "- recorded in the findings registry: nothing" in lines
    assert "- proposed for approval: REL09-BP01 on lakehouse-iceberg" in lines
    assert lines.index("- proposed for approval: REL09-BP01 on lakehouse-iceberg") == (
        lines.index("- recorded in the findings registry: nothing") + 1
    )


# --- patch 34.1: a tool call that was asked for and never ran is kept ---------------------------


async def test_the_wrap_up_response_keeps_the_calls_it_did_not_run():
    script = [
        turn(tool_uses=[("search_corpus", {"query": f"q{i}"})]) for i in range(11)
    ]
    llm = FakeLLM(
        *script,
        turn(
            "I am recording the finding now.",
            [("record_finding", {"query": "x"})],
            stop="tool_use",
        ),
    )
    result, _ = await go(llm)
    assert result.stop == "max_steps"
    assert result.state.dropped == [("record_finding", {"query": "x"})]
    assert result.state.per_tool["record_finding"] == 0


async def test_a_batch_cut_by_the_deadline_keeps_the_calls_it_did_not_run():
    clock = Clock()

    def slow_search(args: Query) -> ToolOutcome:
        clock.now += 250
        return ToolOutcome(text="<document>a</document>", is_error=False)

    reg = {
        "search_corpus": ToolEntry(fn=slow_search, args_model=Query, read_only=True),
        "record_finding": ToolEntry(
            fn=lambda _a: "recorded", args_model=Query, read_only=False
        ),
    }
    llm = FakeLLM(
        turn(
            tool_uses=[
                ("search_corpus", {"query": "a"}),
                ("record_finding", {"query": "x"}),
                ("record_finding", {"query": "y"}),
            ]
        )
    )
    result, _ = await go(llm, reg=reg, clock=clock)
    assert result.stop == "max_seconds"
    assert result.state.dropped == [
        ("record_finding", {"query": "x"}),
        ("record_finding", {"query": "y"}),
    ]


async def test_a_batch_cut_by_a_repeat_keeps_the_calls_it_did_not_run():
    same = ("search_corpus", {"query": "a"})
    llm = FakeLLM(
        turn(tool_uses=[same]),
        turn(tool_uses=[same]),
        turn(tool_uses=[same, ("record_finding", {"query": "x"})]),
    )
    result, _ = await go(llm)
    assert result.stop == "max_repeats"
    assert result.state.dropped == [same, ("record_finding", {"query": "x"})]


async def test_an_answer_drops_nothing():
    llm = FakeLLM(turn(tool_uses=[("search_corpus", {"query": "a"})]), turn("done"))
    result, _ = await go(llm)
    assert result.state.dropped == []


@pytest.mark.parametrize("as_object", [False, True])
async def test_a_response_cut_by_max_tokens_keeps_the_calls_it_did_not_run(as_object):
    # review of patch 34.1, finding 3: `tool_uses` is empty for this stop reason, the blocks are
    # in `content` (dicts in the tests, SDK objects from the API)
    cut = turn(
        "I am recording the finding now.",
        [("record_finding", {"query": "x"})],
        stop="max_tokens",
    )
    if as_object:
        cut.content = [SimpleNamespace(**b) for b in cut.content]
    result, _ = await go(FakeLLM(cut))
    assert result.stop == "truncated"
    assert result.state.dropped == [("record_finding", {"query": "x"})]
    assert result.state.per_tool["record_finding"] == 0
