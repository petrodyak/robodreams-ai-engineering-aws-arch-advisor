"""The asynchronous counterpart of `call_with_retry` (HW 4, ADR-0015).

`src/extract/` is not edited in HW 4 (spec D26), so the agent gets its own coroutine here. It
imports the constants of the synchronous helper, so the two cannot drift apart in their numbers:
three attempts, backoff of 1 s then 2 s, a server's `retry-after` honoured up to 60 s.
"""

import asyncio
from collections.abc import Awaitable, Callable

from src.extract.llm.base import BASE_DELAY_S, MAX_ATTEMPTS, MAX_RETRY_AFTER_S


async def call_with_retry_async[T](
    fn: Callable[[], Awaitable[T]],
    is_transient: Callable[[Exception], bool],
    *,
    retry_after: Callable[[Exception], float | None] = lambda _: None,
    max_attempts: int = MAX_ATTEMPTS,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> tuple[T, int]:
    """Await `fn()` until it succeeds; return its result and the number of attempts.

    The same rules as the synchronous helper: a transient error is retried with exponential
    backoff, or after the server's hint when that is longer (capped); any other error, or the
    last transient one, is re-raised with `.attempts` attached. A cancellation is never caught.
    """
    for attempt in range(1, max_attempts + 1):
        try:
            return await fn(), attempt
        except Exception as error:
            if not is_transient(error) or attempt == max_attempts:
                error.attempts = attempt  # type: ignore[attr-defined]
                raise
            delay = BASE_DELAY_S * 2 ** (attempt - 1)
            hint = retry_after(error)
            if hint is not None:
                delay = max(delay, min(hint, MAX_RETRY_AFTER_S))
            await sleep(delay)
    raise AssertionError("unreachable")  # the loop always returns or raises
