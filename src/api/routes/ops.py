"""Operations: `GET /healthz` (spec §3, §7), `GET /metrics` (§11) and the page `GET /` (§14).

`/healthz` is 200 while the process can answer: Redis being down is a field, not a 503, because the
`/v1` calls answer 503 `not_ready` themselves and a container restart would not bring Redis back.

`/metrics` needs no key (a scraper has none) and no index: it answers while the index loads. It
reads the gauges first: the run slots, the jobs, the circuit and each key's share of its daily
budget. A Redis that is down leaves the budget gauges at their last value; the rest still renders.

`/` is the page, one static file, only with `UI_ENABLED=1` (else 404). It needs no key and no index:
the page itself holds no key, and its calls go to `/v1/*` like any client's (demo mode, §7). Its
Content-Security-Policy lets it load and call only this origin, keeps it out of frames and runs only
the file's own inline script and style, named by their sha256 hash: the page writes model output as
text, and the policy stops an injected script, or anything foreign, even if that ever slipped.

`/architecture` (patch 40.13) is the form that adds or changes an architecture, a second static file
served under the same conditions and with the same policy, built from its own inline blocks.
"""

import asyncio
import base64
import hashlib
import logging
import re
import time
from datetime import UTC, datetime
from pathlib import Path

from fastapi import APIRouter, Depends, Response
from fastapi.responses import HTMLResponse
from prometheus_client import CONTENT_TYPE_LATEST
from redis.exceptions import RedisError

from src.api.deps import ResourcesDep, require_ready
from src.api.errors import ApiError
from src.api.failover import circuit_of
from src.api.limits import TOTAL, budget_share
from src.api.runs import Resources

log = logging.getLogger("src.api")

router = APIRouter()

STATIC = Path(__file__).resolve().parent.parent / "static"
PAGE = STATIC / "index.html"
ARCHITECTURE_PAGE = STATIC / "architecture.html"  # patch 40.13


def _inline_hash(html: str, tag: str) -> str:
    """The CSP source of the one inline `<tag>` block: its exact text, hashed (CSP Level 2)."""
    (body,) = re.findall(
        rf"<{tag}>(.*?)</{tag}>", html, re.DOTALL
    )  # exactly one block, or the request fails
    digest = base64.b64encode(hashlib.sha256(body.encode("utf-8")).digest()).decode()
    return f"'sha256-{digest}'"


def page_headers(html: str) -> dict[str, str]:
    # the script and the style are inline in the one file (§14): allowed by hash, not 'unsafe-inline'
    directives = (
        "default-src 'self'",
        f"script-src 'self' {_inline_hash(html, 'script')}",
        f"style-src 'self' {_inline_hash(html, 'style')}",
        "connect-src 'self'",
        "img-src 'self'",
        "base-uri 'none'",
        "form-action 'none'",
        "frame-ancestors 'none'",
    )
    return {
        "Content-Security-Policy": "; ".join(directives),
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
    }


def _serve(res: ResourcesDep, file: Path) -> HTMLResponse:
    if not res.settings.ui_enabled:
        raise ApiError(404, "not_found", "the page is off (UI_ENABLED is not 1)")
    html = file.read_text(
        encoding="utf-8"
    )  # read per request: the hash always fits the file
    return HTMLResponse(html, headers=page_headers(html))


@router.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
async def page(res: ResourcesDep) -> HTMLResponse:
    return _serve(res, PAGE)


@router.api_route("/architecture", methods=["GET", "HEAD"], include_in_schema=False)
async def architecture_page(res: ResourcesDep) -> HTMLResponse:
    return _serve(res, ARCHITECTURE_PAGE)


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
        # the service's daily cap over all keys (patch 40.4), under the name of its sum: "*"
        shares[TOTAL] = await asyncio.wait_for(
            budget_share(res.redis, TOTAL, res.settings.api.daily_usd_total, now=now), 2
        )
    except (RedisError, TimeoutError, AttributeError) as error:
        log.warning("the budget gauges were not read: %s", error)
    return shares


async def read_gauges(res: Resources) -> None:
    """Set the gauges from the state they show; `/metrics` and `/v1/stats` call it first."""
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


@router.get("/metrics")
async def metrics(res: ResourcesDep) -> Response:
    await read_gauges(res)
    return Response(res.metrics.render(), media_type=CONTENT_TYPE_LATEST)
