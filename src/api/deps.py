"""FastAPI dependencies (spec §7 "Dependencies").

Routes receive the resources, the model client and the caller through these functions, so a test
replaces any of them with `app.dependency_overrides` (the brief names the model: `get_llm`).
"""

import time
import uuid
from collections.abc import AsyncIterator
from typing import Annotated, Any

from fastapi import Depends, Request

from src.api.auth import Caller, resolve
from src.api.errors import ApiError
from src.api.limits import check_requests
from src.api.runs import NOT_READY_RETRY_S, Admission, Resources, abandon, admit
from src.api.schemas import AskRequest


def trace_id_of(request: Request) -> str:
    """The request's id, set by the trace-id middleware when the request arrived."""
    scope = request.scope
    return scope.setdefault("trace_id", uuid.uuid4().hex)


def get_resources(request: Request) -> Resources:
    return request.app.state.resources


ResourcesDep = Annotated[Resources, Depends(get_resources)]


def get_llm(res: ResourcesDep) -> Any:
    return res.llm


LlmDep = Annotated[Any, Depends(get_llm)]


def require_ready(res: ResourcesDep) -> None:
    """Every `/v1/*` call is 503 `not_ready` while the index is loading (spec §7)."""
    if res.index is None:
        message = "the search index is still loading"
        if res.index_error:
            # the cause is in the service log: its text can name paths of the host
            message = "the search index did not load; the service log names the cause"
        raise ApiError(503, "not_ready", message, retry_after=NOT_READY_RETRY_S)


async def get_caller(request: Request, res: ResourcesDep) -> Caller:
    """The caller of the request, counted in its key's bucket for every route (patch 40.4).

    A refused key is counted in the bucket of the client's host: past `failed_keys_per_minute` the
    401 becomes a 429, so keys cannot be guessed at the speed of the network. `/v1/ask` and
    `/v1/reviews` keep their own, stricter limit on top (`check_rate` in the admission).
    """
    api = res.settings.api
    now = time.time()
    try:
        caller = resolve(
            res.settings.keys,
            res.settings.demo_key_name,
            request.headers.get("X-API-Key"),
        )
    except ApiError as refused:
        if refused.status == 401:
            host = request.client.host if request.client else "unknown"
            await check_requests(
                res.redis, f"fail:{host}", api.failed_keys_per_minute, now=now
            )
        raise
    # the middleware's line names the key (patch 40.6); a refused key never gets here
    request.scope["key_name"] = caller.name
    # never below the key's own rate: the bucket of every route must not cut the `bench` key's 600
    # a minute of `/v1/ask` down to 120 (review of patch 40.4)
    every_route = max(
        api.requests_per_minute_all,
        res.settings.limits_for(caller.name).requests_per_minute,
    )
    await check_requests(res.redis, f"key:{caller.name}", every_route, now=now)
    return caller


CallerDep = Annotated[Caller, Depends(get_caller)]


async def get_admission(
    request: Request,
    body: AskRequest,
    caller: CallerDep,
    res: ResourcesDep,
    llm: LlmDep,
) -> AsyncIterator[Admission]:
    """Opens the request's trace and closes it when the request is over, whatever happened.

    `handle_ask` settles the budget reservation and closes the admission itself; the `abandon` after
    `yield` is the backstop for a failure between the admission and `handle_ask` (code of step 34
    runs there). A second settle or close does nothing. With `scope="request"` the code after `yield` runs after the response is sent: for a
    stream, after its last event or after the client left. A stream run that has not stopped
    `STOP_WAIT_S` after the client left (routes/ask.py) is orphaned, and the backstop closes it
    while it still runs (see the comment at the end).

    No model key is a refusal of the admission (503 `not_configured`), so a stream answers it with
    an HTTP status, not with an event (spec §3).
    """
    adm = await admit(
        body.question,
        caller,
        res=res,
        endpoint=request.url.path,
        trace_id=trace_id_of(request),
        scope=request.scope,
        use_cache=True,  # a question; a review job (step 33) never reads the cache
        # step 41 (D48): refused here too, so a 404 or 409 is a status on the stream as well
        new_conversation=body.new_conversation,
        conversation_id=body.conversation_id,
        architecture_id=body.architecture_id,  # patch 40.25: checked and written in `admit`
    )
    try:
        if llm is None:
            raise ApiError(
                503, "not_configured", "no model key is set: the service cannot answer"
            )
        yield adm
    except BaseException as error:
        await abandon(adm, res, error)
        raise
    finally:
        # A stream whose client left waits STOP_WAIT_S for its run to stop (routes/ask.py); a
        # run that has not stopped by then is orphaned, and this close frees its conversation
        # while it still runs (step 41): a follow-up admitted then may resume the same session.
        # Accepted: the wait covers a model call closed on cancel, and the case is logged there.
        await abandon(adm, res)


AdmissionDep = Annotated[Admission, Depends(get_admission, scope="request")]
