"""What a request does when the model provider fails (spec §12).

- **`classify`** names a model call's final error: `outage` is the provider's (a 429, a 5xx, a
  timeout, a broken connection: what HW 3 retries), `not_configured` is a refused model key (401,
  403: a configuration error, never the provider's outage), `bug` is anything else (another 4xx is
  a request this code built wrongly).
- **`Circuit`** counts the failed model calls in a row, one per call after its retries. After
  `failures` of them it opens for `open_s`: requests skip the model. Then exactly one request is let
  through (the probe); its success closes the circuit, its failure opens it again. The state is in
  Redis (`aaa:circuit:*`), so every process of the service sees one circuit. A Redis that is down
  counts as a closed circuit, with a warning: the limits already refuse when Redis is down, the
  circuit must not add a second refusal for the same cause.
- **`after_failure`** is the order of §12 for an outage: a request that already queued an approval
  answers with its partial result (the client must learn of the approval); else a cached answer,
  stale or not; else 503 `provider_unavailable`.
"""

import logging
from typing import TYPE_CHECKING, Any, Literal

import anthropic
from redis.exceptions import RedisError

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
    def __init__(self, redis: Any, *, failures: int, open_s: int):
        self.redis = redis
        self.failures = failures
        self.open_s = open_s

    async def _open_until(self) -> float | None:
        raw = await self.redis.get(OPEN_UNTIL)
        return None if raw is None else float(raw)

    async def allow(self, *, now: float) -> bool:
        """True when a model call may be made: closed, or this caller is the one probe."""
        try:
            until = await self._open_until()
            if until is None:
                return True
            if now < until:
                return False
            # half-open: the first caller takes the probe; it expires if its request never
            # reports (cancelled), so the next caller after another open_s probes instead
            return bool(await self.redis.set(PROBE, "1", nx=True, ex=self.open_s))
        except RedisError as error:
            log.warning("the circuit was not read (counted as closed): %s", error)
            return True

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
    return Circuit(res.redis, failures=api.circuit_failures, open_s=api.circuit_open_s)
