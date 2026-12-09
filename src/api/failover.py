"""What a request does when the model provider fails (spec §12).

- **`classify`** names a model call's final error: `outage` is the provider's (a 429, a 5xx, a
  timeout, a broken connection: what HW 3 retries), `not_configured` is a refused model key (401,
  403: a configuration error, never the provider's outage), `bug` is anything else (another 4xx is
  a request this code built wrongly).
- **`Circuit`** counts the failed model calls in a row, one per call after its retries. After
  `failures` of them it opens for `open_s`: requests skip the model. Then exactly one request is let
  through (the probe); its success closes the circuit, its failure opens it again. The probe is held
  until it reports, however long its run takes: the hold expires after `probe_s` (the longest run
  plus a margin) only as a safety net, and a request that ends without reporting gives it back
  (`release_probe`, which frees only the hold that request took). The state is in Redis
  (`aaa:circuit:*`), so every process of the service sees one circuit. A Redis that is down
  counts as a closed circuit, with a warning: the limits already refuse when Redis is down, the
  circuit must not add a second refusal for the same cause.
- **`after_failure`** is the order of §12 for an outage: a request that already queued an approval
  answers with its partial result (the client must learn of the approval); else a cached answer,
  stale or not; else 503 `provider_unavailable`.
"""

import logging
import secrets
from typing import TYPE_CHECKING, Any, Literal

import anthropic
from redis.exceptions import RedisError, WatchError

from src.agent.llm import is_transient_call
from src.api.limits import PREFIX

if TYPE_CHECKING:
    from src.api.cache import CachedAnswer
    from src.api.runs import AgentRun

log = logging.getLogger("src.api")

Kind = Literal["outage", "not_configured", "bug"]
Choice = Literal["partial", "cached", "unavailable"]


def classify(error: BaseException) -> Kind:
    if isinstance(error, Exception) and is_transient_call(error):
        return "outage"
    if isinstance(
        error, anthropic.AuthenticationError | anthropic.PermissionDeniedError
    ):
        return "not_configured"
    return "bug"


def after_failure(run: "AgentRun | None", cached: "CachedAnswer | None") -> Choice:
    if run is not None and run.pending:
        return "partial"
    if cached is not None:
        return "cached"
    return "unavailable"


FAILURES = f"{PREFIX}circuit:failures"
OPEN_UNTIL = f"{PREFIX}circuit:open_until"
PROBE = f"{PREFIX}circuit:probe"


class Circuit:
    def __init__(
        self, redis: Any, *, failures: int, open_s: int, probe_s: int | None = None
    ):
        self.redis = redis
        self.failures = failures
        self.open_s = open_s
        # a probe runs as long as a run may (max_seconds), not open_s: a hold that expired
        # sooner would let a second probe through while the first is still running (F83)
        self.probe_s = open_s if probe_s is None else probe_s
        self.probe_token: str | None = (
            None  # the hold this object's last `acquire` took
        )

    async def _open_until(self) -> float | None:
        raw = await self.redis.get(OPEN_UNTIL)
        return None if raw is None else float(raw)

    async def acquire(self, *, now: float) -> Literal["closed", "probe", "open"]:
        """ "closed": call the model; "probe": call it, this caller is the one probe; "open": skip."""
        try:
            until = await self._open_until()
            if until is None:
                return "closed"
            if now < until:
                return "open"
            # half-open: the first caller takes the probe and holds it until it reports or
            # gives it back; probe_s only bounds a hold that nobody ever releases
            token = secrets.token_hex(8)
            if await self.redis.set(PROBE, token, nx=True, ex=self.probe_s):
                self.probe_token = token
                return "probe"
            return "open"
        except RedisError as error:
            log.warning("the circuit was not read (counted as closed): %s", error)
            return "closed"

    async def allow(self, *, now: float) -> bool:
        """True when a model call may be made: closed, or this caller is the one probe."""
        return await self.acquire(now=now) != "open"

    async def release_probe(self, token: str | None) -> None:
        """Gives back the hold `token` names, if it is still the probe's: the next request probes.

        A late release (a cancel long after a failure re-opened the circuit) must not free the
        hold of a newer probe, so the key is deleted only while it holds this token.
        """
        if token is None:
            return
        try:
            async with self.redis.pipeline(transaction=True) as pipe:
                await pipe.watch(PROBE)
                holder = await pipe.get(PROBE)
                if holder is not None and holder.decode() == token:
                    pipe.multi()
                    pipe.delete(PROBE)
                    await pipe.execute()
        except WatchError:
            pass  # the hold changed between the read and the delete: not ours any more
        except RedisError as error:
            log.warning("the circuit's probe was not released: %s", error)

    async def record(self, ok: bool, *, now: float) -> None:
        try:
            if ok:
                await self.redis.delete(FAILURES, OPEN_UNTIL, PROBE)
                return
            count = int(await self.redis.incr(FAILURES))
            if count >= self.failures:  # also a failed probe: the count was not reset
                await self.redis.set(OPEN_UNTIL, now + self.open_s)
                await self.redis.delete(PROBE)
        except RedisError as error:
            log.warning("the circuit did not hear a model call: %s", error)

    async def is_open(self, *, now: float) -> bool:
        """True while requests skip the model (not in the probe's half-open time)."""
        try:
            until = await self._open_until()
        except RedisError as error:
            log.warning("the circuit was not read (counted as closed): %s", error)
            return False
        return until is not None and now < until


def circuit_of(res: Any) -> Circuit:
    """The service's circuit over its Redis (config/api.yaml): cheap, built per use."""
    api = res.settings.api
    return Circuit(
        res.redis,
        failures=api.circuit_failures,
        open_s=api.circuit_open_s,
        # the longest run (a review keeps the agent's max_seconds) plus a margin
        probe_s=int(res.settings.agent.limits.max_seconds) + 10,
    )
