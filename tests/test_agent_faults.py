"""The FAULTS= wrapper (spec §7; src/agent/faults.py)."""

import pytest
from pydantic import BaseModel

from src.agent.faults import (
    Fault,
    ToolUnavailable,
    apply_faults,
    faults_for,
    inject,
    parse_faults,
    with_retries,
)
from src.agent.tools import ToolEntry, execute


class NoArgs(BaseModel):
    pass


async def no_wait(_seconds):
    return None


def recording(sleeps):
    """An async sleep that records what it was asked to wait, and does not wait."""

    async def sleep(seconds):
        sleeps.append(seconds)

    return sleep


class Spy:
    """A tool that counts its calls and fails with a 503 the first `failures` times."""

    def __init__(self, failures: int = 0):
        self.calls = 0
        self.failures = failures

    def __call__(self, _args):
        self.calls += 1
        if self.calls <= self.failures:
            raise ToolUnavailable("503")
        return "quota rows"


async def test_parse_faults():
    assert parse_faults("503:search_corpus,duplicate") == [
        Fault(kind="503", tool="search_corpus"),
        Fault(kind="duplicate", tool=None),
    ]
    assert parse_faults("") == []
    with pytest.raises(ValueError):
        parse_faults("explode")


async def test_fault_applies_to_named_tool_only():
    faults = parse_faults("503:search_corpus")
    assert faults_for("search_corpus", faults) == [
        Fault(kind="503", tool="search_corpus")
    ]
    assert faults_for("get_service_quota", faults) == []


async def test_retry_read_only_only():
    sleeps: list[float] = []
    spy = Spy(failures=99)
    entry = with_retries(
        ToolEntry(fn=spy, args_model=NoArgs, read_only=True),
        [],
        sleep=recording(sleeps),
    )
    outcome = await execute("q", {}, {"q": entry}, timeout=1.0)
    assert spy.calls == 3
    assert sleeps == [0.5, 1.0]
    assert outcome.attempts == 3
    assert outcome.is_error
    assert outcome.text == (
        "ERROR: service unavailable (503) after 3 attempts; tell the user, do not guess"
    )

    write_spy = Spy(failures=99)
    write_entry = with_retries(
        ToolEntry(fn=write_spy, args_model=NoArgs, read_only=False),
        [],
        sleep=recording(sleeps),
    )
    outcome = await execute("w", {}, {"w": write_entry}, timeout=1.0)
    assert write_spy.calls == 1
    assert outcome.is_error
    assert outcome.attempts == 1


async def test_retry_recovers_after_one_failure():
    sleeps: list[float] = []
    spy = Spy(failures=1)
    entry = with_retries(
        ToolEntry(fn=spy, args_model=NoArgs, read_only=True),
        [],
        sleep=recording(sleeps),
    )
    outcome = await execute("q", {}, {"q": entry}, timeout=1.0)
    assert outcome.text == "quota rows"
    assert not outcome.is_error
    assert outcome.attempts == 2
    assert sleeps == [0.5]


@pytest.mark.parametrize("kind", ["timeout", "503", "429"])
async def test_injected_fault_never_reaches_the_tool(kind):
    sleeps: list[float] = []
    spy = Spy()
    entry = inject(kind, ToolEntry(fn=spy, args_model=NoArgs, read_only=True))
    entry = with_retries(entry, [Fault(kind=kind, tool=None)], sleep=recording(sleeps))
    outcome = await execute("q", {}, {"q": entry}, timeout=1.0)
    assert spy.calls == 0
    assert outcome.attempts == 3
    assert f"service unavailable ({kind})" in outcome.text
    assert outcome.faults == [kind]
    assert sleeps == [0.5, 1.0]  # injected sleep: no real wait


async def test_apply_faults_wraps_only_matching_tools():
    sleeps: list[float] = []
    search, quota = Spy(), Spy()
    registry = {
        "search_corpus": ToolEntry(fn=search, args_model=NoArgs, read_only=True),
        "get_service_quota": ToolEntry(fn=quota, args_model=NoArgs, read_only=True),
    }
    wrapped = apply_faults(
        registry, parse_faults("503:search_corpus"), sleep=recording(sleeps)
    )
    assert (await execute("search_corpus", {}, wrapped, timeout=1.0)).is_error
    ok = await execute("get_service_quota", {}, wrapped, timeout=1.0)
    assert ok.text == "quota rows"
    assert ok.faults == []
    assert search.calls == 0
    assert quota.calls == 1


async def test_owner_faults_tag_only_their_tool():
    # first MCP fault run (25.11): `duplicate` was tagged on every tool's calls in the trace
    search, record = Spy(), Spy()
    registry = {
        "search_corpus": ToolEntry(fn=search, args_model=NoArgs, read_only=True),
        "record_finding": ToolEntry(fn=record, args_model=NoArgs, read_only=False),
        "get_service_quota": ToolEntry(fn=Spy(), args_model=NoArgs, read_only=True),
    }
    wrapped = apply_faults(registry, parse_faults("duplicate,schema"), sleep=no_wait)
    assert (await execute("search_corpus", {}, wrapped, timeout=1.0)).faults == []
    assert (await execute("record_finding", {}, wrapped, timeout=1.0)).faults == [
        "duplicate"
    ]
    assert (await execute("get_service_quota", {}, wrapped, timeout=1.0)).faults == [
        "schema"
    ]


# --- a fault on the model call itself (patch 25.4) ----------------------------------------------


async def test_a_429_may_target_the_model_call():
    assert parse_faults("429:model") == [Fault(kind="429", tool="model")]


@pytest.mark.parametrize("kind", ["timeout", "schema", "duplicate"])
async def test_only_a_429_or_a_503_targets_the_model_call(kind):
    with pytest.raises(ValueError, match="model"):
        parse_faults(f"{kind}:model")


async def test_model_fault_leaves_every_tool_alone():
    search, record = Spy(), Spy()
    registry = {
        "search_corpus": ToolEntry(fn=search, args_model=NoArgs, read_only=True),
        "record_finding": ToolEntry(fn=record, args_model=NoArgs, read_only=False),
    }
    wrapped = apply_faults(registry, parse_faults("429:model"), sleep=no_wait)
    for name in registry:
        outcome = await execute(name, {}, wrapped, timeout=1.0)
        assert not outcome.is_error
        assert outcome.faults == []
    assert (search.calls, record.calls) == (1, 1)


async def test_injected_model_error_is_one_the_retry_layer_retries():
    import anthropic

    from src.agent.faults import rate_limited
    from src.extract.llm.claude import is_transient, retry_after

    error = rate_limited()
    assert isinstance(error, anthropic.RateLimitError)
    assert error.status_code == 429
    assert is_transient(error)
    assert retry_after(error) is None  # no header: the exponential backoff applies


# --- 503:model, the provider outage (HW 4, spec §12) ---------------------------------------------

SYSTEM = [{"type": "text", "text": "system"}]
TOOLS: list[dict] = []
MSGS = [{"role": "user", "content": "q"}]


class RecordingLLM:
    """A model client whose call runs `before_attempt` three times, as the real retry would."""

    def __init__(self):
        self.calls = 0

    async def call(self, system, tools, messages, *, before_attempt=None, **kwargs):
        self.calls += 1
        error = None
        for _ in range(3):
            try:
                if before_attempt is not None:
                    before_attempt()
                return "answer"
            except Exception as caught:  # noqa: BLE001 - the last one is raised below
                error = caught
        raise error


def test_503_may_target_the_model():
    assert parse_faults("503:model") == [Fault(kind="503", tool="model")]


async def test_503_model_fails_every_attempt_of_every_call():
    import anthropic

    from src.agent.faults import model_with_faults
    from src.extract.llm.claude import is_transient

    llm = model_with_faults(RecordingLLM(), parse_faults("503:model"))
    for _ in range(2):
        with pytest.raises(anthropic.APIStatusError) as caught:
            await llm.call(SYSTEM, TOOLS, MSGS)
        assert caught.value.status_code == 503
        assert is_transient(caught.value)


async def test_429_model_still_fails_only_the_first_two_attempts():
    from src.agent.faults import model_with_faults

    llm = model_with_faults(RecordingLLM(), parse_faults("429:model"))
    assert await llm.call(SYSTEM, TOOLS, MSGS) == "answer"
    assert await llm.call(SYSTEM, TOOLS, MSGS) == "answer"
