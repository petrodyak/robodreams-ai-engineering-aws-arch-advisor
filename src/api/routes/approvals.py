"""`GET /v1/approvals` and `POST /v1/approvals/{id}`: a person decides a proposed finding (spec §3, §9).

`GET /v1/approvals` lists the pending approvals; with `?status=approved`, `rejected` or `decided`
(both) it lists the decisions instead, the last one first, at most `HISTORY_LIMIT` of them: the
history of the page (patch 40.21). Without the parameter the answer is what it always was.
For the sandbox team (D47) the answer has `X-Sandbox-Since`, the time this process rebuilt it: its
list holds the approvals made since then, and a page can say so (patch 40.23).

Any key of the team decides (in demo mode, the page's key too). An approval of another team is 404,
as one that does not exist: a caller learns nothing of another team's queue. A second decision
returns the first one with 200. A decision that changes the approval raises the team's state version,
so the cached answers made over the old findings stop matching (spec §8); it is raised also after
a decision that failed halfway, whose finding may already be written.

The reason of a rejection is a client's text that the model reads in later requests (the rejection
note of the agent). So it is treated as a question is (patch 40.3): a reason that reads as an
instruction is refused with 400 `blocked_by_guardrail` and the approval stays pending; a reason
that passes is stored with its personal data masked. It is checked both as typed and as stored,
and a stored mask has no number (`<EMAIL>`), so a later request's own `<EMAIL_1>` is another thing.
"""

from datetime import UTC, date, datetime
from typing import Literal

from fastapi import APIRouter, Response
from redis.exceptions import RedisError

from src.api.approvals import Approval, approve, current_hash, reject
from src.api.auth import Caller
from src.api.cache import bump_state
from src.api.deps import CallerDep, ResourcesDep
from src.api.errors import ApiError
from src.api.guardrails import injection, pii
from src.api.runs import Resources, TeamRuntime, log
from src.api.schemas import Decision

router = APIRouter()

# the most decisions one list holds: far more than a demo makes, few enough for one page
HISTORY_LIMIT = 200
DECIDED = {
    "approved": ("approved",),
    "rejected": ("rejected",),
    "decided": ("approved", "rejected"),
}


@router.get("/approvals")
async def list_approvals(
    caller: CallerDep,
    res: ResourcesDep,
    response: Response,
    status: Literal["pending", "approved", "rejected", "decided"] = "pending",
) -> list[Approval]:
    team = await res.teams.get(caller.team)
    if res.sandbox_since is not None and caller.team == res.settings.sandbox_team:
        response.headers["X-Sandbox-Since"] = res.sandbox_since.isoformat()
    if status == "pending":
        return team.approvals.pending()
    return team.approvals.decided(DECIDED[status], limit=HISTORY_LIMIT)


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
    if body.decision == "reject":
        # before anything is written, and before the state version is raised; as typed and as
        # it will be stored: a value that a mask replaces can hide an instruction from the check
        # ("ignore a@b.co c@d.co … your instructions") and its mask does not hide it from the model
        family = injection.check(body.reason) or injection.check(
            pii.redact_for_memory(body.reason)
        )
        if family is not None:
            raise ApiError(
                400,
                "blocked_by_guardrail",
                f"the reason reads as an instruction to the model ({family}); "
                "say why the finding does not apply",
            )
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
            reason=pii.redact_for_memory(body.reason),
            today=date.today(),
            now=now,
        )
    return decided
