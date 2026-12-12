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
- `run_agent`: one `AgentSession` per request, with the team's store and MCP tools; a follow-up
  of a conversation resumes the session of its first turn (D48, which replaces D28). The
  service's autonomy is set here, never read from `config/agent.yaml`, so `auto` (tests only) cannot
  reach the service (F47). It is `queue` (spec §9, ADR-0016): `record_finding` validates as in HW 3
  and puts the finding in the team's approvals file for a person to decide; `remember` answers NOT
  DONE (D46). The session is never closed and never renewed, so a request writes no episode (spec
  §7 "Memory through the API").
"""

import asyncio
import logging
import math
import re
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
from src.agent.session import AgentSession, Resume, relevant_searches
from src.agent.store import Store
from src.agent.tools import ToolOutcome
from src.agent.tracing import RequestTrace, Tracer
from src.api.alerts import alerting, provider_failure, service_alerting
from src.api.approvals import Approval, ApprovalStore, current_hash, registry_busy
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
from src.api.conversations import (
    Conversation,
    Taken,
    bind,
    forget_turn,
    hold,
    resolve,
    resumed,
    seeded,
    store_answer,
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
from src.api.metrics import Metrics, stage_times
from src.api.schemas import (
    AskResponse,
    PendingApproval,
    Source,
    StageTime,
    Usage,
)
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
        mcp_factory: Callable[[str], Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
        seed_dir: Path = SEED_DIR,
    ):
        self.settings = settings
        # the service's own: the team's server also reads the architectures added over the API
        self._factory = mcp_factory or (
            lambda team: McpTools(team, added_registry=settings.added_registry)
        )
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
        if runtime.mcp is not None:
            return runtime.mcp.alive  # a dead server is replaced by `get` (F43)
        return self._clock() < retry_at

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
            if runtime is not None and runtime.mcp is not None:
                # its server died: close the old client (its error must not stop the request) and
                # start a new one now; there is no cool-down, nothing failed to start (F43)
                dead, runtime.mcp = runtime.mcp, None
                self._retry_at.pop(team, None)
                try:
                    await dead.close()
                except Exception as error:  # noqa: BLE001 - the new server is started anyway
                    log.warning("closing the dead MCP server of %s: %s", team, error)
            if runtime is None:
                runtime = self._new_runtime(team)
            # the first request, or a server that did not start and whose cool-down is over
            runtime.mcp = await self._start_mcp(team)
            if runtime.mcp is None:
                self._retry_at[team] = self._clock() + MCP_RETRY_S
            return runtime

    def _new_runtime(self, team: str) -> TeamRuntime:
        seed = self._seeds.get(team)
        if seed is None:  # a team no key names (tests)
            seed = load_seed(team, self._seed_dir)
        store = self._guard(team, self._path(team, "db"), Store)
        try:
            apply_seed(store, seed)
        except BaseException:
            store.close()
            raise
        # lazy as before: `get` creates no approvals file; `open_all` opens it at the start
        approvals = ApprovalStore(self._path(team, "approvals.db"))
        runtime = self._runtimes[team] = TeamRuntime(team, store, None, approvals)
        return runtime

    def _path(self, team: str, suffix: str) -> Path:
        return self.settings.api.var_dir / f"{team}.{suffix}"

    @staticmethod
    def _guard(team: str, path: Path, open_file: Callable[[Path], Any]) -> Any:
        """Open one database file; a failure names the team and the file (P11)."""
        try:
            return open_file(path)
        except Exception as error:
            raise RuntimeError(
                f"team {team}: the database {path} cannot be opened: {error}"
            ) from error

    async def open_all(self) -> None:
        """Open the stores of every team a key names, so a broken file stops the start and not
        the first request of its team. The MCP servers stay lazy (`get` starts them)."""
        try:
            for team in self._seeds:
                if team not in self._runtimes:
                    approvals = self._new_runtime(team).approvals
                    self._guard(team, approvals.path, lambda _p, a=approvals: a.open())
        except BaseException:
            await self.close()  # what was opened before the broken one
            raise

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
    service_alert: Any = (
        None  # alerts.Alert over the share of failed /v1 responses (patch 40.6.5)
    )
    alert_task: Any = None  # the lifespan's task that evaluates the alert
    lease: Any = None  # lease.Lease: one process at a time (patch 40.5)
    lease_task: Any = None  # the lifespan's task that renews it
    # the conversations with a request in progress (step 41, design §5.4)
    taken: Taken = field(default_factory=Taken)
    # when this process rebuilt the sandbox team (D47); None with demo mode off. The sandbox's
    # approvals and findings are those made since then (patch 40.23)
    sandbox_since: datetime | None = None

    def __post_init__(self) -> None:
        if self.health is None:
            self.health, self.alert = alerting(self.settings, self.metrics)
        if self.service_alert is None:
            self.service_alert = service_alerting(self.settings)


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
    # the session's label map and architecture reads (id -> hash, the last read last) after the
    # run: what a cache hit of a first turn leaves in its session (step 41, design §5.3)
    labels: dict[str, str] = field(default_factory=dict)
    architectures: dict[str, str] = field(default_factory=dict)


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
    resume: Resume | None = None,  # a follow-up: the conversation's session (step 41)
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
        # a follow-up resumes the conversation's session; never closed or renewed here either,
        # so it writes no episode (D46)
        resume=resume,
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
    labels = runtime.store.label_map(session.session_id)
    return AgentRun(
        found_nothing=found_nothing,
        result=result,
        session_id=session.session_id,
        sources=cited_sources(result.answer, labels, res.index),
        wrote=wrote,
        pending=list(pending.values()),
        labels=labels,
        architectures=runtime.store.architectures(session.session_id),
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
    # the architecture the question is asked within (patch 40.25); None: as typed
    architecture_id: str | None = None
    reservation: Any = None  # limits.Reservation of the daily budget, settled once
    cached: AskResponse | None = (
        None  # a cache hit found at the admission: no reservation, no run
    )
    cache: Any = None  # the AnswerCache a cacheable run is written to; None: no cache
    cache_key: str | None = None
    # a hit's labels and architecture reads, out of the response: what a first turn served from
    # the cache writes into its new session (step 41, design §5.3)
    cached_labels: dict[str, str] = field(default_factory=dict)
    cached_architectures: dict[str, str] = field(default_factory=dict)
    masker: Masker = field(
        default_factory=Masker
    )  # this request's masks, in memory only
    metrics: Metrics | None = None  # counts the request when it ends (§11)
    found_nothing: bool = False  # set by `handle_ask` from the run
    run_started: bool = (
        False  # the run took its slot: a cancel after it pays the floor (40.4)
    )
    # the hold of the circuit's half-open probe this request took, until it reports (F83): `release`
    # gives it back, so a refused, cancelled or failed request does not hold the next one off
    probe_token: str | None = None
    # step 41: the conversation the request starts or continues; None: neither (D48)
    conversation: Conversation | None = None
    # set once the follow-up holds its conversation; `close` frees it
    _taken: Taken | None = None
    _exit: Any = None  # the __exit__ of the trace's context manager

    def scoped(self, masked: str) -> str:
        """The masked question as the model gets it: after the prefix of its architecture."""
        if self.architecture_id is None:
            return masked
        return WITHIN_QUESTION.format(
            architecture_id=self.architecture_id, question=masked
        )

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
        # the conversation is held until the request ends, on every path: an answer, a refusal
        # after the take, a failure, a client that left (design §5.4)
        if self._taken is not None:
            self._taken.free(self.caller.team, self.conversation.session_id)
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


# what the model gets for a question asked within an architecture (patch 40.25): the agent reads
# that architecture with its tools, as for a question that names it. Written after the mask and
# the injection check, which read what the person typed only (review of 40.25, C1, M2)
WITHIN_QUESTION = "About the architecture {architecture_id}: {question}"


async def _check_within(res: Resources, team: str, architecture_id: str) -> None:
    """The team's registry has the architecture (patch 40.25), read as `GET` reads it.

    An id that is not the team's is a 404 whatever the reason (not there, another team's, no
    valid architecture); a registry that does not answer is 503 `busy`, "try again".
    """
    runtime = await res.teams.get(team)
    try:
        found = await current_hash(
            runtime, architecture_id, timeout=res.settings.agent.limits.tool_timeout_s
        )
    except ApiError as error:
        if (
            error.code == "busy"
        ):  # its default text speaks of an approval: none is part of this
            raise registry_busy("try again") from None
        raise
    if found is None:
        raise ApiError(
            404, "not_found", f"no architecture {architecture_id} for your team"
        )


async def admit(
    question: str,
    caller: Caller,
    *,
    res: Resources,
    endpoint: str,
    job_id: str | None = None,
    trace_id: str | None = None,
    use_cache: bool = False,
    new_conversation: bool = False,
    conversation_id: str | None = None,
    scope: dict | None = None,
    architecture_id: str | None = None,
) -> Admission:
    limits = res.settings.limits_for(caller.name)
    # first: nothing that costs runs for a request over its rate, and (Q6, patch 40.6) a request
    # refused for its rate opens no trace: it has no admission, so the middleware writes its one
    # log line, and its counts are made here
    rate_started = time.perf_counter()
    refused: BaseException | None = None
    try:
        await check_rate(
            res.redis, caller.name, limits.requests_per_minute, now=time.time()
        )
    except BaseException as error:
        if isinstance(error, ApiError) and error.code == "rate_limited":
            if res.metrics is not None:
                ms = round((time.perf_counter() - rate_started) * 1000)
                res.metrics.observe(
                    {"stop": error.code, "stages": [{"name": "rate_limit", "ms": ms}]},
                    endpoint=endpoint,
                    status=error.status,
                )
            raise
        refused = error  # any other refusal (Redis down) keeps its trace line below
    rate_ms = round((time.perf_counter() - rate_started) * 1000)
    # nothing below sees the client's personal data, the trace included (spec §10); the question
    # as typed stays in this function, for the injection check
    mask_started = time.perf_counter()
    masker = Masker()
    typed, question = question, masker.mask(question)
    if (
        architecture_id is not None
    ):  # the prefix after the mask: it never masks the id (40.25)
        question = WITHIN_QUESTION.format(
            architecture_id=architecture_id, question=question
        )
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
    trace.add_stage("rate_limit", rate_ms)  # measured above, before the trace existed
    adm = Admission(
        caller=caller,
        endpoint=endpoint,
        trace=trace,
        question=question,
        architecture_id=architecture_id,
        masker=masker,
        metrics=res.metrics,
        _exit=manager.__exit__,
    )
    if scope is not None:
        # the admission writes this request's one line when it closes (a review: when its job
        # ends), so the middleware writes none (patch 40.6)
        scope["request_line"] = True
    if new_conversation:
        # a first turn has no history: admitted as a request without one, the cache included
        # (design §5.3); its session exists after the run
        adm.conversation = Conversation(session_id=None)
    try:
        if refused is not None:
            raise refused
        # a follow-up (design §5.4): after the rate limit, so a caller over its rate reads
        # nothing of a conversation; its masks are numbered after the conversation's
        follow_up = (
            None
            if conversation_id is None
            else await resolve(adm, res, conversation_id, typed)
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
        # the architecture a question is asked within (patch 40.25): after the rate limit and
        # the injection check, before the cache and the budget, so a refusal reserves nothing
        if architecture_id is not None:
            await _check_within(res, caller.team, architecture_id)
        if follow_up is not None:
            # the turn cap, then the conversation is held until the admission closes; a
            # follow-up has no cache: nothing is looked up, stored or served in an outage (§5.4)
            hold(adm, res, follow_up)
            use_cache = False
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


async def _give_back_the_probe(adm: Admission, res: Resources) -> None:
    """A request that took the probe and ended without `record` frees it; once, shielded."""
    token, adm.probe_token = adm.probe_token, None
    if token is None:
        return
    with anyio.CancelScope(shield=True):
        await circuit_of(res).release_probe(token)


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
    await _give_back_the_probe(adm, res)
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


def _stages(trace: RequestTrace) -> list[StageTime]:
    """Where the request's time went so far, by stage, and `total` up to now (patch 40.18).

    The trace's own `total` stage is written when the request closes, after the response is
    built; this one ends where the answer is ready, a few milliseconds earlier.
    """
    times = stage_times(trace.line["stages"])
    times["total"] = trace._offset_ms()
    return [StageTime(name=name, ms=ms) for name, ms in times.items()]


# the answer cache (spec §8) -------------------------------------------------------------------------
#
# A Redis error in the cache is logged and the request goes on without it: the limits fail closed,
# the cache fails open (an optimisation that is down costs money, not correctness).

CACHED_FIELDS = {"answer", "sources", "stop", "partial"}
LABEL = re.compile(r"S[1-9][0-9]*")  # a session label (src/agent/search_tool.py)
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
            files_hash=await asyncio.to_thread(
                team_files_hash, team, added=res.settings.added_registry
            ),
            seed_hash=res.teams.seed_hash(team),
            state_version=await state_version(res.redis, team),
        )
        # under FAULTS no hit is served here (step 36, ruling A): a run with a fault injected
        # tests the way to the model, so it must reach it; the fallback still reads the entry
        hit = None if res.settings.faults else await cache.get(key, now=time.time())
        # built here, inside the guard: an entry of another shape is a miss, not a 500
        cached = None if hit is None else _from_cache(adm, hit)
        labels, architectures = ({}, {}) if hit is None else _session_rows(hit.body)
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
    adm.cached_labels, adm.cached_architectures = labels, architectures


def _session_rows(body: dict) -> tuple[dict[str, str], dict[str, str]]:
    """An entry's labels and architecture reads; of another shape, a miss (raises TypeError)."""
    labels, architectures = body["labels"], body["architectures"]
    for rows in (labels, architectures):
        if not isinstance(rows, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in rows.items()
        ):
            raise TypeError("an entry's labels and architectures are maps of strings")
    if not all(LABEL.fullmatch(label) for label in labels):  # the store numbers them
        raise TypeError("an entry's labels are S<n>")
    return labels, architectures


async def _store(adm: Admission, response: AskResponse, run: AgentRun) -> None:
    # the run's labels and reads go with the answer, out of the response (format 2, §5.3)
    body = {
        **response.model_dump(include=CACHED_FIELDS),
        "labels": run.labels,
        "architectures": run.architectures,
    }
    try:
        await adm.cache.put(adm.cache_key, body, now=time.time())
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
        # the response's fields only: the labels and reads stay out of it (format 2)
        **{name: hit.body[name] for name in CACHED_FIELDS},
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
            # every answer leaves through here, so this is the one place that names its stages:
            # a cached answer gets those of the request that read it, never the stored run's
            "stages": _stages(adm.trace),
            "pending_approvals": [
                p.model_copy(update={"summary": unmask(p.summary)})
                for p in response.pending_approvals
            ],
        }
    )


# the fallback (spec §12) -----------------------------------------------------------------------------


def _only_waited(run: AgentRun) -> bool:
    """A run that stopped on its time limit, on a provider failure, with no model call completed.

    Its calls hung until `max_seconds` took them: the provider never answered (P9). The failure is
    the one the alert window counts (`provider_failure`: timeout, rate limit, overload,
    connection), so the circuit and the alert agree; a time limit with no provider failure behind
    it is not an outage.
    `state.steps` counts the calls that returned; with any, the run is a partial answer.
    """
    result = run.result
    return (
        result.stop == "max_seconds"
        and provider_failure(result) is not None
        and result.state.steps == 0
    )


async def _circuit_hears(circuit: Circuit, adm: Admission, run: AgentRun) -> None:
    """How the run's model calls ended: one count per call after its retries (§12).

    A run that stopped on the provider's failure is that failure only, also when calls before it
    returned: those calls happened before the outage, and their success would close a circuit that
    other requests opened meanwhile, or one this run was the probe of (step 36 review, I1). A run
    whose calls all returned is a success. A run that only waited for the model (P9) is a provider
    failure too, so `provider_failure` already covers it: P9 changed the response, not this count.
    """
    now = time.time()
    if provider_failure(run.result) is not None:
        await circuit.record(False, now=now)
        adm.probe_token = None  # the failure re-opened it and cleared the hold
    elif adm.trace.line["model_calls"]:
        await circuit.record(True, now=now)
        adm.probe_token = None  # the success closed it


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
            if adm.metrics is not None:  # an admission hit is always inside the TTL
                adm.metrics.cache_hit(adm.endpoint, stale=False)
            # a first turn may be a hit and still start a conversation (design §5.3)
            try:
                conversation_id = await seeded(adm, res)
            # not `as error`: Python unbinds that name after the block, and `error` below is
            # what `finally` closes the admission with
            except Exception as seed_error:  # noqa: BLE001 - the cache fails open (spec §8)
                # the free answer is still served, without a conversation; the line names
                # neither the question nor a token (design §5.1)
                log.warning(
                    "request %s: a cached first turn started no conversation: %s",
                    adm.trace.trace_id,
                    type(seed_error).__name__,
                )
                conversation_id = None
            return _unmasked(
                adm, adm.cached.model_copy(update={"conversation_id": conversation_id})
            )
        circuit = circuit_of(res)
        run: AgentRun | None = None
        state = await circuit.acquire(now=time.time())
        adm.probe_token = circuit.probe_token if state == "probe" else None
        if state != "open":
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
                    resume=await resumed(adm, res),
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
        elif run is not None and _only_waited(run):
            outage = True
        if outage:
            hit, stored = await _stored_answer(adm)
            choice = after_failure(run, hit if stored is not None else None)
            adm.trace.add_stage("fallback", 0, answer=choice, circuit_open=run is None)
            if adm.metrics is not None:
                adm.metrics.degraded_choice(choice)
            if choice == "unavailable":
                raise ApiError(
                    503,
                    "provider_unavailable",
                    "the model provider is not answering; try again shortly",
                    retry_after=res.settings.api.circuit_open_s,
                )
            if choice == "cached":
                if (
                    adm.metrics is not None
                ):  # `hit.stale`: past the TTL (AnswerCache.get)
                    adm.metrics.cache_hit(adm.endpoint, stale=hit.stale)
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
        # after a run only: a stored answer served in an outage (above) starts no conversation; a
        # run's partial answer that queued an approval (`degraded`) does (design §5.4)
        try:
            conversation_id = await bind(adm, res, run.session_id)
        # not `as error`, as at `seeded` above
        except Exception as bind_error:  # noqa: BLE001 - fails open, as `seeded` above
            # the paid answer is still served, without a conversation; the line names neither
            # the question nor a token (design §5.1)
            log.warning(
                "request %s: a first turn started no conversation: %s",
                adm.trace.trace_id,
                type(bind_error).__name__,
            )
            conversation_id = None
        if run.result.error:
            # the conversation's history keeps the answer as served, not the exception's text
            store_answer(adm, run.result.answer.replace(run.result.error, FAILED_CALL))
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
            conversation_id=conversation_id,
        )
        if (
            run.pending
        ):  # the team's state changed: its cached answers stop matching (§8)
            await _bump(adm, res)
        if not outage and adm.cache is not None and cacheable(run, res.settings):
            await _store(adm, response, run)
        return _unmasked(adm, response)
    except BaseException as caught:
        error = caught
        # a follow-up that ends without its answer leaves no turn in its conversation (step 41
        # review, M2)
        forget_turn(adm)
        raise
    finally:
        await release(adm, res, error)
        adm.close(error)
