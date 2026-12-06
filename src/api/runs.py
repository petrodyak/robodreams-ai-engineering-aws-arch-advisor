"""One request of the service, from its admission to its response (spec §7).

- `Teams`: a key's team selects its SQLite file (`var/api/<team>.db`, ADR-0017) and its MCP server
  process. Both are opened on the team's first request and kept for the life of the process; two
  first requests that arrive together open them once (a lock per team). The team's memory seed is
  read when the service starts (a broken seed stops the start) and applied when its store is
  opened (D46). An MCP server that did not start is tried again by one
  request after `MCP_RETRY_S`; until then the team's requests have the local tools only.
- `RunSlots`: a bound on the agent runs in progress. A request that gets no slot within
  `run_wait_s` is refused with 503 `busy` and a `Retry-After`; `running` and `waiting` are the
  saturation numbers of the metrics (step 35).
- `run_agent`: one `AgentSession` per request (D28), with the team's store and MCP tools. The
  service's autonomy is set here, never read from `config/agent.yaml`, so `auto` (tests only) cannot
  reach the service (F47). Until the approval queue of step 33 it is `read_only`: `record_finding`
  and `remember` answer NOT DONE. The session is never closed and never renewed, so a request writes
  no episode (spec §7 "Memory through the API").
"""

import asyncio
import logging
import math
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src.agent.critic import CITE
from src.agent.loop import TurnResult
from src.agent.mcp_client import McpTools
from src.agent.session import AgentSession
from src.agent.store import Store
from src.agent.tracing import RequestTrace, Tracer
from src.api.auth import Caller
from src.api.errors import ApiError
from src.api.schemas import AskResponse, Source, Usage
from src.api.seed import SEED_DIR, apply_seed, load_seed
from src.api.settings import Settings
from src.rag.index import Index

log = logging.getLogger("src.api")

SERVICE_AUTONOMY = "read_only"  # "queue" from step 33 (spec D29, ADR-0016)
NOT_READY_RETRY_S = 5
# After a failed MCP start the team's requests run with the local tools for this long before one
# request tries again: a start can take its whole timeout, under the team's lock, inside a run slot.
MCP_RETRY_S = 60


@dataclass
class TeamRuntime:
    team: str
    store: Store
    mcp: Any  # McpTools, or None when its server did not start


class Teams:
    def __init__(
        self,
        settings: Settings,
        *,
        mcp_factory: Callable[[str], Any] = McpTools,
        clock: Callable[[], float] = time.monotonic,
        seed_dir: Path = SEED_DIR,
    ):
        self.settings = settings
        self._factory = mcp_factory
        self._clock = clock
        self._seed_dir = seed_dir
        # read now, so a broken seed stops the start instead of failing every request of its team
        self._seeds = {t: load_seed(t, seed_dir) for t in sorted(settings.keys.teams)}
        self._runtimes: dict[str, TeamRuntime] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._retry_at: dict[
            str, float
        ] = {}  # team → when a failed MCP start may be tried again

    def _settled(self, runtime: TeamRuntime | None) -> bool:
        """Open, with its MCP server running or in the cool-down after a failed start."""
        if runtime is None:
            return False
        # no entry: its first start is still in progress (the request waits for the lock)
        retry_at = self._retry_at.get(runtime.team, -math.inf)
        return runtime.mcp is not None or self._clock() < retry_at

    async def get(self, team: str) -> TeamRuntime:
        runtime = self._runtimes.get(team)
        if self._settled(runtime):
            return runtime
        # no await between the lookup and the insert: two first requests share one lock
        lock = self._locks.setdefault(team, asyncio.Lock())
        async with lock:
            runtime = self._runtimes.get(team)
            if self._settled(runtime):  # a request ahead in the lock settled it
                return runtime
            if runtime is None:
                seed = self._seeds.get(team)
                if seed is None:  # a team no key names (tests)
                    seed = load_seed(team, self._seed_dir)
                store = Store(self.settings.api.var_dir / f"{team}.db")
                try:
                    apply_seed(store, seed)
                except BaseException:
                    store.close()
                    raise
                runtime = self._runtimes[team] = TeamRuntime(team, store, None)
            # the first request, or a server that did not start and whose cool-down is over
            runtime.mcp = await self._start_mcp(team)
            if runtime.mcp is None:
                self._retry_at[team] = self._clock() + MCP_RETRY_S
            return runtime

    async def _start_mcp(self, team: str) -> Any:
        mcp = self._factory(team)
        try:
            await mcp.start()
        except Exception as error:  # noqa: BLE001 - the local tools keep working (HW 3, F43)
            log.warning(
                "the MCP server of team %s did not start (next try in %d s): %s",
                team,
                MCP_RETRY_S,
                error,
            )
            return None
        return mcp

    async def close(self) -> None:
        runtimes, self._runtimes = list(self._runtimes.values()), {}
        for runtime in runtimes:
            if runtime.mcp is not None:
                try:
                    await runtime.mcp.close()
                except Exception as error:  # noqa: BLE001 - shut-down goes on
                    log.warning("closing the MCP server of %s: %s", runtime.team, error)
            runtime.store.close()


class RunSlots:
    def __init__(self, limit: int, wait_s: float):
        self.limit = limit
        self.wait_s = wait_s
        self._semaphore = asyncio.Semaphore(limit)
        self.running = 0
        self.waiting = 0

    @asynccontextmanager
    async def slot(self) -> AsyncIterator[None]:
        self.waiting += 1
        try:
            await asyncio.wait_for(self._semaphore.acquire(), self.wait_s)
        except TimeoutError:
            raise ApiError(
                503,
                "busy",
                f"{self.limit} requests are running; try again shortly",
                retry_after=math.ceil(self.wait_s),
            ) from None
        finally:
            self.waiting -= 1
        self.running += 1
        try:
            yield
        finally:
            self.running -= 1
            self._semaphore.release()


@dataclass
class Resources:
    settings: Settings
    tracer: Tracer
    teams: Teams
    slots: RunSlots
    index: Index | None = None
    index_error: str | None = None
    corpus_hash: str = ""
    llm: Any = None  # ToolUseLLM, or None when no model key is set
    redis: Any = None  # step 32
    index_task: Any = None  # the background task that builds the index at start-up


@dataclass
class AgentRun:
    result: TurnResult
    session_id: int
    sources: list[dict]  # {"label", "title", "section", "url"}
    wrote: bool  # a tool that is not read-only was called (refused or not)


def _never(*_args: Any) -> bool:
    return False  # the service has no [y/N]: nothing is confirmed in a request


def cited_sources(answer: str, label_map: dict[str, str], index: Index) -> list[dict]:
    """The labels of the answer's citations, in order of first occurrence, with their documents."""
    chunks = {c.chunk_id: c for c in index.chunks}
    sources: list[dict] = []
    seen: set[str] = set()
    for group in CITE.findall(answer):
        for label in (part.strip() for part in group.split(",")):
            chunk = chunks.get(label_map.get(label, ""))
            if label in seen or chunk is None:  # a label no search gave is not a source
                continue
            seen.add(label)
            sources.append(
                {
                    "label": label,
                    "title": chunk.title,
                    "section": " > ".join(chunk.section_path),
                    "url": chunk.source_url,
                }
            )
    return sources


async def run_agent(
    question: str,
    caller: Caller,
    *,
    res: Resources,
    llm: Any,
    trace: RequestTrace,
    on_event: Callable[[str, dict], None] | None = None,
    max_seconds: float | None = None,
) -> AgentRun:
    if res.index is None:
        raise ApiError(
            503,
            "not_ready",
            "the search index is still loading",
            retry_after=NOT_READY_RETRY_S,
        )
    if llm is None:
        raise ApiError(
            503, "not_configured", "no model key is set: the service cannot answer"
        )
    runtime = await res.teams.get(caller.team)
    agent = res.settings.agent
    limits = agent.limits
    if max_seconds is not None:
        limits = limits.model_copy(update={"max_seconds": max_seconds})
    cfg = agent.model_copy(update={"autonomy": SERVICE_AUTONOMY, "limits": limits})
    session = AgentSession(
        cfg,
        llm=llm,
        index=res.index,
        store=runtime.store,
        tracer=res.tracer,
        team=caller.team,
        confirm=_never,
        faults=res.settings.faults,
        mcp=runtime.mcp,
    )
    result = await session.ask(question, trace=trace, on_event=on_event)
    registry = session.registry
    wrote = any(
        c.name in registry and not registry[c.name].read_only
        for c in result.state.calls
    )
    return AgentRun(
        result=result,
        session_id=session.session_id,
        sources=cited_sources(
            result.answer, runtime.store.label_map(session.session_id), res.index
        ),
        wrote=wrote,
    )


# one question: two calls ------------------------------------------------------------------------
#
# `admit` is everything that may refuse a request with an HTTP status. It runs before a response
# starts (the dependency `get_admission`), so a refusal is an ordinary HTTP error on every surface,
# never an event of a stream. `handle_ask` owns the rest and closes the admission whatever happens.


@dataclass
class Admission:
    caller: Caller
    endpoint: str
    trace: RequestTrace
    question: str  # as the agent will see it (masked from step 34 on)
    reservation: Any = None  # step 32
    masker: Any = None  # step 34
    _exit: Any = None  # the __exit__ of the trace's context manager
    _closed: bool = False

    def close(self, error: BaseException | None = None) -> None:
        """Write the trace line; a second call does nothing.

        A refusal (`ApiError`) is not a failure of the request: its line has the error code as its
        `stop`. Any other exception is recorded by the tracer as `stop: "error"`.
        """
        if self._closed:
            return
        self._closed = True
        if isinstance(error, ApiError):
            self.trace.line["stop"] = error.code
            self.trace.line["answer"] = error.message
            error = None
        if error is None:
            self._exit(None, None, None)
        else:
            self._exit(type(error), error, error.__traceback__)


async def admit(
    question: str,
    caller: Caller,
    *,
    res: Resources,
    endpoint: str,
    job_id: str | None = None,
    trace_id: str | None = None,
) -> Admission:
    meta = {
        "trace_id": trace_id,
        "key_name": caller.name,
        "endpoint": endpoint,
        "job_id": job_id,
        "team": caller.team,
        "model": res.settings.agent.model,
        "effort": res.settings.agent.effort,
    }
    manager = res.tracer.request(0, question, meta)
    trace = manager.__enter__()
    adm = Admission(
        caller=caller,
        endpoint=endpoint,
        trace=trace,
        question=question,
        _exit=manager.__exit__,
    )
    try:
        # 32: rate limit, budget reservation
        # 34: mask, injection check
        return adm
    except BaseException as error:
        adm.close(error)  # a refused request still has its trace line
        raise


def _usage(trace: RequestTrace, steps: int) -> Usage:
    calls = trace.line["model_calls"]
    return Usage(
        input_tokens=sum(c["input_tokens"] for c in calls),
        output_tokens=sum(c["output_tokens"] for c in calls),
        steps=steps,
    )


async def handle_ask(
    adm: Admission,
    *,
    res: Resources,
    llm: Any,
    on_event: Callable[[str, dict], None] | None = None,
    max_seconds: float | None = None,
) -> AskResponse:
    error: BaseException | None = None
    try:
        # 32: cache lookup
        # 36: circuit
        async with res.slots.slot():
            run = await run_agent(
                adm.question,
                adm.caller,
                res=res,
                llm=llm,
                trace=adm.trace,
                on_event=on_event,
                max_seconds=max_seconds,
            )
        # 34: output check
        # 32: cache write
        # 32: settle
        # 34: unmask
        state = run.result.state
        return AskResponse(
            answer=run.result.answer,
            sources=[Source(**s) for s in run.sources],
            stop=run.result.stop,
            partial=run.result.partial,
            usage=_usage(adm.trace, state.steps),
            cost_usd=round(state.usd, 6),
            trace_id=adm.trace.trace_id,
        )
    except BaseException as caught:
        error = caught
        raise
    finally:
        adm.close(error)
