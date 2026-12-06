"""The rate limit and the daily budget of a key, in Redis (spec §8).

- Every key starts with `aaa:` and carries the key's *name*, never the key.
- **Rate limit:** a fixed one-minute window. `INCR aaa:rl:<name>:<minute>` and `EXPIRE` of the same
  key go in one `MULTI`/`EXEC` transaction, so a counter never stays without its expiry when the
  process dies between the two. Above the limit: 429 `rate_limited`, `Retry-After` the seconds left
  in the minute.
- **Daily budget:** `aaa:budget:<name>:<UTC date>` holds what the key spent that day, in integer
  micro-dollars (sums of floats would drift). Before a run `reserve` adds the request's `max_usd`
  and reads the new sum in the same command (`INCRBY`); above the key's daily limit the reservation
  is given back and the request is 429 `budget_exhausted`, `Retry-After` the seconds to midnight
  UTC. Two requests at the edge cannot both pass: Redis runs the two `INCRBY` one after the other.
  After the run `settle` replaces the reservation by the real cost.
- **Redis is down:** the limits fail closed (503 `not_ready`): an unlimited service is the failure
  this layer exists to prevent. `guarded` turns a Redis error, or no client at all, into that 503.
"""

import functools
import logging
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from redis.exceptions import RedisError

from src.api.errors import ApiError

log = logging.getLogger("src.api")

PREFIX = "aaa:"
REDIS_RETRY_S = 5  # Retry-After of a 503 while Redis is not reachable
MICRO = 1_000_000  # micro-dollars per dollar
BUDGET_TTL_S = 2 * 24 * 3600  # a day's counter outlives its day, for the metrics


def _down() -> ApiError:
    return ApiError(
        503,
        "not_ready",
        "the limits store (Redis) is not reachable; try again shortly",
        retry_after=REDIS_RETRY_S,
    )


def guarded[**P, T](fn: Callable[P, Awaitable[T]]) -> Callable[P, Awaitable[T]]:
    """A Redis error, or no Redis client, becomes 503 `not_ready` (the limits fail closed)."""

    @functools.wraps(fn)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> T:
        if args and args[0] is None:
            raise _down()
        try:
            return await fn(*args, **kwargs)
        except RedisError as error:
            log.warning("Redis is not reachable (%s): %s", fn.__name__, error)
            raise _down() from None

    return wrapper


@guarded
async def check_rate(redis: Any, name: str, limit: int, *, now: float) -> None:
    """Counts one request of `name` in the current minute; above `limit` it is 429."""
    minute = int(now // 60)
    key = f"{PREFIX}rl:{name}:{minute}"
    async with redis.pipeline(transaction=True) as pipe:
        pipe.incr(key)
        pipe.expire(key, 60)
        count, _ = await pipe.execute()
    if count > limit:
        retry_after = max(1, math.ceil((minute + 1) * 60 - now))
        raise ApiError(
            429,
            "rate_limited",
            f"more than {limit} requests a minute for this key",
            retry_after=retry_after,
        )


@dataclass(frozen=True)
class Reservation:
    key: str  # the Redis key, with the UTC date of the reservation
    micro_usd: int


def _budget_key(name: str, now: datetime) -> str:
    return f"{PREFIX}budget:{name}:{now.astimezone(UTC).date().isoformat()}"


def _micro(usd: float) -> int:
    return round(usd * MICRO)


@guarded
async def reserve(
    redis: Any, name: str, usd: float, daily_usd: float, *, now: datetime
) -> Reservation:
    """Reserves `usd` of the key's daily budget; 429 `budget_exhausted` when it does not fit."""
    key = _budget_key(name, now)
    amount = _micro(usd)
    async with redis.pipeline(transaction=True) as pipe:
        pipe.incrby(key, amount)
        pipe.expire(key, BUDGET_TTL_S)
        total, _ = await pipe.execute()
    if total > _micro(daily_usd):
        await redis.decrby(key, amount)
        utc = now.astimezone(UTC)
        midnight = datetime(utc.year, utc.month, utc.day, tzinfo=UTC) + timedelta(
            days=1
        )
        raise ApiError(
            429,
            "budget_exhausted",
            f"this key has spent its ${daily_usd:.2f} for today (UTC)",
            retry_after=max(1, math.ceil((midnight - utc).total_seconds())),
        )
    return Reservation(key, amount)


async def settle(redis: Any, reservation: Reservation, spent_usd: float) -> None:
    """Replaces the reservation by what the request spent. Raises a Redis error: the caller logs it."""
    delta = _micro(spent_usd) - reservation.micro_usd
    if delta:
        # with its EXPIRE: a key lost since the reservation (a Redis restarted without persistence)
        # is created again by INCRBY, and must not stay forever
        async with redis.pipeline(transaction=True) as pipe:
            pipe.incrby(reservation.key, delta)
            pipe.expire(reservation.key, BUDGET_TTL_S)
            await pipe.execute()


async def budget_share(
    redis: Any, name: str, daily_usd: float, *, now: datetime
) -> float:
    """The share of the key's daily budget used today (a saturation metric, step 35)."""
    spent = int(await redis.get(_budget_key(name, now)) or 0)
    return spent / _micro(daily_usd)
