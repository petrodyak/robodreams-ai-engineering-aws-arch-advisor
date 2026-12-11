"""The asynchronous retry helper keeps the rules and the numbers of the synchronous one (step 30)."""

import pytest

from src.agent.retry import call_with_retry_async
from src.extract.llm.base import BASE_DELAY_S, MAX_ATTEMPTS, MAX_RETRY_AFTER_S


class Transient(Exception):
    def __init__(self, hint: float | None = None):
        super().__init__("transient")
        self.hint = hint


def is_transient(error: Exception) -> bool:
    return isinstance(error, Transient)


def script(*outcomes):
    """An async callable that returns or raises the outcomes in order."""
    left = list(outcomes)

    async def fn():
        outcome = left.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    return fn


def recorder():
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    return sleeps, sleep


async def test_returns_the_result_and_the_attempt_count():
    sleeps, sleep = recorder()
    assert await call_with_retry_async(script("ok"), is_transient, sleep=sleep) == (
        "ok",
        1,
    )
    assert sleeps == []


async def test_retries_a_transient_error_with_doubling_backoff():
    sleeps, sleep = recorder()
    fn = script(Transient(), Transient(), "ok")
    assert await call_with_retry_async(fn, is_transient, sleep=sleep) == ("ok", 3)
    assert sleeps == [BASE_DELAY_S, 2 * BASE_DELAY_S]


async def test_waits_for_retry_after_when_it_is_longer_and_caps_it():
    sleeps, sleep = recorder()
    fn = script(Transient(hint=5.0), Transient(hint=1000.0), "ok")
    result = await call_with_retry_async(
        fn, is_transient, retry_after=lambda e: e.hint, sleep=sleep
    )
    assert result == ("ok", 3)
    assert sleeps == [5.0, MAX_RETRY_AFTER_S]


async def test_a_non_transient_error_is_raised_at_once_with_attempts_1():
    sleeps, sleep = recorder()
    with pytest.raises(ValueError) as caught:
        await call_with_retry_async(
            script(ValueError("bad")), is_transient, sleep=sleep
        )
    assert caught.value.attempts == 1
    assert sleeps == []


async def test_the_last_transient_error_is_raised_with_attempts_set():
    sleeps, sleep = recorder()
    fn = script(*[Transient() for _ in range(MAX_ATTEMPTS)])
    with pytest.raises(Transient) as caught:
        await call_with_retry_async(fn, is_transient, sleep=sleep)
    assert caught.value.attempts == MAX_ATTEMPTS
    assert len(sleeps) == MAX_ATTEMPTS - 1
