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
from collections.abc import AsyncIterator

import anyio
from fastapi import APIRouter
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
async def ask(adm: AdmissionDep, res: ResourcesDep, llm: LlmDep) -> AskResponse:
    return await handle_ask(
        adm, res=res, llm=llm, max_seconds=res.settings.api.ask_max_seconds
    )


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
