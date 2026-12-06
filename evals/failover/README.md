# The recorded provider outage (spec §12, Task 36.2)

One run of the service through a provider outage, on 06.12.2026: the fallback, the circuit breaker
and the alert, live. Cost: $0.0015 (one live answer); everything after it is free, because
`FAULTS=503:model` raises the SDK's HTTP 503 on every attempt before the provider is reached.

## How it was run

1. The service as `make serve` starts it, on port 8036 (`uv run uvicorn src.api.main:create_app
   --factory --port 8036`; `make serve` uses 8000), with one throwaway key, `rec`, of the team `payments`, set through the environment
   (`API_KEYS=rec:<key>:payments`, `DEMO_KEY_NAME=`): the environment wins over `.env`. A
   `payments` key, not the demo one: a restart rebuilds the demo team's sandbox and raises its
   state version, so the demo key's cached answers do not survive it.
2. One live question, "How should I back up an Amazon DynamoDB table for disaster recovery?":
   answered (`stop: "answer"`, $0.0015) and written to the cache.
3. A restart with `FAULTS=503:model` in the environment (what `make serve FAULTS=503:model`
   passes through); then the same question once
   and twelve new questions, one every ten seconds; then a wait for the alert's evaluation.

## What happened

| Time (UTC) | Request | Response | Why |
|---|---|---|---|
| 20:29:49 | the same question | 200, `cached: true`, `degraded: true`, `cached_age_s: 17`, `cost_usd: 0.0` | the model call failed after its three attempts (3.3 s with the backoff); the cache held the answer. With `FAULTS` set the admission serves no hit, so the request reaches the failure first |
| 20:29:52, 20:30:05 | new questions 1–2 | 503 `provider_unavailable`, `Retry-After: 30` | the model failed and nothing was cached; the third failed call in a row opens the circuit |
| 20:30:15, 20:30:26 | 3–4 | 503 in 2 ms | the circuit is open: no model call |
| 20:30:39 | 5 | 503 in 3 s | 30 s later one probe is let through; it fails, the circuit opens again |
| 20:30:49 – 20:31:57 | 6–12 | 503: a probe every ≈ 30 s (3 s), the rest in 2 ms | the same cycle |
| 20:31:14 | — | the alert `provider_failure_rate`, `firing`: 5 calls, all failed | the fifth failed model call in five minutes (more than 20 % of at least five calls); the probes are what reach five while the circuit is open |

At the end `/metrics` showed `aaa_circuit_open 1` and `aaa_provider_errors_total{kind="5xx"} 6`.

## The files

- `2026-12-06-503-model.log`: the service's standard output of step 3: uvicorn's lines, one JSON
  line per request (`api.request`: trace id, key name, endpoint, status, duration, cost, stop) and
  the alert's line (`api.alert`, error level). Key names only; the questions are not logged. The
  degraded request's line says `status: 200`, `stop: "error"`: the stop is the run's, and the
  trace's `fallback` stage (`answer: "cached"`) says what the client got.
- `2026-12-06-alerts.jsonl`: `var/alerts.jsonl` of the run, the one `firing` line.

## What is not in it

- **No `resolved` line.** The failure window lives in the process: a restart without the fault
  starts with an empty window and no alert to resolve. Resolving is shown by the fake-clock test
  `test_it_resolves_once_when_the_window_moves_on` (`tests/test_api_alerts.py`). An idle service
  also resolves the alert after five minutes, because the window is then empty, not because the
  provider is back.
- **No partial answer with an approval.** It needs a run that queued an approval before its model
  failed, which a fault on every model call cannot produce; it is shown by
  `test_after_an_approval_was_queued_the_answer_is_200_partial_with_it`
  (`tests/test_api_failover.py`).
