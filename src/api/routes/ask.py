"""`POST /v1/ask` and `POST /v1/ask/stream` (spec §3).

The stream sends the events of §3: `step {"tool"}` when a tool call starts, `token {"text"}` for a
piece of answer text (a preview), `retry {"reason"}` when the text so far is void, `done {…}` with
the same JSON as `/v1/ask`, `error {"code", "message", "retry_after"}` for a failure after the
stream started (the status line is already sent). Token text goes through an `Unmasker` and then a
`LinkHold` (spec §10): a mask split across two pieces is held until it closes, and a link until it
ends and is checked, so the client never sees half a mask or a foreign link in the preview; a
`retry` drops what they hold, and the rest goes out before `done`. The admission is a dependency, so a refused key
or a body that does not fit is an ordinary HTTP error before any event.

The run is a task the stream reads through a queue. When the client goes away, the stream's
generator is cancelled, and it cancels the run and waits for it to stop: the model call is closed
and the run slot is freed before the request ends. The wait is shielded, because the generator is
itself being cancelled; it is bounded by `STOP_WAIT_S`. uvicorn declares HTTP spec 2.3, so
Starlette watches `receive` beside the stream and cancels it as soon as `http.disconnect` arrives.
"""

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable

import anyio
from fastapi import APIRouter, Request, Response
from fastapi.sse import EventSourceResponse, ServerSentEvent

from src.api.deps import AdmissionDep, LlmDep, ResourcesDep
from src.api.errors import ApiError
from src.api.guardrails.output import LinkHold
from src.api.guardrails.pii import Unmasker
from src.api.runs import corpus_hosts, handle_ask
from src.api.schemas import AskResponse

log = logging.getLogger("src.api")

router = APIRouter()

# loop event → stream event, with the field the client gets (spec §3)
STREAMED = {"tool_start": "step", "token": "token", "retry": "retry"}
# how long a stream whose client left waits for its run to stop
STOP_WAIT_S = 10
# how often a non-stream question looks whether its client is still there
GONE_CHECK_S = 0.5
# nginx's code for "the client closed the request"; nobody reads the response, the line is for logs
CLIENT_CLOSED = 499


class ClientGone(Exception):
    """The client of a non-stream request left and its run was cancelled."""


async def run_until_gone[T](request: Request, work: Awaitable[T]) -> T:
    """Runs `work` as a task and cancels it when the client is gone (review P10).

    Only a stream is cancelled by Starlette when the client leaves; a plain handler runs to its
    end, and a model call nobody waits for would hold its run slot for up to `ask_max_seconds`.
    The cancel runs `handle_ask`'s own cleanup (reservation settled with the `cancelled_call_usd`
    floor, a follow-up's turn forgotten, the slot freed). The wait for the task to stop is bounded
    by `STOP_WAIT_S`, as for a stream.
    """
    task = asyncio.ensure_future(work)
    cancelled = False  # the run gets one cancel from here, whichever way it comes
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=GONE_CHECK_S)
            if done:
                return task.result()
            if await request.is_disconnected():
                if not task.done():  # one that ended in this window is read below
                    task.cancel()
                    cancelled = True
                await _stopped(task, request)
                raise ClientGone
    except asyncio.CancelledError:
        # the request itself is cancelled (server shutdown): the run goes with it, and is waited
        # for, as the stream does; a run that is stopping already is not cancelled a second time
        # while it settles the reservation. The anyio shield of `_stopped` does not stop a native
        # `task.cancel()` of the request (uvicorn's), so the flag, not the shield, guards this.
        if not task.done() and not cancelled:
            task.cancel()
        await _stopped(task, request)
        raise


async def _stopped(task: asyncio.Future, request: Request) -> None:
    """Waits at most `STOP_WAIT_S` for a run to end, shielded from a cancel of the request."""
    with anyio.CancelScope(shield=True):
        await asyncio.wait({task}, timeout=STOP_WAIT_S)
    trace_id = request.scope.get("trace_id", "-")
    if not task.done():
        log.warning("request %s: the run did not stop in %d s", trace_id, STOP_WAIT_S)
    elif not task.cancelled() and (error := task.exception()) is not None:
        # retrieved, so asyncio does not print "Task exception was never retrieved"
        log.warning("request %s: the run ended with %r", trace_id, error)


def _streamed(kind: str, data: dict) -> ServerSentEvent | None:
    event = STREAMED.get(kind)
    if event == "step":
        return ServerSentEvent(event=event, data={"tool": data["name"]})
    if event == "token":
        return ServerSentEvent(event=event, data={"text": data["text"]})
    if event == "retry":
        return ServerSentEvent(event=event, data={"reason": data["reason"]})
    return None


def _error(code: str, message: str, retry_after: int | None) -> ServerSentEvent:
    return ServerSentEvent(
        event="error",
        data={"code": code, "message": message, "retry_after": retry_after},
    )


@router.post("/ask", response_model=AskResponse)
async def ask(
    request: Request, adm: AdmissionDep, res: ResourcesDep, llm: LlmDep
) -> AskResponse | Response:
    try:
        return await run_until_gone(
            request,
            handle_ask(
                adm, res=res, llm=llm, max_seconds=res.settings.api.ask_max_seconds
            ),
        )
    except ClientGone:
        return Response(status_code=CLIENT_CLOSED)  # nobody is there to read a body


@router.post("/ask/stream", response_class=EventSourceResponse)
async def ask_stream(
    adm: AdmissionDep, res: ResourcesDep, llm: LlmDep
) -> AsyncIterator[ServerSentEvent]:
    queue: asyncio.Queue[ServerSentEvent | None] = asyncio.Queue()
    unmasker = Unmasker(adm.masker)
    links = LinkHold(
        frozenset()
    )  # its hosts are set inside the run: a failure there is an event

    def on_event(kind: str, data: dict) -> None:
        if kind == "token":
            data = {**data, "text": links.feed(unmasker.feed(data["text"]))}
            if not data["text"]:
                return  # all of it held: the start of a mask or of a link
        elif kind == "retry":
            unmasker.flush()  # the text so far is void, the held tails with it
            links.drop()
        event = _streamed(kind, data)
        if event is not None:
            queue.put_nowait(event)

    async def run() -> None:
        try:
            links.allowed = corpus_hosts(res)
            response = await handle_ask(
                adm,
                res=res,
                llm=llm,
                on_event=on_event,
                max_seconds=res.settings.api.ask_max_seconds,
            )
            tail = links.feed(unmasker.flush()) + links.flush()
            if tail:
                queue.put_nowait(ServerSentEvent(event="token", data={"text": tail}))
            queue.put_nowait(ServerSentEvent(event="done", data=response))
        except ApiError as error:
            queue.put_nowait(_error(error.code, error.message, error.retry_after))
        except Exception:
            log.exception("unexpected error in stream %s", adm.trace.trace_id)
            queue.put_nowait(
                _error(
                    "internal",
                    "an unexpected error; the trace id names it in the service log",
                    None,
                )
            )
        finally:
            queue.put_nowait(None)  # the end of the stream

    task = asyncio.create_task(run())
    try:
        while (event := await queue.get()) is not None:
            yield event
    finally:
        # the client left (or the stream ended): the run stops and frees its slot
        if not task.done():
            task.cancel()
        with anyio.CancelScope(shield=True):
            await asyncio.wait({task}, timeout=STOP_WAIT_S)
        if not task.done():
            # the admission is closed after this generator (deps.py): a conversation the run
            # holds is freed then, although the run goes on (step 41)
            log.warning(
                "stream %s: the run did not stop in %d s",
                adm.trace.trace_id,
                STOP_WAIT_S,
            )
