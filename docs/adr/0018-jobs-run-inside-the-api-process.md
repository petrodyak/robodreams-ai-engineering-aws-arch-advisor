---
status: accepted
date: 2026-12-05
---

# Background jobs run inside the API process

A six-pillar review takes up to four minutes, too long for one HTTP request, so the service accepts
it as a job and the client polls for the result. The HW 4 brief grades "a background job with a
status" and asks what happens to a job when the process restarts. Petro decided to run jobs inside
the API process for the case (spec D30, 05.12).

## Decision

- `POST /v1/reviews` writes a job record to Redis (`queued`), starts the review as a task of the
  application's event loop and returns 202 with the job id. The record holds the status, the times,
  the result or the error, and the trace id, and expires after a day.
- At most a configured number of jobs run at once; the rest wait as `queued`.
- A job dies with the process. At start-up every record still `queued` or `running` is set to
  `failed` with the code `interrupted_by_restart`; the client sees it on its next poll and posts the
  review again.
- A job is visible only to keys of the team that created it.

## Considered options

- **A queue with a separate worker process** (arq on Redis) — a job survives a restart of the API.
  But a job may then run twice, so every job needs idempotency; the search index is loaded in two
  processes; and there is one more service to run, test and explain (estimate: 2–3 hours). On the
  list of improvements after the pitch.
- **Keep the HTTP request open for four minutes** — no job at all, but any proxy or client timeout
  cuts it, and the brief asks for a job.

## Consequences

- A job lost in a restart costs one repeated request: at most $0.05 and four minutes. Repeating is
  safe, because a review writes nothing by itself: findings go through approvals (ADR-0016) with
  the HW 3 idempotency key.
- The loss is visible, not silent: the status says why, and a test covers the path.
- Jobs share the process's CPU and its concurrency bound with ordinary requests; under load a long
  review and a short question compete. A worker would separate them.
- The job runner is one module with one entry point, so moving it behind a queue later changes where
  the task starts, not what it does.

## Measured (step 33, 06.12)

- The restart path is covered by a test: a record left `running` in Redis is `failed` with
  `interrupted_by_restart` after the next start, and leaves the set of active jobs.
- A job takes one of the service's run slots, as a question does. With all `max_concurrent_runs`
  slots held longer than `run_wait_s` (5 s), a job ends `failed` with `busy` instead of waiting:
  the competition named above, made visible. The benchmark of step 37 shows how often it happens.
