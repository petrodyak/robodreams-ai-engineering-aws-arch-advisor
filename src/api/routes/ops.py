"""Operations: `GET /healthz` (spec §3, §7); `/metrics` from step 35."""

from fastapi import APIRouter, Depends

from src.api.deps import ResourcesDep, require_ready

router = APIRouter()


@router.get("/healthz", dependencies=[Depends(require_ready)])
async def healthz(res: ResourcesDep) -> dict:
    return {
        "status": "ok",
        "index": "ready",
        "model": "configured" if res.llm is not None else "not_configured",
    }
