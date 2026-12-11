"""ToolUseLLM (src/agent/llm.py), without network.

A fake SDK client records each request and plays back scripted responses, so these tests pin the
request shape of D19 (no sampling parameters, effort in output_config), prompt caching on the stable
prefix, how a turn's blocks are kept for the history (spec §6), a refusal, the price and the retry.
"""

import asyncio
from types import SimpleNamespace

import anthropic
import httpx
import pytest
from anthropic.types import Message

from src.agent import llm as llm_module
from src.agent.llm import ToolUseLLM, turn_cost

SYSTEM = [{"type": "text", "text": "You review AWS architectures."}]
TOOLS = [
    {
        "name": "search_corpus",
        "description": "Search.",
        "input_schema": {"type": "object"},
    },
    {
        "name": "record_finding",
        "description": "Record.",
        "input_schema": {"type": "object"},
    },
]
MESSAGES = [{"role": "user", "content": "Review lakehouse-iceberg"}]

THINKING = {"type": "thinking", "thinking": "", "signature": "sig"}
TEXT = {"type": "text", "text": "I will search the corpus."}
TOOL_USE = {
    "type": "tool_use",
    "id": "toolu_1",
    "name": "search_corpus",
    "input": {"query": "data lake backup", "doc_types": None, "published_from": None},
}


def message(content, stop_reason="end_turn", usage=None):
    return Message.model_validate(
        {
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "model": "claude-haiku-5-5",
            "content": content,
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": usage or {"input_tokens": 3000, "output_tokens": 700},
        }
    )


class FakeStream:
    """What `messages.stream(...)` gives inside `async with`: the text pieces, then the message.

    `pieces` defaults to the text blocks of the message; `fail` is raised after the pieces;
    `pause` makes every piece wait, `endless` repeats the pieces until the caller stops, and `silent`
    never sends an event (a provider that accepted the request and then says nothing).
    Iterating the stream gives the SDK's events (`type == "text"` for a piece), as the real one does.
    """

    def __init__(
        self, message, pieces=None, fail=None, pause=0.0, endless=False, silent=False
    ):
        self.message = message
        self.pieces = (
            [b.text for b in message.content if b.type == "text"]
            if pieces is None
            else pieces
        )
        self.fail = fail
        self.pause = pause
        self.endless = endless
        self.silent = silent

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def __aiter__(self):
        async for piece in self.text_stream:
            yield SimpleNamespace(type="text", text=piece)

    @property
    async def text_stream(self):
        if self.silent:
            await asyncio.Event().wait()
        while True:
            for piece in self.pieces:
                if self.pause:
                    await asyncio.sleep(self.pause)
                yield piece
            if not self.endless:
                break
        if self.fail is not None:
            raise self.fail

    async def get_final_message(self):
        return self.message


class FakeMessages:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def stream(self, **kwargs):
        self.requests.append(kwargs)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item if isinstance(item, FakeStream) else FakeStream(item)


class FakeClient:
    def __init__(self, responses):
        self.messages = FakeMessages(responses)


async def no_wait(_seconds):
    return None


def recording(waits):
    """An async sleep that records what it was asked to wait, and does not wait."""

    async def sleep(seconds):
        waits.append(seconds)

    return sleep


def llm(*responses):
    return ToolUseLLM(
        "claude-haiku-5-5",
        "medium",
        4000,
        client=FakeClient(responses),
        sleep=no_wait,
    )


async def test_request_has_no_sampling_params():
    client = llm(message([TEXT]))
    await client.call(SYSTEM, TOOLS, MESSAGES)
    request = client._client.messages.requests[0]
    assert request["model"] == "claude-haiku-5-5"
    assert request["max_tokens"] == 4000
    assert request["output_config"] == {"effort": "medium"}
    for banned in ("temperature", "top_p", "top_k", "thinking", "tool_choice"):
        assert banned not in request


async def test_cache_control_on_last_tool_and_system():
    client = llm(message([TEXT]))
    await client.call(SYSTEM, TOOLS, MESSAGES)
    request = client._client.messages.requests[0]
    # Tools render before system, so these two breakpoints cover the whole stable prefix.
    assert request["tools"][-1]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in request["tools"][0]
    assert request["system"][-1]["cache_control"] == {"type": "ephemeral"}
    # The caller's lists are not edited: the next request of the loop sends them again unchanged.
    assert "cache_control" not in TOOLS[-1]
    assert "cache_control" not in SYSTEM[-1]


async def test_thinking_blocks_kept_in_content():
    turn = await llm(message([THINKING, TEXT, TOOL_USE], stop_reason="tool_use")).call(
        SYSTEM, TOOLS, MESSAGES
    )
    assert [b.type for b in turn.content] == ["thinking", "text", "tool_use"]
    assert turn.content[0].signature == "sig"
    assert turn.text == "I will search the corpus."
    assert len(turn.tool_uses) == 1
    assert turn.tool_uses[0].id == "toolu_1"
    assert turn.tool_uses[0].name == "search_corpus"
    assert turn.tool_uses[0].input["query"] == "data lake backup"
    assert turn.stop_reason == "tool_use"


async def test_refusal_has_no_tool_uses():
    turn = await llm(message([], stop_reason="refusal")).call(SYSTEM, TOOLS, MESSAGES)
    assert turn.stop_reason == "refusal"
    assert turn.tool_uses == []
    assert turn.text == ""


async def test_truncated_response_is_not_parsed_for_tools():
    # A response cut at max_tokens may carry a half-built tool call: it is never run (spec §6).
    turn = await llm(message([TEXT, TOOL_USE], stop_reason="max_tokens")).call(
        SYSTEM, TOOLS, MESSAGES
    )
    assert turn.stop_reason == "max_tokens"
    assert turn.tool_uses == []


async def test_turn_cost_with_cache():
    # Haiku 5.5: $0.10 / $0.50 per MTok. Prompt caching docs: a cache read costs 0.1x the base
    # input price, a 5-minute cache write 1.25x.
    assert turn_cost("claude-haiku-5-5", 1_000_000, 0, 0, 0) == pytest.approx(0.10)
    assert turn_cost("claude-haiku-5-5", 0, 1_000_000, 0, 0) == pytest.approx(0.50)
    assert turn_cost("claude-haiku-5-5", 0, 0, 1_000_000, 0) == pytest.approx(0.010)
    assert turn_cost("claude-haiku-5-5", 0, 0, 0, 1_000_000) == pytest.approx(0.125)


async def test_turn_reports_cache_tokens_and_cost():
    usage = {
        "input_tokens": 1000,
        "output_tokens": 500,
        "cache_read_input_tokens": 2000,
        "cache_creation_input_tokens": 0,
    }
    turn = await llm(message([TEXT], usage=usage)).call(SYSTEM, TOOLS, MESSAGES)
    assert turn.input_tokens == 1000
    assert turn.cache_read_tokens == 2000
    assert turn.cache_write_tokens == 0
    assert turn.cost_usd == pytest.approx(
        (1000 * 0.10 + 500 * 0.50 + 2000 * 0.010) / 1e6
    )


async def test_transient_error_retried():
    overloaded = anthropic.APIStatusError(
        "overloaded",
        response=httpx.Response(
            529, request=httpx.Request("POST", "https://api.anthropic.com")
        ),
        body=None,
    )
    turn = await llm(overloaded, message([TEXT])).call(SYSTEM, TOOLS, MESSAGES)
    assert turn.attempts == 2
    assert turn.text == "I will search the corpus."


async def test_prompt_above_price_limit_fails_loudly():
    usage = {
        "input_tokens": 60_000,
        "output_tokens": 10,
        "cache_read_input_tokens": 50_000,
    }
    with pytest.raises(ValueError, match="100K"):
        await llm(message([TEXT], usage=usage)).call(SYSTEM, TOOLS, MESSAGES)


# --- the request's time limit across the retries (patch 25.1) ----------------------------------


class TimingOut:
    """A client whose every call waits out its `timeout` on the fake clock, then times out."""

    def __init__(self, clock):
        self.clock = clock
        self.timeouts = []
        self.messages = self

    def stream(self, **kwargs):
        self.timeouts.append(kwargs["timeout"])
        self.clock.now += kwargs["timeout"]
        raise anthropic.APITimeoutError(
            request=httpx.Request("POST", "https://api.anthropic.com")
        )


class FakeClock:
    def __init__(self):
        self.now = 500.0

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.now += seconds


async def test_deadline_holds_across_the_retries():
    from src.agent.llm import DeadlineExceeded

    clock = FakeClock()
    client = TimingOut(clock)
    model = ToolUseLLM(
        "claude-haiku-5-5",
        "medium",
        4000,
        client=client,
        sleep=clock.sleep,
        clock=clock,
    )
    with pytest.raises(DeadlineExceeded):
        await model.call(SYSTEM, TOOLS, MESSAGES, timeout_s=120, deadline_s=200)
    # 120 s, 1 s of backoff, then only the 79 s that are left; no third attempt, no more waiting
    assert client.timeouts == [120, 79]
    assert clock.now - 500.0 <= 200


async def test_backoff_is_cut_to_the_time_left():
    from src.agent.llm import DeadlineExceeded

    clock = FakeClock()
    slept = []

    async def sleep(seconds):
        slept.append(seconds)
        await clock.sleep(seconds)

    class Busy(TimingOut):
        def stream(self, **kwargs):
            self.timeouts.append(kwargs["timeout"])
            clock.now += 5
            raise anthropic.APIStatusError(
                "overloaded",
                response=httpx.Response(
                    529,
                    headers={"retry-after": "60"},
                    request=httpx.Request("POST", "https://api.anthropic.com"),
                ),
                body=None,
            )

    model = ToolUseLLM(
        "claude-haiku-5-5", "medium", 4000, client=Busy(clock), sleep=sleep, clock=clock
    )
    with pytest.raises(DeadlineExceeded):
        await model.call(SYSTEM, TOOLS, MESSAGES, timeout_s=30, deadline_s=30)
    assert slept == [25]  # the API asked for 60 s; 25 s were left
    assert clock.now - 500.0 <= 30


async def test_a_deadline_after_a_provider_error_keeps_that_error_as_its_cause():
    # HW 4 (step 35 review, finding 1): the provider was overloaded, its backoff used up the
    # time, and the next attempt had none left. The deadline names the provider's error, so the
    # service counts the request as a failure of the provider (src/api/alerts.py).
    from src.agent.llm import DeadlineExceeded

    clock = FakeClock()

    class Busy(TimingOut):
        def stream(self, **kwargs):
            clock.now += 5
            raise anthropic.APIStatusError(
                "overloaded",
                response=httpx.Response(
                    529,
                    headers={"retry-after": "60"},
                    request=httpx.Request("POST", "https://api.anthropic.com"),
                ),
                body=None,
            )

    model = ToolUseLLM(
        "claude-haiku-5-5",
        "medium",
        4000,
        client=Busy(clock),
        sleep=clock.sleep,
        clock=clock,
    )
    with pytest.raises(DeadlineExceeded) as raised:
        await model.call(SYSTEM, TOOLS, MESSAGES, timeout_s=30, deadline_s=30)
    cause = raised.value.__cause__
    assert isinstance(cause, anthropic.APIStatusError) and cause.status_code == 529


async def test_a_deadline_before_any_attempt_failed_has_no_cause():
    from src.agent.llm import DeadlineExceeded

    model = ToolUseLLM(
        "claude-haiku-5-5", "medium", 4000, client=TimingOut(FakeClock())
    )
    with pytest.raises(DeadlineExceeded) as raised:
        await model.call(SYSTEM, TOOLS, MESSAGES, timeout_s=30, deadline_s=0)
    assert raised.value.__cause__ is None


async def test_without_a_deadline_the_retries_are_as_before():
    clock = FakeClock()
    client = TimingOut(clock)
    model = ToolUseLLM(
        "claude-haiku-5-5",
        "medium",
        4000,
        client=client,
        sleep=clock.sleep,
        clock=clock,
    )
    with pytest.raises(anthropic.APITimeoutError):
        await model.call(SYSTEM, TOOLS, MESSAGES, timeout_s=120)
    assert client.timeouts == [120, 120, 120]


async def test_last_attempt_that_uses_up_the_time_is_a_deadline_not_an_error():
    """Review of patch 25.1: two fast 529s, then a timeout that ends exactly at the deadline."""
    from src.agent.llm import DeadlineExceeded

    clock = FakeClock()

    class TwoBusyThenSlow:
        def __init__(self):
            self.timeouts = []
            self.messages = self

        def stream(self, **kwargs):
            self.timeouts.append(kwargs["timeout"])
            request = httpx.Request("POST", "https://api.anthropic.com")
            if len(self.timeouts) < 3:
                clock.now += 1
                raise anthropic.APIStatusError(
                    "overloaded",
                    response=httpx.Response(529, request=request),
                    body=None,
                )
            clock.now += kwargs["timeout"]
            raise anthropic.APITimeoutError(request=request)

    client = TwoBusyThenSlow()
    model = ToolUseLLM(
        "claude-haiku-5-5",
        "medium",
        4000,
        client=client,
        sleep=clock.sleep,
        clock=clock,
    )
    with pytest.raises(DeadlineExceeded):
        await model.call(SYSTEM, TOOLS, MESSAGES, timeout_s=120, deadline_s=100)
    assert len(client.timeouts) == 3
    assert clock.now - 500.0 == pytest.approx(100)


# --- a fault on the model call itself (patch 25.4) ----------------------------------------------


def rate_limit():
    from src.agent.faults import rate_limited

    return (
        rate_limited()
    )  # the error the fault itself raises, built on the SDK's own HTTP library


async def test_before_attempt_failure_is_an_attempt_of_the_call():
    # a failure the hook raises is retried by call_with_retry like one the API raised: two waits
    # (1 s, 2 s), three attempts, and the API is reached once, by the attempt that passed the hook
    waits = []
    failures = [rate_limit(), rate_limit()]

    def fail_twice():
        if failures:
            raise failures.pop(0)

    client = FakeClient([message([TEXT])])
    model = ToolUseLLM(
        "claude-haiku-5-5", "medium", 4000, client=client, sleep=recording(waits)
    )
    turn = await model.call(SYSTEM, TOOLS, MESSAGES, before_attempt=fail_twice)
    assert turn.attempts == 3
    assert waits == [1.0, 2.0]
    assert len(client.messages.requests) == 1
    assert turn.text == "I will search the corpus."


async def test_before_attempt_failures_stay_inside_the_deadline():
    # the injected failures and their backoff count against the request's time like real ones
    from src.agent.llm import DeadlineExceeded

    clock = FakeClock()
    waits = []

    async def sleep(seconds):
        waits.append(seconds)
        await clock.sleep(seconds)

    def always_fail():
        raise rate_limit()

    client = FakeClient([message([TEXT])])
    model = ToolUseLLM(
        "claude-haiku-5-5", "medium", 4000, client=client, sleep=sleep, clock=clock
    )
    with pytest.raises(DeadlineExceeded):
        await model.call(
            SYSTEM, TOOLS, MESSAGES, deadline_s=2.0, before_attempt=always_fail
        )
    assert waits == [
        1.0,
        1.0,
    ]  # the second backoff of 2 s is cut to the second that is left
    assert client.messages.requests == []


async def test_model_fault_costs_the_first_call_two_attempts():
    from src.agent.faults import model_with_faults, parse_faults

    waits = []
    client = FakeClient([message([TEXT]), message([TEXT])])
    real = ToolUseLLM(
        "claude-haiku-5-5", "medium", 4000, client=client, sleep=recording(waits)
    )
    faulty = model_with_faults(real, parse_faults("429:model"))
    first = await faulty.call(SYSTEM, TOOLS, MESSAGES, timeout_s=30.0, deadline_s=200.0)
    second = await faulty.call(
        SYSTEM, TOOLS, MESSAGES, timeout_s=30.0, deadline_s=200.0
    )
    assert (first.attempts, second.attempts) == (3, 1)
    assert waits == [1.0, 2.0]
    assert (
        len(client.messages.requests) == 2
    )  # the two failed attempts never reached the API


async def test_no_model_fault_keeps_the_client_as_it_is():
    from src.agent.faults import model_with_faults, parse_faults

    real = llm(message([TEXT]))
    assert model_with_faults(real, []) is real
    assert model_with_faults(real, parse_faults("503:search_corpus,duplicate")) is real
    # the kind does not decide it, the target does: t22c runs with 429:get_architecture
    assert model_with_faults(real, parse_faults("429:get_architecture")) is real
    assert model_with_faults(real, parse_faults("429")) is real


async def _retried_twice(sleep, clock):
    failures = [rate_limit(), rate_limit()]

    def fail_twice():
        if failures:
            raise failures.pop(0)

    model = ToolUseLLM(
        "claude-haiku-5-5",
        "medium",
        4000,
        client=FakeClient([message([TEXT])]),
        sleep=sleep,
        clock=clock,
    )
    return await model.call(SYSTEM, TOOLS, MESSAGES, before_attempt=fail_twice)


async def test_backoff_ms_is_the_time_the_call_spent_waiting():
    clock = FakeClock()
    turn = await _retried_twice(clock.sleep, clock)
    assert turn.attempts == 3
    assert turn.backoff_ms == 3000  # 1 s + 2 s, read from the clock around each wait
    assert turn.latency_ms == 3000  # the fake API answers in no time


async def test_backoff_ms_is_measured_not_requested():
    # a sleep that does not wait (the evals pass one to the tool wrapper) leaves nothing to
    # measure: three attempts alone must not read as a backoff that happened
    clock = FakeClock()
    turn = await _retried_twice(no_wait, clock)
    assert turn.attempts == 3
    assert turn.backoff_ms == 0


async def test_backoff_ms_is_zero_without_a_retry():
    assert (await llm(message([TEXT])).call(SYSTEM, TOOLS, MESSAGES)).backoff_ms == 0


# --- streaming (HW 4, step 30) -------------------------------------------------------------------


def connection_lost():
    return anthropic.APIConnectionError(
        request=httpx.Request("POST", "https://api.anthropic.com")
    )


async def test_text_pieces_reach_on_token_in_order():
    seen = []
    answer = message([{"type": "text", "text": "The answer"}])
    model = llm(FakeStream(answer, pieces=["The ", "answer"]))
    turn = await model.call(SYSTEM, TOOLS, MESSAGES, on_token=seen.append)
    assert seen == ["The ", "answer"]
    assert turn.text == "The answer"
    assert turn.ttft_ms is not None


async def test_a_stream_that_fails_after_text_is_retried_whole_and_reported():
    resets = []
    seen = []
    answer = message([{"type": "text", "text": "The answer"}])
    model = llm(
        FakeStream(answer, pieces=["The "], fail=connection_lost()),
        FakeStream(answer, pieces=["The ", "answer"]),
    )
    turn = await model.call(
        SYSTEM,
        TOOLS,
        MESSAGES,
        on_token=seen.append,
        on_stream_reset=lambda: resets.append(1),
    )
    assert resets == [1]
    assert seen == [
        "The ",
        "The ",
        "answer",
    ]  # the void piece, then the whole answer again
    assert turn.attempts == 2
    assert turn.text == "The answer"


async def test_a_failure_before_any_text_is_not_a_reset():
    resets = []
    model = llm(connection_lost(), message([TEXT]))
    turn = await model.call(
        SYSTEM,
        TOOLS,
        MESSAGES,
        on_token=lambda _: None,
        on_stream_reset=lambda: resets.append(1),
    )
    assert (turn.attempts, resets) == (2, [])


async def test_no_callback_gives_the_same_turn():
    with_tokens = await llm(message([THINKING, TEXT, TOOL_USE], "tool_use")).call(
        SYSTEM, TOOLS, MESSAGES, on_token=lambda _: None
    )
    without = await llm(message([THINKING, TEXT, TOOL_USE], "tool_use")).call(
        SYSTEM, TOOLS, MESSAGES
    )
    skip = {"latency_ms", "ttft_ms"}
    assert with_tokens.model_dump(exclude=skip) == without.model_dump(exclude=skip)


async def test_a_turn_without_text_has_no_ttft():
    turn = await llm(message([TOOL_USE], stop_reason="tool_use")).call(
        SYSTEM, TOOLS, MESSAGES, on_token=lambda _: None
    )
    assert turn.ttft_ms is None
    assert len(turn.tool_uses) == 1


async def test_a_stream_that_runs_past_the_attempts_timeout_is_cut_and_retried():
    # attempt 1 keeps sending pieces past its 0.05 s; the SDK's read timeout would never fire,
    # because every piece resets it. The attempt's own timer cuts it, and attempt 2 answers.
    answer = message([{"type": "text", "text": "The answer"}])
    model = llm(
        FakeStream(answer, pieces=["."], pause=0.01, endless=True),
        FakeStream(answer),
    )
    turn = await asyncio.wait_for(
        model.call(SYSTEM, TOOLS, MESSAGES, timeout_s=0.05, on_token=lambda _: None),
        timeout=2,
    )
    assert turn.attempts == 2
    assert turn.text == "The answer"


async def test_a_call_with_no_first_event_times_out_and_is_retried(monkeypatch):
    # P9: a provider that accepts the request and then sends nothing. The attempt's own timer is
    # 120 s, so without a bound on the first event the call hangs for the whole attempt.
    monkeypatch.setattr(llm_module, "FIRST_EVENT_S", 0.05)
    answer = message([{"type": "text", "text": "The answer"}])
    model = llm(FakeStream(answer, silent=True), FakeStream(answer))
    turn = await asyncio.wait_for(model.call(SYSTEM, TOOLS, MESSAGES), timeout=2)
    assert turn.attempts == 2
    assert turn.text == "The answer"


async def test_a_call_that_never_gets_a_first_event_ends_as_a_transient_timeout(
    monkeypatch,
):
    monkeypatch.setattr(llm_module, "FIRST_EVENT_S", 0.05)
    answer = message([{"type": "text", "text": "x"}])
    model = llm(*[FakeStream(answer, silent=True) for _ in range(3)])
    with pytest.raises(anthropic.APITimeoutError) as raised:
        await asyncio.wait_for(model.call(SYSTEM, TOOLS, MESSAGES), timeout=2)
    assert llm_module.is_transient_call(raised.value)
    assert raised.value.attempts == 3


async def test_a_stream_that_started_is_not_cut_by_the_first_event_bound(monkeypatch):
    # only the wait for the FIRST event is bounded: a slow stream after it is not an outage
    monkeypatch.setattr(llm_module, "FIRST_EVENT_S", 0.2)
    answer = message([{"type": "text", "text": "slow"}])
    # the first piece comes well inside the bound, the whole stream (0.3 s) well past it
    model = llm(FakeStream(answer, pieces=["a", "b", "c"], pause=0.1))
    turn = await asyncio.wait_for(model.call(SYSTEM, TOOLS, MESSAGES), timeout=2)
    assert turn.attempts == 1


# --- what the real SDK raises in the middle of a stream (step 30 review, C1) ---------------------
# Once the HTTP 200 headers are in, the SDK does not wrap a failure in its own transport types: an
# `error` event becomes APIStatusError with status 200, a dropped body the raw httpx2 error. These
# tests run the real SDK over a mock transport, so they see exactly that.

import httpx2

_START = (
    b'event: message_start\ndata: {"type":"message_start","message":{"id":"m","type":"message",'
    b'"role":"assistant","model":"claude-haiku-5-5","content":[],"stop_reason":null,'
    b'"stop_sequence":null,"usage":{"input_tokens":10,"output_tokens":1}}}\n\n'
    b'event: content_block_start\ndata: {"type":"content_block_start","index":0,'
    b'"content_block":{"type":"text","text":""}}\n\n'
    b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,'
    b'"delta":{"type":"text_delta","text":"Back up "}}\n\n'
)
_REST = (
    b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,'
    b'"delta":{"type":"text_delta","text":"all data."}}\n\n'
    b'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n'
    b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn",'
    b'"stop_sequence":null},"usage":{"output_tokens":5}}\n\n'
    b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
)


def _error_event(kind: str) -> bytes:
    return (
        b'event: error\ndata: {"type":"error","error":{"type":"'
        + kind.encode()
        + b'","message":"x"}}\n\n'
    )


class _Dropped(httpx2.AsyncByteStream):
    async def __aiter__(self):
        yield _START
        raise httpx2.ReadTimeout("read timed out")


def _sdk_llm(first_attempt):
    """A ToolUseLLM on the real SDK: the first request gets `first_attempt`, later ones a full answer."""
    requests = []

    def handler(request):
        requests.append(request)
        headers = {"content-type": "text/event-stream"}
        if len(requests) == 1:
            if isinstance(first_attempt, httpx2.AsyncByteStream):
                return httpx2.Response(200, headers=headers, stream=first_attempt)
            return httpx2.Response(200, headers=headers, content=first_attempt)
        return httpx2.Response(200, headers=headers, content=_START + _REST)

    client = anthropic.AsyncAnthropic(
        api_key="test",
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    )
    model = ToolUseLLM("claude-haiku-5-5", "medium", 4000, client=client, sleep=no_wait)
    return model, requests


@pytest.mark.parametrize(
    "first_attempt",
    [
        _START + _error_event("overloaded_error"),
        _START + _error_event("api_error"),
        _START + _error_event("rate_limit_error"),
        _Dropped(),
    ],
    ids=["overloaded", "api_error", "rate_limit", "dropped_body"],
)
async def test_a_transient_failure_in_the_middle_of_a_real_stream_is_retried(
    first_attempt,
):
    model, requests = _sdk_llm(first_attempt)
    pieces, resets = [], []
    t = await model.call(
        SYSTEM,
        TOOLS,
        MESSAGES,
        on_token=pieces.append,
        on_stream_reset=lambda: resets.append(True),
    )
    assert len(requests) == 2 and t.attempts == 2
    assert t.text == "Back up all data." and t.stop_reason == "end_turn"
    assert resets == [True]  # the first attempt had sent "Back up "
    assert pieces == ["Back up ", "Back up ", "all data."]


async def test_a_mid_stream_error_that_is_not_transient_is_raised_at_once():
    model, requests = _sdk_llm(_START + _error_event("invalid_request_error"))
    with pytest.raises(anthropic.APIStatusError) as caught:
        await model.call(SYSTEM, TOOLS, MESSAGES)
    assert len(requests) == 1 and caught.value.attempts == 1
