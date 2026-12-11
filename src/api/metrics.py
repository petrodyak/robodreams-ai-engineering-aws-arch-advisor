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
- `summary` (patch 40.18) is the same counters as sums, means and shares, for `GET /v1/stats` and
  the page: it reads this registry and keeps no number of its own, so the page and a scraper
  cannot disagree. `stage_times` is one request's stages by name, for its response.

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

from src.api.limits import TOTAL
from src.api.middleware import REFUSALS_ON_PURPOSE

# the `_created` series double every counter and say nothing the scraper does not know
disable_created_metrics()

# what a request may be refused with when the service is full (saturation, spec §11)
REJECTIONS = {"rate_limited", "budget_exhausted", "busy"}
# seconds: a cache hit is milliseconds, a review is minutes
REQUEST_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 20, 30, 60, 120, 300)
STAGE_BUCKETS = (0.001, 0.005, 0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30)
# the parts of a `search_corpus` call: its `tool` stage names each as `<part>_ms` (spec §11)
SEARCH_PARTS = ("embed", "retrieve", "rerank")
REVIEWS = (
    "/v1/reviews"  # the endpoint without a cache: a review is never a hit (spec §8)
)


def stage_times(stages: list[dict]) -> dict[str, int]:
    """Milliseconds of one request by stage name, summed over its calls (patch 40.18).

    A `search_corpus` call is counted by its parts (`embed`, `retrieve`, `rerank`); `tool` keeps
    the rest of every tool call: the tools of the MCP server, and what a search does around its
    three parts. `total` is left out: the trace writes it when the request closes, after the
    response is built, so the caller adds the time it knows. The sum of the stages is less than
    the total: the wait for a run slot and the agent's own work between calls are no stage.
    """
    times: dict[str, int] = {}
    for stage in stages:
        name = stage["name"]
        if name == "total" or "ms" not in stage:  # no "ms": a stage still running
            continue
        ms = stage["ms"]
        if name == "tool":
            for part in SEARCH_PARTS:
                part_ms = stage.get(f"{part}_ms")
                if part_ms is not None:
                    times[part] = times.get(part, 0) + part_ms
                    ms -= part_ms
        times[name] = times.get(name, 0) + max(ms, 0)
    return times


class _Samples:
    """The samples of a registry, read once: sums over the series that a set of labels selects."""

    def __init__(self, registry: CollectorRegistry) -> None:
        self._all = [s for family in registry.collect() for s in family.samples]

    def total(self, name: str, **labels: str) -> float:
        return sum(
            s.value
            for s in self._all
            if s.name == name and labels.items() <= s.labels.items()
        )

    def by(self, name: str, label: str, **labels: str) -> dict[str, float]:
        """The sum of `name` for each value of `label`."""
        sums: dict[str, float] = {}
        for s in self._all:
            if s.name == name and labels.items() <= s.labels.items():
                sums[s.labels[label]] = sums.get(s.labels[label], 0.0) + s.value
        return sums

    def one(self, name: str, **labels: str) -> float | None:
        """A gauge's value; None when it was never set since the process started.

        A gauge keeps its last value: the budget share of a key whose read failed after a good
        one is the share of that read, not None.
        """
        found = [
            s.value
            for s in self._all
            if s.name == name and labels.items() <= s.labels.items()
        ]
        return found[0] if found else None

    def mean(self, histogram: str, **labels: str) -> float | None:
        """The mean of a histogram's observations, in its unit; None before the first."""
        count = self.total(f"{histogram}_count", **labels)
        if not count:
            return None
        return round(self.total(f"{histogram}_sum", **labels) / count, 3)

    def bound(self, histogram: str, q: float) -> dict | None:
        """The upper bound of the bucket the q-quantile falls in, over every label of the family.

        A histogram keeps counts by bucket, not values, so a quantile is known only as "at most
        this bound": `{"s": bound, "over": False}`. Past the last bucket it is `{"s": the last
        bound, "over": True}` ("more than"). None before the first observation.
        """
        buckets = {
            float(le): count
            for le, count in self.by(f"{histogram}_bucket", "le").items()
        }
        total = buckets.pop(float("inf"), 0.0)
        if not total or not buckets:
            return None
        for le in sorted(buckets):  # a bucket's count is cumulative
            if buckets[le] >= q * total:
                return {"s": le, "over": False}
        return {"s": max(buckets), "over": True}


def _ints(sums: dict[str, float]) -> dict[str, int]:
    return {name: round(value) for name, value in sorted(sums.items())}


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
        # patch 40.18: what the service alert calls a failure (`service_failure` of the
        # middleware), counted per request: a 500, or a 503 that is no refusal on purpose
        self.failed_requests = Counter(
            "aaa_failed_requests",
            "Requests that failed: a 500, or a 503 other than busy and provider_unavailable",
            registry=r,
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
            if stage["name"] == "tool":
                # a search also by its parts (patch 40.18): the reranker is the slow one, and
                # the whole call hid it. The call itself stays in the `tool` series
                for part in SEARCH_PARTS:
                    if stage.get(f"{part}_ms") is not None:
                        self.stage_seconds.labels(part).observe(
                            stage[f"{part}_ms"] / 1000
                        )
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
        # A refusal's stop is its error code (`Admission.close`). `not_ready` here is never the
        # index loading (the `/v1` router refuses that before an admission): it is Redis down
        # inside the admission, which the service alert counts as well
        if status == 500 or (status == 503 and stop not in REFUSALS_ON_PURPOSE):
            self.failed_requests.inc()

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

    def summary(self, *, key: str) -> dict:
        """The counters since the process started, as `GET /v1/stats` returns them (patch 40.18).

        Every number is read from the registry that `/metrics` renders. The counters are the
        whole service's, every key together; `key` picks the one number that is a key's own, the
        share of its daily budget. The gauges are as fresh as the last `set_gauges`: the route
        calls it first. A request is one that was admitted or refused by its rate (`aaa_requests`:
        a question or a review); a job poll, a list or `/metrics` is none.
        """
        read = _Samples(self.registry)
        by_status = read.by("aaa_requests_total", "status")
        requests = sum(by_status.values())
        answered = by_status.get("200", 0.0)
        # questions only: a review never reads the cache, so it cannot be a hit
        asked = answered - read.total(
            "aaa_requests_total", status="200", endpoint=REVIEWS
        )
        spend = read.total("aaa_cost_usd_total")
        model_calls = read.total("aaa_stage_seconds_count", stage="model")
        return {
            "efficiency": {
                "spend_usd": round(spend, 6),
                "avg_cost_usd": round(spend / answered, 6) if answered else None,
                "cache_hit_rate": (
                    round(read.total("aaa_cache_hits_total") / asked, 4)
                    if asked
                    else None
                ),
                "tokens_in": round(read.total("aaa_tokens_total", direction="in")),
                "tokens_out": round(read.total("aaa_tokens_total", direction="out")),
            },
            "speed": {
                "p50": read.bound("aaa_request_seconds", 0.5),
                "p95": read.bound("aaa_request_seconds", 0.95),
                "avg_ttft_s": read.mean("aaa_ttft_seconds"),
                "avg_model_s": read.mean("aaa_stage_seconds", stage="model"),
                **{
                    f"avg_{part}_s": read.mean("aaa_stage_seconds", stage=part)
                    for part in SEARCH_PARTS
                },
            },
            "reliability": {
                "requests": round(requests),
                "answered": round(answered),
                # as the service alert counts them: load shedding and an outage are not in it
                "server_failures": round(read.total("aaa_failed_requests_total")),
                "provider_errors": round(read.total("aaa_provider_errors_total")),
                # attempts past the first of a call that returned: a retry that worked is no
                # provider error. A call that failed for good is in no trace line's model calls,
                # so its retries are not here
                "model_retries": round(
                    max(read.total("aaa_model_attempts_total") - model_calls, 0)
                ),
                "degraded": _ints(read.by("aaa_degraded_total", "choice")),
                "circuit": "open" if read.one("aaa_circuit_open") else "closed",
                "stops": _ints(read.by("aaa_answers_total", "stop")),
                "not_found": round(read.total("aaa_not_found_answers_total")),
            },
            "limits": {
                "guardrail_blocks": round(read.total("aaa_guardrail_blocks_total")),
                "rejections": _ints(read.by("aaa_rejections_total", "code")),
                "budget_used_share": read.one("aaa_budget_used_share", key=key),
                "budget_used_share_total": read.one("aaa_budget_used_share", key=TOTAL),
                "runs_running": round(read.total("aaa_runs", state="running")),
                "runs_waiting": round(read.total("aaa_runs", state="waiting")),
                "jobs_queued": round(read.total("aaa_jobs", state="queued")),
                "jobs_running": round(read.total("aaa_jobs", state="running")),
            },
        }
