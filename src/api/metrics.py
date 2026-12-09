"""Metrics by the four golden signals, in the Prometheus text format (spec §11 "Metrics").

The counters live in the process (one `CollectorRegistry` per `Metrics`, so a test makes a fresh
one) and `GET /metrics` renders them. What moves them:

- `observe` reads the trace line of a request when the request ends (`Admission.close`), so every
  number comes from the record the trace keeps: latency (the `total` stage, the time to the first
  token, each stage), traffic (requests by endpoint and status, tokens, dollars), errors (answers
  by stop reason, "the corpus has nothing" answers, guardrail blocks, internal errors) and the
  rejections of saturation (rate limit, budget, no free run slot).
- `http` counts every HTTP response by the route's template, method and status, and times it
  (patch 40.6): the outermost middleware calls it, so a job poll, a refusal of the key, a 404 and
  `/metrics` itself are in it too. The `aaa_requests` series above stay the admissions' own.
- `cache_hit` and `degraded_choice` are called by `handle_ask` (patch 40.6): a cached answer served
  (at the admission, or by the outage fallback, `stale` when past its TTL) and each decision of
  the fallback (partial, cached, unavailable). They are not in the trace line, so they are called
  where the request is answered.
- `model_error` counts a provider failure by kind (429, 5xx, timeout); the alert's `ProviderHealth`
  calls it, once per model call after its retries (step 35.3).
- `set_gauges` is called by `GET /metrics` before it renders: runs in progress and waiting, jobs,
  the circuit (step 36), the share of each key's daily budget used today.

No label holds a key, a question or a trace id: the labels are the endpoint's path, the status,
the stage, the stop reason, the rule family, the error code and kind, and the key's name. The
`route` of the HTTP series is the template (`/v1/jobs/{job_id}`) or `unmatched`, never the raw path.
"""

import anthropic
from prometheus_client import (
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    disable_created_metrics,
    generate_latest,
)

# the `_created` series double every counter and say nothing the scraper does not know
disable_created_metrics()

# what a request may be refused with when the service is full (saturation, spec §11)
REJECTIONS = {"rate_limited", "budget_exhausted", "busy"}
# seconds: a cache hit is milliseconds, a review is minutes
REQUEST_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 20, 30, 60, 120, 300)
STAGE_BUCKETS = (0.001, 0.005, 0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30)


def error_kind(error: BaseException) -> str:
    """A provider failure as the metrics name it: "429", "5xx", "timeout" or "other"."""
    if isinstance(error, anthropic.APITimeoutError | TimeoutError):
        return "timeout"
    if isinstance(error, anthropic.APIStatusError):
        if error.status_code == 429:
            return "429"
        if error.status_code >= 500:
            return "5xx"
    return "other"


def _ttft_s(line: dict) -> float | None:
    """From the admission to the first piece of answer text; None when no text was streamed."""
    for stage in line.get("stages", []):
        if stage["name"] == "model" and stage.get("ttft_ms") is not None:
            return (stage["start_ms"] + stage["ttft_ms"]) / 1000
    return None


class Metrics:
    def __init__(self) -> None:
        r = self.registry = CollectorRegistry()
        # latency
        self.request_seconds = Histogram(
            "aaa_request_seconds",
            "Request duration, from the admission to the end",
            ["endpoint"],
            buckets=REQUEST_BUCKETS,
            registry=r,
        )
        self.ttft_seconds = Histogram(
            "aaa_ttft_seconds",
            "Time to the first token of the answer",
            ["endpoint"],
            buckets=REQUEST_BUCKETS,
            registry=r,
        )
        self.stage_seconds = Histogram(
            "aaa_stage_seconds",
            "Duration of a stage of a request",
            ["stage"],
            buckets=STAGE_BUCKETS,
            registry=r,
        )
        self.http_seconds = Histogram(
            "aaa_http_request_seconds",
            "HTTP request duration by route template, every route",
            ["route"],
            buckets=REQUEST_BUCKETS,
            registry=r,
        )
        # traffic
        self.http_requests = Counter(
            "aaa_http_requests",
            "HTTP responses by route template, method and status, every route",
            ["route", "method", "status"],
            registry=r,
        )
        self.requests = Counter(
            "aaa_requests",
            "Requests by endpoint and status",
            ["endpoint", "status"],
            registry=r,
        )
        self.tokens = Counter(
            "aaa_tokens", "Model tokens, in and out", ["direction"], registry=r
        )
        self.cost_usd = Counter(
            "aaa_cost_usd", "Dollars spent on the model", registry=r
        )
        # errors
        self.provider_errors = Counter(
            "aaa_provider_errors",
            "Model calls that failed after their retries, by kind",
            ["kind"],
            registry=r,
        )
        self.model_attempts = Counter(
            "aaa_model_attempts",
            "Attempts of the model calls, retries included",
            registry=r,
        )
        self.guardrail_blocks = Counter(
            "aaa_guardrail_blocks",
            "Questions blocked by the input check, by rule family",
            ["family"],
            registry=r,
        )
        self.answers = Counter(
            "aaa_answers", "Answers by stop reason", ["stop"], registry=r
        )
        self.not_found_answers = Counter(
            "aaa_not_found_answers",
            "Answers after searches that found nothing relevant",
            registry=r,
        )
        self.internal_errors = Counter(
            "aaa_internal_errors", "Requests that ended in a bug (500)", registry=r
        )
        # the cache and the degraded mode (patch 40.6): how often the stored answer saved a request
        self.cache_hits = Counter(
            "aaa_cache_hits",
            "Answers served from the cache: fresh (inside its TTL) or stale (past it, in an outage)",
            ["endpoint", "kind"],
            registry=r,
        )
        self.degraded = Counter(
            "aaa_degraded",
            "Outage decisions of the fallback, by choice: partial, cached, unavailable",
            ["choice"],
            registry=r,
        )
        # saturation
        self.rejections = Counter(
            "aaa_rejections",
            "Requests refused by a limit: rate, budget, run slots",
            ["code"],
            registry=r,
        )
        self.budget_used = Gauge(
            "aaa_budget_used_share",
            "Share of the key's daily budget used today",
            ["key"],
            registry=r,
        )
        self.runs = Gauge(
            "aaa_runs", "Agent runs in progress and waiting", ["state"], registry=r
        )
        self.jobs = Gauge(
            "aaa_jobs", "Review jobs queued and running", ["state"], registry=r
        )
        self.circuit_open = Gauge(
            "aaa_circuit_open", "1 while the circuit to the model is open", registry=r
        )
        # every labelled family shows its type from the start, also before its first sample
        for state in ("running", "waiting"):
            self.runs.labels(state)
        for state in ("queued", "running"):
            self.jobs.labels(state)

    def render(self) -> bytes:
        return generate_latest(self.registry)

    def observe(
        self,
        trace_line: dict,
        *,
        endpoint: str,
        status: int,
        ttft_s: float | None = None,
        found_nothing: bool = False,
    ) -> None:
        """A request that ended: everything its trace line says."""
        stages = trace_line.get("stages", [])
        self.requests.labels(endpoint, str(status)).inc()
        totals = [s["ms"] for s in stages if s["name"] == "total"]
        if totals:
            self.request_seconds.labels(endpoint).observe(totals[-1] / 1000)
        ttft_s = _ttft_s(trace_line) if ttft_s is None else ttft_s
        if ttft_s is not None:
            self.ttft_seconds.labels(endpoint).observe(ttft_s)
        for stage in stages:
            self.stage_seconds.labels(stage["name"]).observe(stage["ms"] / 1000)
            if stage["name"] == "guard_input" and stage.get("blocked"):
                self.guardrail_block(stage.get("family") or "unknown")
        calls = trace_line.get("model_calls", [])
        self.tokens.labels("in").inc(sum(c["input_tokens"] for c in calls))
        self.tokens.labels("out").inc(sum(c["output_tokens"] for c in calls))
        self.cost_usd.inc(sum(c["usd"] for c in calls))
        self.model_attempts.inc(sum(c.get("attempts") or 1 for c in calls))
        stop = trace_line.get("stop")
        if status == 200 and stop is not None:
            self.answers.labels(stop).inc()
            if found_nothing:
                self.not_found_answers.inc()
        elif stop in REJECTIONS:
            self.rejection(stop)
        if status == 500:
            self.internal_error()

    def http(self, route: str, method: str, status: int, seconds: float) -> None:
        """One HTTP response, whatever route answered it (the outermost middleware)."""
        self.http_requests.labels(route, method, str(status)).inc()
        self.http_seconds.labels(route).observe(seconds)

    def model_error(self, error: BaseException) -> None:
        self.provider_errors.labels(error_kind(error)).inc()

    def rejection(self, code: str) -> None:
        self.rejections.labels(code).inc()

    def cache_hit(self, endpoint: str, *, stale: bool) -> None:
        """A cached answer served to the client (not a lookup that found nothing)."""
        self.cache_hits.labels(endpoint, "stale" if stale else "fresh").inc()

    def degraded_choice(self, choice: str) -> None:
        """The fallback decided what an outage answers with (`failover.Choice`)."""
        self.degraded.labels(choice).inc()

    def guardrail_block(self, family: str) -> None:
        self.guardrail_blocks.labels(family).inc()

    def internal_error(self) -> None:
        self.internal_errors.inc()

    def set_gauges(
        self,
        *,
        running: int,
        waiting: int,
        jobs_queued: int,
        jobs_running: int,
        circuit_open: bool,
        budget_shares: dict[str, float],
    ) -> None:
        self.runs.labels("running").set(running)
        self.runs.labels("waiting").set(waiting)
        self.jobs.labels("queued").set(jobs_queued)
        self.jobs.labels("running").set(jobs_running)
        self.circuit_open.set(1 if circuit_open else 0)
        for key, share in budget_shares.items():
            self.budget_used.labels(key).set(share)
