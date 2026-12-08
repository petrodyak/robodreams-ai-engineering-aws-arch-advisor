"""One request of the service, from its admission to its response (spec §7).

- `Teams`: a key's team selects its SQLite file (`var/api/<team>.db`, ADR-0017) and its MCP server
  process. Both are opened on the team's first request and kept for the life of the process; two
  first requests that arrive together open them once (a lock per team). The team's memory seed is
  read when the service starts (a broken seed stops the start) and applied when its store is
  opened (D46). An MCP server that did not start is tried again by one
  request after `MCP_RETRY_S`; until then the team's requests have the local tools only.
- `RunSlots`: a bound on the agent runs in progress. A request that gets no slot within
  `run_wait_s` is refused with 503 `busy` and a `Retry-After`; `running` and `waiting` are the
  saturation numbers of the metrics (step 35). A key holds at most its own `max_runs` of them,
  waiting or running (patch 40.4, S7c): its next request is `busy` at once, before it waits, so one
  key cannot take every slot from the others. The counters live in the process (one process).
- `run_agent`: one `AgentSession` per request (D28), with the team's store and MCP tools. The
  service's autonomy is set here, never read from `config/agent.yaml`, so `auto` (tests only) cannot
  reach the service (F47). It is `queue` (spec §9, ADR-0016): `record_finding` validates as in HW 3
  and puts the finding in the team's approvals file for a person to decide; `remember` answers NOT
  DONE (D46). The session is never closed and never renewed, so a request writes no episode (spec
  §7 "Memory through the API").
"""

import asyncio
import logging
import math
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import anthropic
import anyio
from redis.exceptions import RedisError

from src.agent.critic import CITE
from src.agent.findings import PENDING, Proposal, requests_a_record
from src.agent.loop import TurnResult
from src.agent.mcp_client import McpTools
from src.agent.session import AgentSession, relevant_searches
from src.agent.store import Store
from src.agent.tools import ToolOutcome
from src.agent.tracing import RequestTrace, Tracer
from src.api.alerts import alerting, provider_failure
from src.api.approvals import Approval, ApprovalStore
from src.api.auth import Caller
from src.api.cache import (
    AnswerCache,
    CachedAnswer,
    bump_state,
    cache_key,
    cacheable,
    state_version,
    team_files_hash,
)
from src.api.errors import ApiError
from src.api.failover import Circuit, after_failure, circuit_of, classify
from src.api.guardrails import injection
from src.api.guardrails.output import (
    allowed_hosts,
    mark_corpus_links,
    strip_foreign_urls,
)
from src.api.guardrails.pii import Masker
from src.api.limits import check_rate, reserve, settle
from src.api.logs import request_log
from src.api.metrics import Metrics
from src.api.schemas import AskResponse, PendingApproval, Source, Usage
from src.api.seed import SEED_DIR, apply_seed, load_seed, seed_hash
from src.api.settings import Settings
from src.rag.index import Index

log = logging.getLogger("src.api")

# in an answer, in place of the text of a model call's exception (patch 40.3)
FAILED_CALL = "the trace id names it in the service log"
SERVICE_AUTONOMY = "queue"  # spec D29, ADR-0016
NOT_READY_RETRY_S = 5
# After a failed MCP start the team's requests run with the local tools for this long before one
# request tries again: a start can take its whole timeout, under the team's lock, inside a run slot.
MCP_RETRY_S = 60


@dataclass
class TeamRuntime:
    team: str
    store: Store
    mcp: Any  # McpTools, or None when its server did not start
    approvals: ApprovalStore  # var/api/<team>.approvals.db, opened on its first use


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
        # hashed with the seed that is applied: a file edited later must not change the cache key
        # of answers made over the old seed
        self._seed_hashes = {t: seed_hash(t, seed_dir) for t in self._seeds}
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

    def seed_hash(self, team: str) -> str:
        """The hash of the team's seed as read at the start: part of the cache key (spec §8)."""
        known = self._seed_hashes.get(team)
        return known if known is not None else seed_hash(team, self._seed_dir)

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
                approvals = ApprovalStore(
                    self.settings.api.var_dir / f"{team}.approvals.db"
                )
                runtime = self._runtimes[team] = TeamRuntime(
                    team, store, None, approvals
                )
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
            runtime.approvals.close()


class RunSlots:
    def __init__(self, limit: int, wait_s: float):
        self.limit = limit
        self.wait_s = wait_s
        self._semaphore = asyncio.Semaphore(limit)
        self.running = 0
        self.waiting = 0
        self.held: dict[str, int] = {}  # key name -> its requests waiting or running

    @asynccontextmanager
    async def slot(self, key_name: str, limit: int) -> AsyncIterator[None]:
        """A run slot for `key_name`, which may hold `limit` of them (waiting or running)."""
        if (
            self.held.get(key_name, 0) >= limit
        ):  # no await before the count: no race in one loop
            raise ApiError(
                503,
                "busy",
                f"this key already has {limit} requests running; try again shortly",
                retry_after=math.ceil(self.wait_s) or 1,
            )
        self.held[key_name] = self.held.get(key_name, 0) + 1
        try:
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
        finally:
            left = self.held[key_name] - 1
            if left:
                self.held[key_name] = left
            else:
                del self.held[key_name]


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
    redis: Any = None  # redis.asyncio.Redis: limits, budget, cache
    index_task: Any = None  # the background task that builds the index at start-up
    jobs: Any = None  # jobs.Jobs: the review jobs (step 33)
    allowed_hosts: frozenset[str] | None = None  # the output check's hosts (step 34)
    hosts_of: Any = None  # the index they were computed from
    metrics: Metrics = field(default_factory=Metrics)  # step 35, spec §11
    health: Any = None  # alerts.ProviderHealth: every model call's outcome (§11)
    alert: Any = None  # alerts.Alert over the same window
    alert_task: Any = None  # the lifespan's task that evaluates the alert

    def __post_init__(self) -> None:
        if self.health is None:
            self.health, self.alert = alerting(self.settings, self.metrics)


@dataclass
class AgentRun:
    result: TurnResult
    session_id: int
    sources: list[dict]  # {"label", "title", "section", "url"}
    wrote: bool  # a tool that is not read-only was called (refused or not)
    # the approvals this request's record_finding calls put in the queue (one per proposal)
    pending: list[Approval] = field(default_factory=list)
    # an answer after searches that found nothing relevant: "the corpus has nothing" (§11)
    found_nothing: bool = False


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
    pending: dict[int, Approval] = {}

    def observe(kind: str, data: dict) -> None:
        """The agent's stages in the trace (spec §11), then the caller's own handling."""
        if kind == "model_call":
            t = data["turn"]
            res.health.record(True)  # a call that returned, after its retries (§11)
            trace.add_stage(
                "model",
                t.latency_ms,
                input_tokens=t.input_tokens,
                output_tokens=t.output_tokens,
                usd=t.cost_usd,
                ttft_ms=t.ttft_ms,
                attempts=t.attempts,
                backoff_ms=t.backoff_ms,
            )
        elif kind == "tool_call":
            record = data["record"]
            timings = (record.outcome.data or {}).get("timings_ms", {})
            trace.add_stage("tool", record.ms, tool=record.name, **timings)
        elif kind == "critic":
            trace.add_stage("critic", data.get("ms", 0), problems=len(data["problems"]))
        if on_event is not None:
            on_event(kind, data)

    def propose(proposal: Proposal) -> ToolOutcome:
        # the summary is the model's text that a person reads in the queue and the store keeps:
        # it passes the output check as an answer does (patch 40.3)
        summary, removed = strip_foreign_urls(proposal.summary, corpus_hosts(res))
        if removed:
            trace.add_stage("guard_output", 0, urls_removed=len(removed), of="summary")
            log.warning(
                "request %s: %d link(s) outside the corpus removed from a finding's summary",
                trace.trace_id,
                len(removed),
            )
        approval = runtime.approvals.add(
            proposal.model_copy(update={"summary": summary}),
            key_name=caller.name,
            trace_id=trace.trace_id,
            now=datetime.now(UTC),
        )
        pending[approval.id] = approval
        return ToolOutcome(
            text=PENDING.format(id=approval.id),
            is_error=False,
            data={"approval_id": approval.id, "status": "pending"},
        )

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
        propose=propose,
        chunk_guard=injection.check,  # spec §10: retrieved text with an instruction is withheld
        search_timings=True,  # spec §11: the search stage in embed, retrieve and rerank
    )
    result = await session.ask(question, trace=trace, on_event=observe)
    res.health.run_ended(result)  # a provider failure that stopped the run (§11)
    registry = session.registry
    calls = result.state.calls
    wrote = any(c.name in registry and not registry[c.name].read_only for c in calls)
    # the critic's rule (HW 3): searched, and no search found anything in the high band
    searched = any(c.name == "search_corpus" for c in calls)
    found_nothing = (
        result.stop == "answer"
        and searched
        and not relevant_searches(calls, cfg.relevance_threshold)
    )
    return AgentRun(
        found_nothing=found_nothing,
        result=result,
        session_id=session.session_id,
        sources=cited_sources(
            result.answer, runtime.store.label_map(session.session_id), res.index
        ),
        wrote=wrote,
        pending=list(pending.values()),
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
    question: str  # as the agent, the cache key and the trace see it: masked (spec §10)
    reservation: Any = None  # limits.Reservation of the daily budget, settled once
    cached: AskResponse | None = (
        None  # a cache hit found at the admission: no reservation, no run
    )
    cache: Any = None  # the AnswerCache a cacheable run is written to; None: no cache
    cache_key: str | None = None
    masker: Masker = field(
        default_factory=Masker
    )  # this request's masks, in memory only
    metrics: Metrics | None = None  # counts the request when it ends (§11)
    found_nothing: bool = False  # set by `handle_ask` from the run
    run_started: bool = (
        False  # the run took its slot: a cancel after it pays the floor (40.4)
    )
    _exit: Any = None  # the __exit__ of the trace's context manager
    _closed: bool = False
    _settled: bool = False

    @property
    def spent_usd(self) -> float:
        """What the request's model calls cost so far: also known after a cancel or a failure."""
        return sum(c["usd"] for c in self.trace.line["model_calls"])

    def close(self, error: BaseException | None = None) -> None:
        """Write the trace line; a second call does nothing.

        A refusal (`ApiError`) is not a failure of the request: its line has the error code as its
        `stop`. Any other exception is recorded by the tracer as `stop: "error"`.
        """
        if self._closed:
            return
        self._closed = True
        status = _status_of(error)
        if isinstance(error, ApiError):
            self.trace.line["stop"] = error.code
            self.trace.line["answer"] = error.message
            error = None
        # the whole request, from the admission to now: the last stage (spec §11)
        self.trace.add_stage("total", self.trace._offset_ms())
        try:
            if error is None:
                self._exit(None, None, None)
            else:
                self._exit(type(error), error, error.__traceback__)
        finally:
            # after the exit: the tracer has set the stop of a failure by then
            request_log(
                self.trace,
                endpoint=self.endpoint,
                key_name=self.caller.name,
                status=status,
            )
            if self.metrics is not None:
                self.metrics.observe(
                    self.trace.line,
                    endpoint=self.endpoint,
                    status=status,
                    found_nothing=self.found_nothing,
                )


def _status_of(error: BaseException | None) -> int:
    """The HTTP status a request ended with, as the log and the metrics count it."""
    if error is None:
        return 200
    if isinstance(error, ApiError):
        return error.status
    if isinstance(error, asyncio.CancelledError):
        return 499  # the client went away (nginx's code; no response was sent)
    return 500


async def admit(
    question: str,
    caller: Caller,
    *,
    res: Resources,
    endpoint: str,
    job_id: str | None = None,
    trace_id: str | None = None,
    use_cache: bool = False,
) -> Admission:
    # nothing below sees the client's personal data, the trace included (spec §10); the question
    # as typed stays in this function, for the injection check
    mask_started = time.perf_counter()
    masker = Masker()
    typed, question = question, masker.mask(question)
    mask_s = time.perf_counter() - mask_started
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
        masker=masker,
        metrics=res.metrics,
        _exit=manager.__exit__,
    )
    try:
        limits = res.settings.limits_for(caller.name)
        # first: nothing that costs runs for a request over its rate
        with trace.stage("rate_limit"):
            await check_rate(
                res.redis, caller.name, limits.requests_per_minute, now=time.time()
            )
        # After the rate limit (patch 40.2): the injection check is CPU work on the event loop,
        # and a caller over its rate gets none of it. It reads the question as typed: a mask hides
        # the address an attack names (review I1). It returns a family name only, so nothing of
        # the question leaves here. The stage is the mask and the check together. A link to a
        # host of the corpus is marked first: it is no place to send to (F115). Only a question
        # with a link asks for the corpus' hosts, so the admission of every other one does not
        # depend on the index.
        check_started = time.perf_counter()
        checked = typed
        if "//" in typed:
            checked = mark_corpus_links(typed, corpus_hosts(res))
        family = injection.check(checked)
        guard_ms = round((mask_s + time.perf_counter() - check_started) * 1000)
        trace.add_stage(
            "guard_input",
            guard_ms,
            masks=sum(masker.counts.values()),
            blocked=family is not None,
            **({"family": family} if family is not None else {}),
        )
        # before the cache and before any model call: a blocked question spends nothing (§10)
        if family is not None:
            raise ApiError(
                400,
                "blocked_by_guardrail",
                f"the question reads as an instruction to the model ({family}); "
                "ask it as a question about your architecture or AWS",
            )
        # a hit is free (spec §8): looked up before the reservation, it is served also to a key
        # whose budget is spent. Questions only: a review job is never cached, and neither is
        # a request to record a finding (patch 34.1): it is a request to act, so it always
        # reaches the agent, also when the model then calls no tool. Without a lookup there is
        # no cache on the admission, so nothing is read and nothing is written.
        if use_cache and res.settings.cache_enabled and not requests_a_record(question):
            with trace.stage("cache") as stage:
                await _lookup(adm, res)
                stage["hit"] = adm.cached is not None
            if adm.cached is not None:
                return adm
        adm.reservation = await reserve(
            res.redis,
            caller.name,
            res.settings.agent.limits.max_usd,
            limits.daily_usd,
            now=datetime.now(UTC),
            total_usd=res.settings.api.daily_usd_total,
        )
        return adm
    except BaseException as error:
        await abandon(adm, res, error)  # a refused request gives its reservation back
        raise


SETTLE_TIMEOUT_S = 5


def _cancelled(error: BaseException | None) -> bool:
    return isinstance(error, asyncio.CancelledError | anyio.get_cancelled_exc_class())


async def release(
    adm: Admission, res: Resources, error: BaseException | None = None
) -> None:
    """Replaces the budget reservation by what the request spent; a second call does nothing.

    Shielded from cancellation: a client that leaves must not keep the reservation for the rest
    of the day. A Redis error is logged, never raised: the answer is already paid for (Review
    Focus 3).

    A request cancelled after its run took a slot settles at least `cancelled_call_usd` (patch
    40.4, F95): a model call cut off by the cancel is billed by the provider all the same and
    its usage is never read, so a client that opened streams and left settled $0 and was held by
    the rate limit only. A request cancelled before its run (waiting for a slot, a cache hit)
    settles what it spent, as a finished one does.
    """
    if adm._settled or adm.reservation is None:
        return
    adm._settled = True
    spent = adm.spent_usd
    if adm.run_started and _cancelled(error):
        spent = max(spent, res.settings.api.cancelled_call_usd)
    with anyio.CancelScope(shield=True):
        try:
            with anyio.fail_after(SETTLE_TIMEOUT_S):
                await settle(res.redis, adm.reservation, spent)
        except (RedisError, TimeoutError) as failed:
            log.warning(
                "request %s: the budget reservation was not settled: %s",
                adm.trace.trace_id,
                failed,
            )


async def abandon(
    adm: Admission, res: Resources, error: BaseException | None = None
) -> None:
    """An admission that will not reach `handle_ask`: settle what it spent and close it."""
    await release(adm, res, error)
    adm.close(error)


def _usage(trace: RequestTrace, steps: int) -> Usage:
    calls = trace.line["model_calls"]
    return Usage(
        input_tokens=sum(c["input_tokens"] for c in calls),
        output_tokens=sum(c["output_tokens"] for c in calls),
        steps=steps,
    )


# the answer cache (spec §8) -------------------------------------------------------------------------
#
# A Redis error in the cache is logged and the request goes on without it: the limits fail closed,
# the cache fails open (an optimisation that is down costs money, not correctness).

CACHED_FIELDS = {"answer", "sources", "stop", "partial"}
PENDING_FIELDS = set(PendingApproval.model_fields)


async def _lookup(adm: Admission, res: Resources) -> None:
    """Sets the admission's cache, key and hit; on any error of the cache, none of them."""
    team = adm.caller.team
    api = res.settings.api
    cache = AnswerCache(res.redis, ttl_s=api.cache_ttl_s, stale_s=api.cache_stale_s)
    try:
        key = cache_key(
            team=team,
            question=adm.question,
            agent=res.settings.agent,
            corpus_hash=res.corpus_hash,
            # file reads off the event loop; an unreadable file (OneDrive) is an OSError
            files_hash=await asyncio.to_thread(team_files_hash, team),
            seed_hash=res.teams.seed_hash(team),
            state_version=await state_version(res.redis, team),
        )
        # under FAULTS no hit is served here (step 36, ruling A): a run with a fault injected
        # tests the way to the model, so it must reach it; the fallback still reads the entry
        hit = None if res.settings.faults else await cache.get(key, now=time.time())
        # built here, inside the guard: an entry of another shape is a miss, not a 500
        cached = None if hit is None else _from_cache(adm, hit)
    except (RedisError, OSError, ValueError, KeyError, TypeError) as error:
        # ValueError covers a JSON decode error and pydantic's ValidationError
        log.warning(
            "request %s: the answer cache was not read: %s: %s",
            adm.trace.trace_id,
            type(error).__name__,
            error,
        )
        return
    adm.cache, adm.cache_key, adm.cached = cache, key, cached


async def _store(adm: Admission, response: AskResponse) -> None:
    try:
        await adm.cache.put(
            adm.cache_key, response.model_dump(include=CACHED_FIELDS), now=time.time()
        )
    except RedisError as error:
        log.warning(
            "request %s: the answer was not written to the cache: %s",
            adm.trace.trace_id,
            error,
        )


async def _bump(adm: Admission, res: Resources) -> None:
    """Raise the team's state version; a Redis error is logged (the cache fails open)."""
    try:
        await bump_state(res.redis, adm.caller.team)
    except RedisError as error:
        log.warning(
            "request %s: the team's cache state was not bumped: %s",
            adm.trace.trace_id,
            error,
        )


def _from_cache(adm: Admission, hit: CachedAnswer) -> AskResponse:
    """A hit: the stored answer, nothing spent, this request's trace id; still masked."""
    return AskResponse(
        **hit.body,
        cached=True,
        cached_age_s=hit.age_s,
        usage=Usage(input_tokens=0, output_tokens=0, steps=0),
        cost_usd=0.0,
        trace_id=adm.trace.trace_id,
    )


def _trace_hit(adm: Admission, res: Resources, cached: AskResponse) -> None:
    """The trace line of a hit: the stored answer, what would have run it, nothing spent."""
    line = adm.trace.line
    agent = res.settings.agent
    line["prompt_version"] = agent.prompt_version
    line["tools_version"] = agent.tools_version
    line["stop"] = cached.stop
    line["answer"] = cached.answer
    line["totals"] = {
        "steps": 0,
        "tokens": 0,
        "usd": 0.0,
        "ms": round((time.perf_counter() - adm.trace._started) * 1000),
        "partial": cached.partial,
        "cached": True,
    }


def corpus_hosts(res: Resources) -> frozenset[str]:
    """The corpus' hosts, computed once per index (the output check, spec §10)."""
    index = res.index
    if res.allowed_hosts is None or res.hosts_of is not index:
        res.allowed_hosts = allowed_hosts(index.chunks if index is not None else [])
        res.hosts_of = index
    return res.allowed_hosts


def _unmasked(adm: Admission, response: AskResponse) -> AskResponse:
    """The response with the client's own values: the last thing before it leaves (spec §10).

    The cache holds the masked response, so a hit is unmasked with the masks of the request that
    reads it: two clients with different phones share one entry and each gets its own number.
    """
    unmask = adm.masker.unmask
    return response.model_copy(
        update={
            "answer": unmask(response.answer),
            "pending_approvals": [
                p.model_copy(update={"summary": unmask(p.summary)})
                for p in response.pending_approvals
            ],
        }
    )


# the fallback (spec §12) -----------------------------------------------------------------------------


async def _circuit_hears(circuit: Circuit, adm: Admission, run: AgentRun) -> None:
    """How the run's model calls ended: one count per call after its retries (§12).

    A run that stopped on the provider's failure is that failure only, also when calls before it
    returned: those calls happened before the outage, and their success would close a circuit that
    other requests opened meanwhile, or one this run was the probe of (step 36 review, I1). A run
    whose calls all returned is a success.
    """
    now = time.time()
    if provider_failure(run.result) is not None:
        await circuit.record(False, now=now)
    elif adm.trace.line["model_calls"]:
        await circuit.record(True, now=now)


async def _stored_answer(adm: Admission) -> tuple[Any, AskResponse | None]:
    """The fallback's lookup: an entry past its TTL is acceptable while it is stored (§12)."""
    if adm.cache is None:
        return None, None
    try:
        hit = await adm.cache.get(adm.cache_key, allow_stale=True, now=time.time())
        return hit, (None if hit is None else _from_cache(adm, hit))
    except (RedisError, ValueError, KeyError, TypeError) as error:
        log.warning(
            "request %s: the answer cache was not read for the fallback: %s: %s",
            adm.trace.trace_id,
            type(error).__name__,
            error,
        )
        return None, None


def _refuse_a_failed_call(adm: Admission, error: BaseException) -> None:
    """A model call that failed for good and is not the provider's outage (§12 "Not an outage")."""
    kind = classify(error)
    if kind == "not_configured":
        log.error(
            "request %s: the model key was refused (%s): set a valid ANTHROPIC_API_KEY",
            adm.trace.trace_id,
            type(error).__name__,
        )
        raise ApiError(
            503,
            "not_configured",
            "the model key was refused: the service cannot answer",
        ) from None
    if kind == "bug" and isinstance(error, anthropic.APIStatusError):
        raise error  # another 4xx: a request this code built wrongly, answered as a bug (500)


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
        if adm.cached is not None:  # found at the admission: no run slot, no model call
            _trace_hit(adm, res, adm.cached)
            return _unmasked(adm, adm.cached)
        circuit = circuit_of(res)
        run: AgentRun | None = None
        if await circuit.allow(now=time.time()):
            max_runs = res.settings.limits_for(adm.caller.name).max_runs
            async with res.slots.slot(adm.caller.name, max_runs):
                adm.run_started = True
                run = await run_agent(
                    adm.question,
                    adm.caller,
                    res=res,
                    llm=llm,
                    trace=adm.trace,
                    on_event=on_event,
                    max_seconds=max_seconds,
                )
            await _circuit_hears(circuit, adm, run)
        # an outage: the circuit skipped the model, or the run stopped on the provider's failure.
        # A stop "error" with no exception is the price-tier stop of HW 3: its partial result.
        outage = run is None
        failed = None if run is None else run.result.exception
        if run is not None and run.result.stop == "error" and failed is not None:
            if run.pending and classify(failed) != "outage":
                # refused below: the approval is queued all the same, so the team's cached answers
                # must stop matching (step 36 review, I2); an outage answers with it, bumped there
                await _bump(adm, res)
            _refuse_a_failed_call(adm, failed)
            outage = classify(failed) == "outage"
        if outage:
            hit, stored = await _stored_answer(adm)
            choice = after_failure(run, hit if stored is not None else None)
            adm.trace.add_stage("fallback", 0, answer=choice, circuit_open=run is None)
            if choice == "unavailable":
                raise ApiError(
                    503,
                    "provider_unavailable",
                    "the model provider is not answering; try again shortly",
                    retry_after=res.settings.api.circuit_open_s,
                )
            if choice == "cached":
                if run is None:
                    _trace_hit(adm, res, stored)
                    degraded = stored.model_copy(update={"degraded": True})
                else:  # the run's calls before the failure were paid: the response says so
                    degraded = stored.model_copy(
                        update={
                            "degraded": True,
                            "usage": _usage(adm.trace, run.result.state.steps),
                            "cost_usd": round(run.result.state.usd, 6),
                        }
                    )
                return _unmasked(adm, degraded)  # never written back to the cache
        state = run.result.state
        adm.found_nothing = run.found_nothing
        text = run.result.answer
        if run.result.error:
            # the agent's partial answer names the exception ("Type: message", for the CLI). A
            # client gets the fact and the id of the log line, not the text of an internal error
            log.warning(
                "request %s: a model call failed for good: %s",
                adm.trace.trace_id,
                run.result.error,
            )
            text = text.replace(run.result.error, FAILED_CALL)
        with adm.trace.stage("guard_output") as stage:
            answer, removed = strip_foreign_urls(text, corpus_hosts(res))
            stage["urls_removed"] = len(removed)
        if removed:
            log.warning(
                "request %s: %d link(s) outside the corpus removed from the answer",
                adm.trace.trace_id,
                len(removed),
            )
        response = AskResponse(
            answer=answer,
            sources=[Source(**s) for s in run.sources],
            stop=run.result.stop,
            partial=run.result.partial,
            degraded=outage,  # the partial result of a request that queued an approval
            usage=_usage(adm.trace, state.steps),
            cost_usd=round(state.usd, 6),
            trace_id=adm.trace.trace_id,
            pending_approvals=[
                PendingApproval(**a.model_dump(include=PENDING_FIELDS))
                for a in run.pending
            ],
        )
        if (
            run.pending
        ):  # the team's state changed: its cached answers stop matching (§8)
            await _bump(adm, res)
        if not outage and adm.cache is not None and cacheable(run, res.settings):
            await _store(adm, response)
        return _unmasked(adm, response)
    except BaseException as caught:
        error = caught
        raise
    finally:
        await release(adm, res, error)
        adm.close(error)
