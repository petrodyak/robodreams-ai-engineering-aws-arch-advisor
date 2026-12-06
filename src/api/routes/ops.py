"""Operations: `GET /healthz` (spec §3, §7); `/metrics` from step 35.

`/healthz` is 200 while the process can answer: Redis being down is a field, not a 503, because the
`/v1` calls answer 503 `not_ready` themselves and a container restart would not bring Redis back.
"""

import asyncio

from fastapi import APIRouter, Depends

from src.api.deps import ResourcesDep, require_ready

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
