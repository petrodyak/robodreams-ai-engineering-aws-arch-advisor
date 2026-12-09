"""The rate limit and the daily budget of a key, in Redis (spec §8).

- Every key starts with `aaa:` and carries the key's *name*, never the key.
- **Rate limit:** a fixed one-minute window. `INCR aaa:rl:<name>:<minute>` and `EXPIRE` of the same
  key go in one `MULTI`/`EXEC` transaction, so a counter never stays without its expiry when the
  process dies between the two. Above the limit: 429 `rate_limited`, `Retry-After` the seconds left
  in the minute.
- **Daily budget:** `aaa:budget:<name>:<UTC date>` holds what the key spent that day, in integer
  micro-dollars (sums of floats would drift), and `aaa:budget:*:<UTC date>` what all keys spent
  together ("*" is no character of a key name). Before a run `reserve` checks that the request's
  `max_usd` fits both, and only then adds it to both, in one optimistic transaction (patch 40.4):
  `WATCH` the two sums, read them, and `MULTI`/`EXEC` the two `INCRBY` only when both fit. A
  refusal writes nothing (F110: the old way added first and gave back with a second command, which
  a dropped connection could skip, keeping the reservation for the rest of the day), and two
  requests at the edge cannot both pass: when a sum changes between the read and the `EXEC`, Redis
  refuses the `EXEC` and the reservation is read again. Over either limit: 429
  `budget_exhausted`, the message says which, `Retry-After` the seconds to midnight UTC. After the
  run `settle` replaces the reservation by the real cost in both sums. A Lua script would do the
  same in one command; the tests' fake Redis runs Lua only with a package this project does not
  have, and adding it would change `uv.lock`.
- **Every route with a key** (patch 40.4): `check_requests` counts `aaa:req:key:<name>:<minute>`
  for every request of a known key and `aaa:req:fail:<host>:<minute>` for every refused one, so a
  key guessed from one host is a 429 past its limit. It fails open (see the function).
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

from redis.exceptions import RedisError, WatchError

from src.api.errors import ApiError

log = logging.getLogger("src.api")

PREFIX = "aaa:"
REDIS_RETRY_S = 5  # Retry-After of a 503 while Redis is not reachable
MICRO = 1_000_000  # micro-dollars per dollar
BUDGET_TTL_S = 2 * 24 * 3600  # a day's counter outlives its day, for the metrics
TOTAL = "*"  # the name of the sum of all keys: no key name holds "*" (auth.NAME_RE)
RESERVE_TRIES = (
    20  # reads of the two sums before a reservation under contention gives up
)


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


async def check_requests(redis: Any, bucket: str, limit: int, *, now: float) -> None:
    """Counts one request of `bucket` in the current minute; above `limit` it is 429 (patch 40.4).

    The limit of every route with a key (`key:<name>`) and of refused keys from one client host
    (`fail:<host>`), under `aaa:req:`. It **fails open**: a Redis error is a warning and the
    request goes on. Only the limits that guard spend fail closed (`check_rate` and the budget
    above): a refused poll of a job or a list of approvals costs nothing, and these routes must not
    stop with Redis.
    """
    if redis is None:
        return
    minute = int(now // 60)
    key = f"{PREFIX}req:{bucket}:{minute}"
    try:
        async with redis.pipeline(transaction=True) as pipe:
            pipe.incr(key)
            pipe.expire(key, 60)
            count, _ = await pipe.execute()
    except RedisError as error:
        log.warning("Redis is not reachable (check_requests): %s", error)
        return
    if count > limit:
        raise ApiError(
            429,
            "rate_limited",
            f"more than {limit} requests a minute"
            + (
                " with a refused key from this host"
                if bucket.startswith("fail:")
                else ""
            ),
            retry_after=max(1, math.ceil((minute + 1) * 60 - now)),
        )


@dataclass(frozen=True)
class Reservation:
    key: str  # the Redis key, with the UTC date of the reservation
    micro_usd: int
    total_key: str | None = (
        None  # the sum of all keys of the same day; None: no total cap
    )


def _budget_key(name: str, now: datetime) -> str:
    return f"{PREFIX}budget:{name}:{now.astimezone(UTC).date().isoformat()}"


def _micro(usd: float) -> int:
    return round(usd * MICRO)


def _exhausted(message: str, now: datetime) -> ApiError:
    utc = now.astimezone(UTC)
    midnight = datetime(utc.year, utc.month, utc.day, tzinfo=UTC) + timedelta(days=1)
    return ApiError(
        429,
        "budget_exhausted",
        message,
        retry_after=max(1, math.ceil((midnight - utc).total_seconds())),
    )


@guarded
async def reserve(
    redis: Any,
    name: str,
    usd: float,
    daily_usd: float,
    *,
    now: datetime,
    total_usd: float | None = None,
) -> Reservation:
    """Reserves `usd` of the key's daily budget and of the service's (`total_usd`, None: no cap).

    429 `budget_exhausted` when it does not fit either; then nothing is written.
    """
    key = _budget_key(name, now)
    total_key = _budget_key(TOTAL, now) if total_usd is not None else None
    watched = [key] if total_key is None else [key, total_key]
    amount = _micro(usd)
    async with redis.pipeline(transaction=True) as pipe:
        for _ in range(RESERVE_TRIES):
            try:
                await pipe.watch(*watched)
                spent = int(await pipe.get(key) or 0)
                if spent + amount > _micro(daily_usd):
                    raise _exhausted(
                        f"this key has spent its ${daily_usd:.2f} for today (UTC)", now
                    )
                if total_key is not None and total_usd is not None:
                    everyone = int(await pipe.get(total_key) or 0)
                    if everyone + amount > _micro(total_usd):
                        raise _exhausted(
                            f"all keys together have spent the service's ${total_usd:.2f} "
                            "for today (UTC)",
                            now,
                        )
                pipe.multi()
                for counter in watched:
                    pipe.incrby(counter, amount)
                    pipe.expire(counter, BUDGET_TTL_S)
                await pipe.execute()
                return Reservation(key, amount, total_key)
            except WatchError:
                continue  # another request moved a sum since the read: read again
    raise ApiError(
        503,
        "busy",
        "too many requests reserve the budget at once; try again shortly",
        retry_after=1,
    )


async def settle(redis: Any, reservation: Reservation, spent_usd: float) -> None:
    """Replaces the reservation by what the request spent. Raises a Redis error: the caller logs it."""
    delta = _micro(spent_usd) - reservation.micro_usd
    if delta:
        # with its EXPIRE: a key lost since the reservation (a Redis restarted without persistence)
        # is created again by INCRBY, and must not stay forever
        async with redis.pipeline(transaction=True) as pipe:
            for counter in filter(None, (reservation.key, reservation.total_key)):
                pipe.incrby(counter, delta)
                pipe.expire(counter, BUDGET_TTL_S)
            await pipe.execute()


async def budget_share(
    redis: Any, name: str, daily_usd: float, *, now: datetime
) -> float:
    """The share of the key's daily budget used today (a saturation metric, step 35)."""
    spent = int(await redis.get(_budget_key(name, now)) or 0)
    return spent / _micro(daily_usd)
