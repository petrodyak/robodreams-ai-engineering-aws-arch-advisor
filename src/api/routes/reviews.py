"""`POST /v1/reviews`, `GET /v1/jobs/{id}`, `GET /v1/architectures` (spec §3, §9).

A review is admitted like a question: the key, the rate limit and the budget reservation are checked
in the request, so a refusal is an HTTP error and never a failed job. Its run is a job (`Jobs`): it
gets the agent's own limits (`config/agent.yaml`, longer than a question's) and never touches the
answer cache, because the admission is made without it. If the job's record cannot be written, the
admission is abandoned (its reservation given back) and the request answers 503 `not_ready`.
"""

import json
import uuid

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError

from src.agent.tools import execute
from src.api.approvals import registry_busy
from src.api.deps import CallerDep, LlmDep, ResourcesDep, trace_id_of
from src.api.errors import ApiError
from src.api.jobs import REVIEW_QUESTION, Job
from src.api.runs import NOT_READY_RETRY_S, abandon, admit, handle_ask
from src.api.schemas import ReviewRequest

router = APIRouter()


@router.post("/reviews", status_code=202)
async def review(
    request: Request,
    body: ReviewRequest,
    caller: CallerDep,
    res: ResourcesDep,
    llm: LlmDep,
) -> JSONResponse:
    if llm is None:
        raise ApiError(
            503, "not_configured", "no model key is set: the service cannot answer"
        )
    job_id = uuid.uuid4().hex
    adm = await admit(
        REVIEW_QUESTION.format(architecture_id=body.architecture_id),
        caller,
        res=res,
        endpoint="/v1/reviews",
        job_id=job_id,
        trace_id=trace_id_of(request),
    )
    try:
        job = await res.jobs.submit(
            caller,
            body.architecture_id,
            lambda: handle_ask(adm, res=res, llm=llm),
            job_id=job_id,
            trace_id=adm.trace.trace_id,
            # a job cancelled before its run (shut-down) gives its reservation back
            on_end=lambda error: abandon(adm, res, error),
        )
    except BaseException as error:
        if not isinstance(error, RedisError):
            await abandon(adm, res, error)
            raise
        # the refusal the client gets, so the trace, the log and the metrics say 503, not a bug
        refused = ApiError(
            503,
            "not_ready",
            "the job could not be recorded; try again shortly",
            retry_after=NOT_READY_RETRY_S,
        )
        await abandon(adm, res, refused)
        raise refused from None
    return JSONResponse({"job_id": job.id, "status": job.status}, status_code=202)


@router.get("/jobs/{job_id}")
async def get_job(job_id: str, caller: CallerDep, res: ResourcesDep) -> Job:
    try:
        job = await res.jobs.get(job_id, caller.team)
    except RedisError:
        raise ApiError(
            503,
            "not_ready",
            "the job store is not reachable; try again shortly",
            retry_after=NOT_READY_RETRY_S,
        ) from None
    if job is None:
        raise ApiError(404, "not_found", f"no job {job_id} for your team")
    return job


@router.get("/architectures")
async def architectures(caller: CallerDep, res: ResourcesDep) -> dict:
    """The caller's team's architectures, from its MCP server (which reads only that team's folder)."""
    team = await res.teams.get(caller.team)
    if team.mcp is None:
        raise registry_busy()
    timeout = res.settings.agent.limits.tool_timeout_s
    entries = team.mcp.entries([], arch_hashes={}, timeout=timeout)
    outcome = await execute("list_architectures", {}, entries, timeout=timeout)
    if outcome.is_error:
        # no answer, or an error of the server itself (its team folder is unreadable)
        raise registry_busy()
    return json.loads(outcome.text)
