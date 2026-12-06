"""Operations: `GET /healthz` (spec §3, §7) and `GET /metrics` (§11).

`/healthz` is 200 while the process can answer: Redis being down is a field, not a 503, because the
`/v1` calls answer 503 `not_ready` themselves and a container restart would not bring Redis back.

`/metrics` needs no key (a scraper has none) and no index: it answers while the index loads. It
reads the gauges first: the run slots, the jobs, the circuit and each key's share of its daily
budget. A Redis that is down leaves the budget gauges at their last value; the rest still renders.
"""

import asyncio
import logging
import time
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Response
from prometheus_client import CONTENT_TYPE_LATEST
from redis.exceptions import RedisError

from src.api.deps import ResourcesDep, require_ready
from src.api.failover import circuit_of
from src.api.limits import budget_share
from src.api.runs import Resources

log = logging.getLogger("src.api")

router = APIRouter()


@router.get("/healthz", dependencies=[Depends(require_ready)])
async def healthz(res: ResourcesDep) -> dict:
    return {
        "status": "ok",
        "index": "ready",
        "model": "configured" if res.llm is not None else "not_configured",
        "redis": "ok" if await _redis_up(res.redis) else "down",
    }


async def _redis_up(redis) -> bool:
    if redis is None:
        return False
    try:
        return bool(await asyncio.wait_for(redis.ping(), 2))
    except Exception:  # noqa: BLE001 - any failure of the ping is "down"
        return False


async def _budget_shares(res: Resources) -> dict[str, float]:
    now = datetime.now(UTC)
    shares: dict[str, float] = {}
    try:
        for name in res.settings.keys.names:
            daily = res.settings.limits_for(name).daily_usd
            shares[name] = await asyncio.wait_for(
                budget_share(res.redis, name, daily, now=now), 2
            )
    except (RedisError, TimeoutError, AttributeError) as error:
        log.warning("the budget gauges were not read: %s", error)
    return shares


@router.get("/metrics")
async def metrics(res: ResourcesDep) -> Response:
    jobs = res.jobs
    res.metrics.set_gauges(
        running=res.slots.running,
        waiting=res.slots.waiting,
        jobs_queued=jobs.queued if jobs is not None else 0,
        jobs_running=jobs.running if jobs is not None else 0,
        circuit_open=res.redis is not None
        and await circuit_of(res).is_open(now=time.time()),
        budget_shares=await _budget_shares(res),
    )
    return Response(res.metrics.render(), media_type=CONTENT_TYPE_LATEST)
