"""`GET /v1/approvals` and `POST /v1/approvals/{id}`: a person decides a proposed finding (spec §3, §9).

Any key of the team decides (in demo mode, the page's key too). An approval of another team is 404,
as one that does not exist: a caller learns nothing of another team's queue. A second decision
returns the first one with 200. A decision that changes the approval raises the team's state version,
so the cached answers made over the old findings stop matching (spec §8); it is raised also after
a decision that failed halfway, whose finding may already be written.
"""

from datetime import UTC, date, datetime

from fastapi import APIRouter
from redis.exceptions import RedisError

from src.api.approvals import Approval, approve, current_hash, reject
from src.api.auth import Caller
from src.api.cache import bump_state
from src.api.deps import CallerDep, ResourcesDep
from src.api.errors import ApiError
from src.api.runs import Resources, TeamRuntime, log
from src.api.schemas import Decision

router = APIRouter()


@router.get("/approvals")
async def pending_approvals(caller: CallerDep, res: ResourcesDep) -> list[Approval]:
    team = await res.teams.get(caller.team)
    return team.approvals.pending()


@router.post("/approvals/{approval_id}")
async def decide(
    approval_id: int, body: Decision, caller: CallerDep, res: ResourcesDep
) -> Approval:
    team = await res.teams.get(caller.team)
    found = team.approvals.get(approval_id)
    if found is None:
        raise ApiError(404, "not_found", f"no approval {approval_id} for your team")
    if found.status != "pending":
        return found
    try:
        return await _decide(approval_id, body, caller, res, team, found)
    finally:
        # also after a decision that failed halfway: the finding may be written (review M4)
        try:
            await bump_state(res.redis, caller.team)
        except RedisError as error:  # the cache fails open
            log.warning(
                "approval %s: the team's cache state was not bumped: %s",
                approval_id,
                error,
            )


async def _decide(
    approval_id: int,
    body: Decision,
    caller: Caller,
    res: Resources,
    team: TeamRuntime,
    found: Approval,
) -> Approval:
    """The decision itself; the route raises the state version after it, whatever happened."""
    now = datetime.now(UTC)
    if body.decision == "approve":
        current = await current_hash(
            team,
            found.architecture_id,
            timeout=res.settings.agent.limits.tool_timeout_s,
        )
        # read again after the await: another request may have decided it meanwhile
        decided = approve(
            team.approvals.get(approval_id),
            team=team,
            current=current,
            by=caller.name,
            today=date.today(),
            now=now,
        )
    else:
        decided = reject(
            found,
            team=team,
            by=caller.name,
            reason=body.reason,
            today=date.today(),
            now=now,
        )
    return decided
