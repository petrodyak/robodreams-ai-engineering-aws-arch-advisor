"""One process of the service at a time (review P8, patch 40.5).

The run slots, the job counter, the circuit's window and the rebuilt sandbox live in the process;
a second one on the same Redis (`--workers 2`, or a restart that overlaps the old process) would
split them silently. The process takes a lease in Redis at the start and renews it while it runs.

- **A restart waits.** After a kill the old lease lives up to `ttl_s` (30 s): `acquire` polls for
  `wait_s` (35 s) instead of failing at once. The container's health check has `start_period` 180 s,
  so the wait does not count as unhealthy.
- **A Redis that is down is not a reason to stop** (as for every other use of Redis): `acquire`
  warns and the process starts without a lease.
- **Only the holder lets go.** The value is a random token of this process; `release` and the
  renewal act through WATCH/MULTI, the pattern of `limits.py`, so they never touch another
  process's key.
"""

import asyncio
import logging
import uuid

from redis.exceptions import RedisError, WatchError

log = logging.getLogger("src.api")

KEY = "aaa:instance"
DOWN = (RedisError, OSError, TimeoutError)

TAKEN = (
    "another process of the service is running: the run slots, the jobs and the sandbox need "
    "exactly one"
)


class Lease:
    # the polling interval of `acquire`; a class attribute so a test can make it short
    poll_s: float = 0.5

    def __init__(self, redis, *, ttl_s: int = 30, renew_s: int = 10) -> None:
        self.redis = redis
        self.ttl_s = ttl_s
        self.renew_s = renew_s
        self.token = uuid.uuid4().hex
        self.held = (
            False  # False after a start without Redis: run and release do nothing
        )

    async def acquire(self, wait_s: float = 35) -> bool:
        """True when this process holds the lease, or when Redis is down (a warning, no lease)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait_s
        while True:
            try:
                if await self.redis.set(KEY, self.token, nx=True, ex=self.ttl_s):
                    self.held = True
                    return True
            except DOWN as error:
                log.warning("no lease was taken, Redis is not reachable: %s", error)
                return True
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(self.poll_s)

    async def _renew(self) -> None:
        async with self.redis.pipeline(transaction=True) as pipe:
            try:
                await pipe.watch(KEY)
                holder = await pipe.get(KEY)
                if holder is not None and holder.decode() != self.token:
                    log.warning(
                        "the lease is held by another process: this one is a second"
                    )
                    return
                pipe.multi()  # an expired key is taken again, a live one is extended
                pipe.set(KEY, self.token, ex=self.ttl_s)
                await pipe.execute()
            except WatchError:
                log.warning("the lease changed during its renewal")

    async def run(self) -> None:
        """Renew until cancelled; a failure of one renewal is logged, never raised."""
        if not self.held:
            return
        while True:
            await asyncio.sleep(self.renew_s)
            try:
                await self._renew()
            except DOWN as error:
                log.warning("the lease was not renewed: %s", error)

    async def release(self) -> None:
        """Delete the key only when it still holds this process's token."""
        if not self.held:
            return
        self.held = False
        try:
            async with self.redis.pipeline(transaction=True) as pipe:
                await pipe.watch(KEY)
                holder = await pipe.get(KEY)
                if holder is not None and holder.decode() == self.token:
                    pipe.multi()
                    pipe.delete(KEY)
                    await pipe.execute()
        except WatchError:
            pass  # another process took it between the read and the delete: not ours any more
        except DOWN as error:
            log.warning("the lease was not given back: %s", error)
