"""`POST /v1/reviews`, `GET /v1/jobs/{id}`, `GET /v1/architectures`, `GET /v1/architectures/{id}`,
`PUT /v1/architectures/{id}` (spec §3, §9).

A review is admitted like a question: the key, the rate limit and the budget reservation are checked
in the request, so a refusal is an HTTP error and never a failed job. Its run is a job (`Jobs`): it
gets the agent's own limits (`config/agent.yaml`, longer than a question's) and never touches the
answer cache, because the admission is made without it. If the job's record cannot be written, the
admission is abandoned (its reservation given back) and the request answers 503 `not_ready`.

**`Idempotency-Key`** (patch 40.4, P14): an optional header, 1–64 characters of `[A-Za-z0-9_-]`
(else FastAPI's 422). Before the admission the route writes `aaa:idem:<team>:<key> = <job id>`
with `SET NX`, kept as long as a job record (`job_ttl_s`). A repeat of the key within the team
answers 202 with the first job's id and its status, and starts nothing, reserves nothing and writes
no trace line; the bucket of every route (`get_caller`) still counts it, the key's rate limit does
not (it is in the admission). A first request that is then refused (rate limit, budget, busy, a
record not written) takes its mark away, so the client's retry with the same key is admitted, not
pointed at a job that does not exist. Redis down: 503 `not_ready`, as the jobs already are.

**`GET /v1/architectures/{id}`** (patch 40.12): one architecture of the caller's team, for the
page's `View` button. It is read through the team's MCP server (`get_architecture`), as the agent
reads it, so the client sees the document the model sees and the registry's checks stay in one
place (ADR-0009). An id that is not the team's is a 404 whatever the reason (not there, another
team's, a file that is no valid architecture): the answer never says that an id exists elsewhere,
and the tool's own error text stays inside (F104). No admission and no model call.

**`PUT /v1/architectures/{id}`** (patch 40.13, ADR-0020): a person adds an architecture of the
caller's team, or replaces one added before. The team comes from the key, the id from the path and
`updated` is the server's date, so a body that names one of them is FastAPI's 422. In order: the
body model (422), a text that reads as an instruction to the model (400 `blocked_by_guardrail`,
naming the field and never repeating the text), then `architectures.save`: an id that ships with
the service is 409 `shipped_architecture`, a new id past `max_added_architectures` is 409
`architecture_limit`. 201 for a new architecture, 200 for a replaced one, with the stored document
(personal data masked). The file is written with the registry module's own checks and read back
only through the MCP server; no tool of the model writes it. No admission and no model call.
`GET /v1/architectures` marks each row `added` (true for an architecture written here), so the
page can tell a replace from a copy; the MCP tool's answer, which the model reads, has no mark.

**`GET /v1/architectures/{id}/review`** (patch 40.24): the caller's team's last review of the
architecture that ended `done`, as `GET /v1/jobs/{id}` returns it, for the page's `Last review`
button. It is read from Redis (`Jobs.latest`), not from the registry: a review is kept as long as
its job record (`job_ttl_s`), across a restart, also of an architecture since removed. None kept,
or another team's: 404. No admission and no model call. `POST /v1/reviews` keeps in the job the
hash of the architecture as the registry holds it then (`current_hash`, as an approval does); this
route reads the hash again and says `architecture_changed` (review of 40.24, I1), so a review of
a version since edited is shown as such. A registry that does not answer holds neither back: the
review is posted without a hash, and the last review is returned with `architecture_changed: null`.
"""

import json
import logging
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Header, Path, Request
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError

from src.agent.tools import execute
from src.api.approvals import NO_ANSWER, current_hash, registry_busy
from src.api.architectures import added_ids, blocked_field, save
from src.api.auth import Caller
from src.api.deps import CallerDep, LlmDep, ResourcesDep, trace_id_of
from src.api.errors import ApiError
from src.api.jobs import REVIEW_QUESTION, Job, LastReview
from src.api.limits import PREFIX
from src.api.runs import NOT_READY_RETRY_S, Resources, abandon, admit, handle_ask
from src.api.schemas import ArchitectureBody, ReviewRequest
from src.mcp_server.registry import ARCH_ID, REGISTRY, Architecture

router = APIRouter()
log = logging.getLogger("src.api")

IDEMPOTENCY_KEY = r"^[A-Za-z0-9_-]{1,64}$"
TRY_AGAIN = "try again"  # a read of the registry: no approval waits on it
IdempotencyKey = Annotated[
    str | None, Header(alias="Idempotency-Key", pattern=IDEMPOTENCY_KEY)
]


def _not_ready(what: str) -> ApiError:
    return ApiError(
        503,
        "not_ready",
        f"{what}; try again shortly",
        retry_after=NOT_READY_RETRY_S,
    )


def kept_for(ttl_s: int) -> str:
    """How long a job record is kept, in the largest unit that says it exactly."""
    if ttl_s % 3600 == 0:
        return f"{ttl_s // 3600} h"
    if ttl_s % 60 == 0 and ttl_s >= 3600:
        return f"{ttl_s // 60} min"
    return f"{ttl_s} s"


async def _hash_now(res: Resources, team: str, architecture_id: str) -> str | None:
    """The hash of the architecture in the team's registry now; None when it gives no answer.

    Raises nothing for a registry that does not answer: neither route holds a review back for it.
    """
    try:
        runtime = await res.teams.get(team)
        return await current_hash(
            runtime, architecture_id, timeout=res.settings.agent.limits.tool_timeout_s
        )
    except ApiError:
        return None


async def _mark(res: Resources, mark: str, job_id: str) -> str | None:
    """None when this request is the key's first; else the id of the first job."""
    for _ in range(3):  # the first mark may expire between the SET and the GET
        if await res.redis.set(mark, job_id, nx=True, ex=res.settings.api.job_ttl_s):
            return None
        first = await res.redis.get(mark)
        if first is not None:
            return first.decode() if isinstance(first, bytes) else first
    raise RedisError("the idempotency mark kept changing")


async def _unmark(res: Resources, mark: str, job_id: str) -> None:
    """A refused first request takes its mark away; only its own, never a later one's."""
    try:
        held = await res.redis.get(mark)
        if (held.decode() if isinstance(held, bytes) else held) == job_id:
            await res.redis.delete(mark)
    except (
        RedisError
    ) as error:  # the mark expires with job_ttl_s; until then a repeat gets a 404
        log.warning("idempotency mark %s was not taken away: %s", mark, error)


@router.post("/reviews", status_code=202)
async def review(
    request: Request,
    body: ReviewRequest,
    caller: CallerDep,
    res: ResourcesDep,
    llm: LlmDep,
    idempotency_key: IdempotencyKey = None,
) -> JSONResponse:
    if llm is None:
        raise ApiError(
            503, "not_configured", "no model key is set: the service cannot answer"
        )
    job_id = uuid.uuid4().hex
    if idempotency_key is None:
        return await _start(request, body, caller, res, llm, job_id)
    mark = f"{PREFIX}idem:{caller.team}:{idempotency_key}"
    try:
        first = await _mark(res, mark, job_id)
        if first is not None:
            job = await res.jobs.get(first, caller.team)
    except RedisError:
        raise _not_ready("the review could not be checked for a repeat") from None
    if first is not None:  # a repeat: the first job, whatever became of it
        status = (
            "queued" if job is None else job.status
        )  # None: its record is not written yet
        return JSONResponse({"job_id": first, "status": status}, status_code=202)
    try:
        return await _start(request, body, caller, res, llm, job_id)
    except BaseException:
        await _unmark(res, mark, job_id)
        raise


async def _start(
    request: Request,
    body: ReviewRequest,
    caller: Caller,
    res: Resources,
    llm: Any,
    job_id: str,
) -> JSONResponse:
    """The admission and the job: the review as it was before `Idempotency-Key`."""
    # the version the review is of, for its last review to say when it changed (review of 40.24)
    architecture_hash = await _hash_now(res, caller.team, body.architecture_id)
    adm = await admit(
        REVIEW_QUESTION.format(architecture_id=body.architecture_id),
        caller,
        res=res,
        endpoint="/v1/reviews",
        job_id=job_id,
        trace_id=trace_id_of(request),
        scope=request.scope,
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
            key_limit=res.settings.limits_for(caller.name).max_jobs,
            architecture_hash=architecture_hash,
        )
    except BaseException as error:
        if not isinstance(error, RedisError):
            await abandon(adm, res, error)
            raise
        # the refusal the client gets, so the trace, the log and the metrics say 503, not a bug
        refused = _not_ready("the job could not be recorded")
        await abandon(adm, res, refused)
        raise refused from None
    return JSONResponse({"job_id": job.id, "status": job.status}, status_code=202)


@router.get("/jobs/{job_id}")
async def get_job(job_id: str, caller: CallerDep, res: ResourcesDep) -> Job:
    try:
        job = await res.jobs.get(job_id, caller.team)
    except RedisError:
        raise _not_ready("the job store is not reachable") from None
    if job is None:
        raise ApiError(404, "not_found", f"no job {job_id} for your team")
    return job


@router.get("/architectures/{architecture_id}/review")
async def last_review(
    architecture_id: Annotated[str, Path(pattern=ARCH_ID)],
    caller: CallerDep,
    res: ResourcesDep,
) -> LastReview:
    """The team's last finished review of the architecture (patch 40.24)."""
    try:
        job = await res.jobs.latest(caller.team, architecture_id)
    except RedisError:
        raise _not_ready("the job store is not reachable") from None
    if job is None:
        raise ApiError(
            404,
            "not_found",
            f"no finished review of {architecture_id} for your team; "
            f"a review is kept for {kept_for(res.settings.api.job_ttl_s)}",
        )
    changed: bool | None = None  # no hash kept with the review: nothing to compare with
    if job.architecture_hash is not None:
        try:
            runtime = await res.teams.get(caller.team)
            now = await current_hash(
                runtime,
                architecture_id,
                timeout=res.settings.agent.limits.tool_timeout_s,
            )
            changed = (
                now != job.architecture_hash
            )  # None now: gone, or no valid one any more
        except ApiError:
            changed = None  # the registry gives no answer: the review is still shown
    return LastReview(**job.model_dump(), architecture_changed=changed)


@router.get("/architectures")
async def architectures(caller: CallerDep, res: ResourcesDep) -> dict:
    """The caller's team's architectures, from its MCP server (which reads only that team's folder)."""
    team = await res.teams.get(caller.team)
    if team.mcp is None:
        raise registry_busy(TRY_AGAIN)
    timeout = res.settings.agent.limits.tool_timeout_s
    entries = team.mcp.entries([], arch_hashes={}, timeout=timeout)
    outcome = await execute("list_architectures", {}, entries, timeout=timeout)
    if outcome.is_error:
        # no answer, or an error of the server itself (its team folder is unreadable)
        raise registry_busy(TRY_AGAIN)
    listed = json.loads(outcome.text)
    added = added_ids(res.settings.added_registry, caller.team)
    for row in listed["architectures"]:
        arch_id = row["architecture_id"]
        shipped = (REGISTRY / caller.team / f"{arch_id}.json").is_file()
        row["added"] = arch_id in added and not shipped
    return listed


@router.get("/architectures/{architecture_id}")
async def architecture(
    architecture_id: Annotated[str, Path(pattern=ARCH_ID)],
    caller: CallerDep,
    res: ResourcesDep,
) -> Architecture:
    """One architecture of the caller's team, as its MCP server returns it to the agent."""
    team = await res.teams.get(caller.team)
    if team.mcp is None:
        raise registry_busy(TRY_AGAIN)
    timeout = res.settings.agent.limits.tool_timeout_s
    # no `on_architecture`: the text of a success is the document alone, with no note for the model
    entries = team.mcp.entries([], arch_hashes={}, timeout=timeout)
    outcome = await execute(
        "get_architecture",
        {"architecture_id": architecture_id},
        entries,
        timeout=timeout,
    )
    if not outcome.is_error:
        return json.loads(outcome.text)
    if outcome.text.startswith(NO_ANSWER):
        raise registry_busy(TRY_AGAIN)
    # not found, another team's, no valid architecture, or another document than the one asked
    # for: one answer for all four, as `approvals.current_hash` reads them
    raise ApiError(404, "not_found", f"no architecture {architecture_id} for your team")


@router.put("/architectures/{architecture_id}")
async def put_architecture(
    architecture_id: Annotated[str, Path(pattern=ARCH_ID)],
    body: ArchitectureBody,
    caller: CallerDep,
    res: ResourcesDep,
    if_none_match: Annotated[str | None, Header()] = None,
) -> JSONResponse:
    """Add an architecture of the caller's team, or replace one added before (patch 40.13).

    `If-None-Match: *` asks for a new one only: an id the team already added is 409.
    """
    blocked = blocked_field(body)
    if blocked is not None:
        field, family = blocked
        raise ApiError(
            400,
            "blocked_by_guardrail",
            f"{field} reads as an instruction to the model ({family}); "
            "describe the architecture",
        )
    doc, created = save(
        res.settings.added_registry,
        caller.team,
        architecture_id,
        body,
        limit=res.settings.api.max_added_architectures,
        today=datetime.now(UTC).date(),
        new_only=if_none_match == "*",
    )
    return JSONResponse(
        doc.model_dump(mode="json"), status_code=201 if created else 200
    )
