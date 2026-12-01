"""ToolUseLLM (src/agent/llm.py), without network.

A fake SDK client records each request and plays back scripted responses, so these tests pin the
request shape of D19 (no sampling parameters, effort in output_config), prompt caching on the stable
prefix, how a turn's blocks are kept for the history (spec §6), a refusal, the price and the retry.
"""

import anthropic
import httpx
import pytest
from anthropic.types import Message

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


class FakeMessages:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def create(self, **kwargs):
        self.requests.append(kwargs)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class FakeClient:
    def __init__(self, responses):
        self.messages = FakeMessages(responses)


def llm(*responses):
    return ToolUseLLM(
        "claude-haiku-5-5",
        "medium",
        4000,
        client=FakeClient(responses),
        sleep=lambda _: None,
    )


def test_request_has_no_sampling_params():
    client = llm(message([TEXT]))
    client.call(SYSTEM, TOOLS, MESSAGES)
    request = client._client.messages.requests[0]
    assert request["model"] == "claude-haiku-5-5"
    assert request["max_tokens"] == 4000
    assert request["output_config"] == {"effort": "medium"}
    for banned in ("temperature", "top_p", "top_k", "thinking", "tool_choice"):
        assert banned not in request


def test_cache_control_on_last_tool_and_system():
    client = llm(message([TEXT]))
    client.call(SYSTEM, TOOLS, MESSAGES)
    request = client._client.messages.requests[0]
    # Tools render before system, so these two breakpoints cover the whole stable prefix.
    assert request["tools"][-1]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in request["tools"][0]
    assert request["system"][-1]["cache_control"] == {"type": "ephemeral"}
    # The caller's lists are not edited: the next request of the loop sends them again unchanged.
    assert "cache_control" not in TOOLS[-1]
    assert "cache_control" not in SYSTEM[-1]


def test_thinking_blocks_kept_in_content():
    turn = llm(message([THINKING, TEXT, TOOL_USE], stop_reason="tool_use")).call(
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


def test_refusal_has_no_tool_uses():
    turn = llm(message([], stop_reason="refusal")).call(SYSTEM, TOOLS, MESSAGES)
    assert turn.stop_reason == "refusal"
    assert turn.tool_uses == []
    assert turn.text == ""


def test_truncated_response_is_not_parsed_for_tools():
    # A response cut at max_tokens may carry a half-built tool call: it is never run (spec §6).
    turn = llm(message([TEXT, TOOL_USE], stop_reason="max_tokens")).call(
        SYSTEM, TOOLS, MESSAGES
    )
    assert turn.stop_reason == "max_tokens"
    assert turn.tool_uses == []


def test_turn_cost_with_cache():
    # Haiku 5.5: $0.10 / $0.50 per MTok. Prompt caching docs: a cache read costs 0.1x the base
    # input price, a 5-minute cache write 1.25x.
    assert turn_cost("claude-haiku-5-5", 1_000_000, 0, 0, 0) == pytest.approx(0.10)
    assert turn_cost("claude-haiku-5-5", 0, 1_000_000, 0, 0) == pytest.approx(0.50)
    assert turn_cost("claude-haiku-5-5", 0, 0, 1_000_000, 0) == pytest.approx(0.010)
    assert turn_cost("claude-haiku-5-5", 0, 0, 0, 1_000_000) == pytest.approx(0.125)


def test_turn_reports_cache_tokens_and_cost():
    usage = {
        "input_tokens": 1000,
        "output_tokens": 500,
        "cache_read_input_tokens": 2000,
        "cache_creation_input_tokens": 0,
    }
    turn = llm(message([TEXT], usage=usage)).call(SYSTEM, TOOLS, MESSAGES)
    assert turn.input_tokens == 1000
    assert turn.cache_read_tokens == 2000
    assert turn.cache_write_tokens == 0
    assert turn.cost_usd == pytest.approx(
        (1000 * 0.10 + 500 * 0.50 + 2000 * 0.010) / 1e6
    )


def test_transient_error_retried():
    overloaded = anthropic.APIStatusError(
        "overloaded",
        response=httpx.Response(
            529, request=httpx.Request("POST", "https://api.anthropic.com")
        ),
        body=None,
    )
    turn = llm(overloaded, message([TEXT])).call(SYSTEM, TOOLS, MESSAGES)
    assert turn.attempts == 2
    assert turn.text == "I will search the corpus."


def test_prompt_above_price_limit_fails_loudly():
    usage = {
        "input_tokens": 60_000,
        "output_tokens": 10,
        "cache_read_input_tokens": 50_000,
    }
    with pytest.raises(ValueError, match="100K"):
        llm(message([TEXT], usage=usage)).call(SYSTEM, TOOLS, MESSAGES)


# --- the request's time limit across the retries (patch 25.1) ----------------------------------


class TimingOut:
    """A client whose every call waits out its `timeout` on the fake clock, then times out."""

    def __init__(self, clock):
        self.clock = clock
        self.timeouts = []
        self.messages = self

    def create(self, **kwargs):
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

    def sleep(self, seconds):
        self.now += seconds


def test_deadline_holds_across_the_retries():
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
        model.call(SYSTEM, TOOLS, MESSAGES, timeout_s=120, deadline_s=200)
    # 120 s, 1 s of backoff, then only the 79 s that are left; no third attempt, no more waiting
    assert client.timeouts == [120, 79]
    assert clock.now - 500.0 <= 200


def test_backoff_is_cut_to_the_time_left():
    from src.agent.llm import DeadlineExceeded

    clock = FakeClock()
    slept = []

    def sleep(seconds):
        slept.append(seconds)
        clock.sleep(seconds)

    class Busy(TimingOut):
        def create(self, **kwargs):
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
        model.call(SYSTEM, TOOLS, MESSAGES, timeout_s=30, deadline_s=30)
    assert slept == [25]  # the API asked for 60 s; 25 s were left
    assert clock.now - 500.0 <= 30


def test_without_a_deadline_the_retries_are_as_before():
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
        model.call(SYSTEM, TOOLS, MESSAGES, timeout_s=120)
    assert client.timeouts == [120, 120, 120]


def test_last_attempt_that_uses_up_the_time_is_a_deadline_not_an_error():
    """Review of patch 25.1: two fast 529s, then a timeout that ends exactly at the deadline."""
    from src.agent.llm import DeadlineExceeded

    clock = FakeClock()

    class TwoBusyThenSlow:
        def __init__(self):
            self.timeouts = []
            self.messages = self

        def create(self, **kwargs):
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
        model.call(SYSTEM, TOOLS, MESSAGES, timeout_s=120, deadline_s=100)
    assert len(client.timeouts) == 3
    assert clock.now - 500.0 == pytest.approx(100)


# --- a fault on the model call itself (patch 25.4) ----------------------------------------------


def rate_limit():
    from src.agent.faults import rate_limited

    return (
        rate_limited()
    )  # the error the fault itself raises, built on the SDK's own HTTP library


def test_before_attempt_failure_is_an_attempt_of_the_call():
    # a failure the hook raises is retried by call_with_retry like one the API raised: two waits
    # (1 s, 2 s), three attempts, and the API is reached once, by the attempt that passed the hook
    waits = []
    failures = [rate_limit(), rate_limit()]

    def fail_twice():
        if failures:
            raise failures.pop(0)

    client = FakeClient([message([TEXT])])
    model = ToolUseLLM(
        "claude-haiku-5-5", "medium", 4000, client=client, sleep=waits.append
    )
    turn = model.call(SYSTEM, TOOLS, MESSAGES, before_attempt=fail_twice)
    assert turn.attempts == 3
    assert waits == [1.0, 2.0]
    assert len(client.messages.requests) == 1
    assert turn.text == "I will search the corpus."


def test_before_attempt_failures_stay_inside_the_deadline():
    # the injected failures and their backoff count against the request's time like real ones
    from src.agent.llm import DeadlineExceeded

    clock = FakeClock()
    waits = []

    def sleep(seconds):
        waits.append(seconds)
        clock.sleep(seconds)

    def always_fail():
        raise rate_limit()

    client = FakeClient([message([TEXT])])
    model = ToolUseLLM(
        "claude-haiku-5-5", "medium", 4000, client=client, sleep=sleep, clock=clock
    )
    with pytest.raises(DeadlineExceeded):
        model.call(SYSTEM, TOOLS, MESSAGES, deadline_s=2.0, before_attempt=always_fail)
    assert waits == [
        1.0,
        1.0,
    ]  # the second backoff of 2 s is cut to the second that is left
    assert client.messages.requests == []


def test_model_fault_costs_the_first_call_two_attempts():
    from src.agent.faults import model_with_faults, parse_faults

    waits = []
    client = FakeClient([message([TEXT]), message([TEXT])])
    real = ToolUseLLM(
        "claude-haiku-5-5", "medium", 4000, client=client, sleep=waits.append
    )
    faulty = model_with_faults(real, parse_faults("429:model"))
    first = faulty.call(SYSTEM, TOOLS, MESSAGES, timeout_s=30.0, deadline_s=200.0)
    second = faulty.call(SYSTEM, TOOLS, MESSAGES, timeout_s=30.0, deadline_s=200.0)
    assert (first.attempts, second.attempts) == (3, 1)
    assert waits == [1.0, 2.0]
    assert (
        len(client.messages.requests) == 2
    )  # the two failed attempts never reached the API


def test_no_model_fault_keeps_the_client_as_it_is():
    from src.agent.faults import model_with_faults, parse_faults

    real = llm(message([TEXT]))
    assert model_with_faults(real, []) is real
    assert model_with_faults(real, parse_faults("503:search_corpus,duplicate")) is real
    # the kind does not decide it, the target does: t22c runs with 429:get_architecture
    assert model_with_faults(real, parse_faults("429:get_architecture")) is real
    assert model_with_faults(real, parse_faults("429")) is real


def _retried_twice(sleep, clock):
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
    return model.call(SYSTEM, TOOLS, MESSAGES, before_attempt=fail_twice)


def test_backoff_ms_is_the_time_the_call_spent_waiting():
    clock = FakeClock()
    turn = _retried_twice(clock.sleep, clock)
    assert turn.attempts == 3
    assert turn.backoff_ms == 3000  # 1 s + 2 s, read from the clock around each wait
    assert turn.latency_ms == 3000  # the fake API answers in no time


def test_backoff_ms_is_measured_not_requested():
    # a sleep that does not wait (the evals pass one to the tool wrapper) leaves nothing to
    # measure: three attempts alone must not read as a backoff that happened
    clock = FakeClock()
    turn = _retried_twice(lambda _: None, clock)
    assert turn.attempts == 3
    assert turn.backoff_ms == 0


def test_backoff_ms_is_zero_without_a_retry():
    assert llm(message([TEXT])).call(SYSTEM, TOOLS, MESSAGES).backoff_ms == 0
