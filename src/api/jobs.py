"""Review jobs: a six-pillar review runs as a task of the event loop (spec §9, D30, ADR-0018).

- **The record** is `aaa:job:<id>` in Redis, JSON of `Job`, kept `job_ttl_s`. The ids of the jobs
  that are `queued` or `running` are in the set `aaa:jobs:active`.
- **At most `max_running` run at once**; the rest wait as `queued`. A job's run also takes a run
  slot of the service (`RunSlots`), as a question does.
- **A key holds at most `key_limit` jobs**, queued or running (its `max_jobs`, patch 40.4, S7c):
  the next one is refused 503 `busy` before its record is written, so one key cannot fill the
  queue. A job is given back when its task ends, however it ends (a done callback).
- **A restart** ends every task. At the next start `fail_interrupted` sets each record still
  `queued` or `running` to `failed` with the code `interrupted_by_restart`; the client sees it on
  its next poll and posts the review again. There is no worker process (D30): one process, no
  queue to operate, at the price of this restart rule.
- **The outcome** is the response of `/v1/ask`, or `{"code", "message"}`: the code of an
  `ApiError`, or `internal` for a bug, whose cause is in the log, never in the record.
- Writing a record may fail once the job is accepted (Redis went away): it is logged, the run goes
  on. A record that was never written is the route's to refuse (it abandons the admission).
- **`on_end`** is awaited when the task ends, however it ends: the route passes the admission's
  `abandon`, so a job cancelled before its run started (a shut-down while it was queued) still gives
  its budget reservation back and writes its trace line. After a run, it does nothing: `handle_ask`
  settled and closed the admission, and both are idempotent.
- **The last review** (patch 40.24): a job that ends `done` sets `aaa:review:<team>:<architecture
  id>` to its own id, in the same transaction as its record and kept as long, so `latest` finds the
  last finished review of an architecture of a team. A failed job leaves the pointer alone: the
  review before it is still the last one that has a result, also a partial one (stopped by a
  limit), which says `partial` itself.
- **The hash of the architecture** (review of patch 40.24, I1): the route passes the hash of the
  architecture as the registry held it when the review was posted, kept in the record, so a reader
  of the last review can tell that the architecture was changed since (`LastReview`).
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel
from redis.exceptions import RedisError

from src.api.auth import Caller
from src.api.errors import ApiError
from src.api.limits import PREFIX
from src.api.schemas import AskResponse

log = logging.getLogger("src.api")

# the HW 3 wording of a six-pillar review (evals/agent/tasks.jsonl, t01)
REVIEW_QUESTION = "Review {architecture_id}."
ACTIVE = f"{PREFIX}jobs:active"
INTERRUPTED = {
    "code": "interrupted_by_restart",
    "message": "the service restarted while the review ran; post the review again",
}
INTERNAL = {
    "code": "internal",
    "message": "an unexpected error; the trace id names it in the service log",
}

# a review runs for a minute or more; a client asks again after this
BUSY_RETRY_S = 30

Status = Literal["queued", "running", "done", "failed"]


class Job(BaseModel):
    id: str
    key_name: str
    team: str
    architecture_id: str
    status: Status
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    result: AskResponse | None = None
    error: dict | None = None
    trace_id: str | None = None
    # the architecture as the review was posted for it; None when the registry gave no answer
    # then, and in a record stored before the field (review of patch 40.24)
    architecture_hash: str | None = None


class LastReview(Job):
    """`GET /v1/architectures/{id}/review`: the job, and whether its architecture changed since.

    True: the registry holds another version now, or none; False: the same; None: cannot tell (no
    hash was kept with the review, or the registry gives no answer now).
    """

    architecture_changed: bool | None = None


def _key(job_id: str) -> str:
    return f"{PREFIX}job:{job_id}"


def _latest_key(team: str, architecture_id: str) -> str:
    return f"{PREFIX}review:{team}:{architecture_id}"


def _now() -> datetime:
    return datetime.now(UTC)


class Jobs:
    def __init__(self, redis: Any, *, ttl_s: int, max_running: int):
        self.redis = redis
        self.ttl_s = ttl_s
        self._semaphore = asyncio.Semaphore(max_running)
        self._tasks: set[asyncio.Task] = set()
        self.queued = 0
        self.running = 0
        self.held: dict[str, int] = {}  # key name -> its jobs queued or running

    def _give_back(self, key_name: str) -> None:
        left = self.held[key_name] - 1
        if left:
            self.held[key_name] = left
        else:
            del self.held[key_name]

    async def _save(self, job: Job) -> None:
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.set(_key(job.id), job.model_dump_json(), ex=self.ttl_s)
            if job.status in ("queued", "running"):
                pipe.sadd(ACTIVE, job.id)
            else:
                pipe.srem(ACTIVE, job.id)
            if (
                job.status == "done"
            ):  # the last review of its architecture (patch 40.24)
                pipe.set(
                    _latest_key(job.team, job.architecture_id), job.id, ex=self.ttl_s
                )
            await pipe.execute()

    async def _save_quietly(self, job: Job) -> None:
        try:
            await self._save(job)
        except RedisError as error:
            log.warning(
                "job %s: its record was not written (%s): %s", job.id, job.status, error
            )

    async def submit(
        self,
        caller: Caller,
        architecture_id: str,
        run: Callable[[], Awaitable[AskResponse]],
        *,
        job_id: str,
        trace_id: str | None = None,
        on_end: Callable[[BaseException | None], Awaitable[None]] | None = None,
        key_limit: int | None = None,
        architecture_hash: str | None = None,
    ) -> Job:
        """Writes the record (`queued`) and starts the task; a Redis error here is raised.

        `key_limit`: the jobs the caller's key may hold (None: no bound, for tests of the queue).
        """
        held = self.held.get(caller.name, 0)
        if key_limit is not None and held >= key_limit:
            raise ApiError(
                503,
                "busy",
                f"this key already has {key_limit} reviews queued or running; "
                "try again when one ends",
                retry_after=BUSY_RETRY_S,
            )
        self.held[caller.name] = (
            held + 1
        )  # counted before the first await: no race in one loop
        job = Job(
            id=job_id,
            key_name=caller.name,
            team=caller.team,
            architecture_id=architecture_id,
            status="queued",
            created_at=_now(),
            trace_id=trace_id,
            architecture_hash=architecture_hash,
        )
        try:
            await self._save(job)
        except BaseException:
            self._give_back(caller.name)
            raise
        self.queued += (
            1  # counted now: the task may not have started when the caller looks
        )
        task = asyncio.create_task(self._ended(job, run, on_end))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        # a callback, not a `finally` in the task: a task cancelled before its first step never
        # enters its body, and its key would hold the job for the life of the process
        task.add_done_callback(lambda _task: self._give_back(caller.name))
        return job

    async def _ended(
        self,
        job: Job,
        run: Callable[[], Awaitable[AskResponse]],
        on_end: Callable[[BaseException | None], Awaitable[None]] | None,
    ) -> None:
        error: BaseException | None = None
        try:
            await self._run(job, run)
        except BaseException as caught:  # a cancel: shut-down
            error = caught
            raise
        finally:
            if on_end is not None:
                await on_end(error)

    async def _run(self, job: Job, run: Callable[[], Awaitable[AskResponse]]) -> None:
        try:
            await self._semaphore.acquire()
        finally:
            self.queued -= 1
        self.running += 1
        try:
            job.status, job.started_at = "running", _now()
            await self._save_quietly(job)
            try:
                job.result = await run()
                job.status = "done"
            except ApiError as error:
                job.status, job.error = (
                    "failed",
                    {"code": error.code, "message": error.message},
                )
            except Exception:
                log.exception("job %s failed", job.id)
                job.status, job.error = "failed", dict(INTERNAL)
            job.finished_at = _now()
            await self._save_quietly(job)
        finally:
            self.running -= 1
            self._semaphore.release()

    async def get(self, job_id: str, team: str) -> Job | None:
        """The job, or None when there is none or it is another team's (the route's 404)."""
        raw = await self.redis.get(_key(job_id))
        if raw is None:
            return None
        try:
            job = Job.model_validate_json(raw)
        except (
            ValueError
        ):  # a record of another shape: as `fail_interrupted`, unreadable
            # the error is not logged: pydantic repeats the stored value, which may hold user text
            log.warning(
                "job %s: its record is unreadable, answered as not found", job_id
            )
            return None
        return job if job.team == team else None

    async def latest(self, team: str, architecture_id: str) -> Job | None:
        """The team's last `done` review of the architecture, or None (none kept, or unreadable)."""
        raw = await self.redis.get(_latest_key(team, architecture_id))
        if raw is None:
            return None
        job = await self.get(raw.decode() if isinstance(raw, bytes) else raw, team)
        if (
            job is None
            or job.status != "done"
            or job.architecture_id != architecture_id
        ):
            return None
        return job

    async def fail_interrupted(self) -> int:
        """At start-up: every job left `queued` or `running` by the last process is `failed`."""
        failed = 0
        try:
            for raw_id in await self.redis.smembers(ACTIVE):
                job_id = raw_id.decode() if isinstance(raw_id, bytes) else raw_id
                raw = await self.redis.get(_key(job_id))
                try:
                    job = None if raw is None else Job.model_validate_json(raw)
                except ValueError:  # a record of another shape: no reason to stop
                    # the error is not logged: pydantic repeats the stored value (user text)
                    log.warning("job %s: its record is unreadable, dropped", job_id)
                    job = None
                if job is not None and job.status in ("queued", "running"):
                    job.status, job.error = "failed", dict(INTERRUPTED)
                    job.finished_at = _now()
                    await self._save(job)
                    failed += 1
                    continue
                # expired, already ended, or unreadable
                await self.redis.srem(ACTIVE, job_id)
        except RedisError as error:
            log.warning(
                "the jobs interrupted by the restart were not marked: %s", error
            )
        if failed:
            log.info("%d job(s) interrupted by the restart marked failed", failed)
        return failed

    async def close(self) -> None:
        """Cancels the running tasks and waits for them: their records stay for the next start."""
        # one step for every task first: a task cancelled before its first step never enters its
        # `try`, and its `on_end` (the reservation's give-back) would not run
        await asyncio.sleep(0)
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
