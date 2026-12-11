"""The benchmark runner and its report (spec §13, Task 37.1). No model call, no service."""

import asyncio
import json
from pathlib import Path

import httpx

from evals.bench.report import percentile, read_traces, summary
from evals.bench.run import QUESTIONS, Row, load_questions, measure

RECORD_WORDS = ("record", "запиши")


def row(**fields) -> Row:
    base = {
        "question_id": "one01",
        "run": 1,
        "cold": False,
        "status": 200,
        "stop": "answer",
        "error": None,
        "ttft_ms": 100,
        "total_ms": 1000,
        "input_tokens": 1000,
        "output_tokens": 100,
        "cost_usd": 0.002,
        "cached": False,
        "trace_id": "t1",
        "waits_429": 0,
    }
    return Row(**{**base, **fields})


# the questions ------------------------------------------------------------------------------------


def test_there_are_at_least_20_questions_each_with_its_source():
    questions = load_questions(QUESTIONS)
    assert len(questions) >= 20
    assert len({q["question_id"] for q in questions}) == len(questions)
    testset = {
        json.loads(x)["id"]: json.loads(x)["question"]
        for x in Path("evals/testset.jsonl").read_text().splitlines()
    }
    tasks = {
        json.loads(x)["id"]: json.loads(x)["sessions"][0][0]["user"]
        for x in Path("evals/agent/tasks.jsonl").read_text().splitlines()
    }
    for q in questions:
        source = testset if q["source"] == "evals/testset.jsonl" else tasks
        assert q["source"] in ("evals/testset.jsonl", "evals/agent/tasks.jsonl")
        assert source[q["question_id"]] == q["question"]  # taken word for word
        assert not any(w in q["question"].lower() for w in RECORD_WORDS)


# the report ---------------------------------------------------------------------------------------


def test_percentile_is_nearest_rank():
    assert percentile([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], 0.99) == 10
    assert percentile([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], 0.5) == 5
    assert percentile([7], 0.99) == 7


def test_the_cold_row_is_reported_apart_and_not_in_the_percentiles():
    rows = [row(cold=True, ttft_ms=9000, total_ms=20000)] + [
        row(trace_id=f"t{i}", ttft_ms=100, total_ms=1000) for i in range(5)
    ]
    s = summary(rows, [])
    assert s["cold"] == {"ttft_ms": 9000, "total_ms": 20000}
    assert s["ttft_ms"]["p99"] == 100 and s["total_ms"]["p99"] == 1000
    assert s["ttft_ms"]["n"] == 5


def test_cost_per_1000_is_the_mean_cost_times_1000():
    rows = [row(cost_usd=0.001), row(cost_usd=0.003)]
    assert summary(rows, [])["cost_per_1000_usd"] == 2.0


def test_a_failed_row_is_counted_and_never_dropped():
    rows = [row(), row(status=503, stop=None, error="busy", ttft_ms=None)]
    s = summary(rows, [])
    assert s["failed"] == 1 and s["requests"] == 2
    assert s["total_ms"]["n"] == 1  # the percentiles are of the answered requests


def test_the_stages_and_the_local_seconds_come_from_the_traces():
    traces = [
        {
            "trace_id": "t1",
            "stages": [
                {"name": "model", "start_ms": 0, "ms": 800},
                {"name": "model", "start_ms": 900, "ms": 600},
                {
                    "name": "tool",
                    "start_ms": 800,
                    "ms": 100,
                    "embed_ms": 20,
                    "retrieve_ms": 10,
                    "rerank_ms": 60,
                },
                {"name": "total", "start_ms": 0, "ms": 1600},
            ],
        },
        {"trace_id": "other", "stages": [{"name": "model", "start_ms": 0, "ms": 1}]},
    ]
    s = summary([row(trace_id="t1")], traces)
    assert s["stages_ms_per_request"]["model"] == 1400  # both calls of the request
    assert s["stages_ms_per_request"]["tool"] == 100
    assert s["local_s_per_request"] == {"embed": 0.02, "rerank": 0.06}
    assert s["traced"] == 1  # a trace of another run is not read


def test_the_tokens_are_reported_by_kind():
    # input and output from the responses; the cache tokens from the traces (spec §3 has no
    # cache tokens in the response's usage)
    traces = [
        {
            "trace_id": "t1",
            "stages": [],
            "model_calls": [
                {"cache_read_tokens": 0, "cache_write_tokens": 200},
                {"cache_read_tokens": 500, "cache_write_tokens": 0},
            ],
        },
        {"trace_id": "t2", "stages": [], "model_calls": [{"cache_read_tokens": 300}]},
    ]
    rows = [row(trace_id="t1"), row(trace_id="t2", input_tokens=3000)]
    tokens = summary(rows, traces)["tokens_per_request"]
    assert tokens == {
        "input": 2000,
        "output": 100,
        "cache_read": 400,
        "cache_write": 100,
    }


# measure ------------------------------------------------------------------------------------------


def _sse(*events: tuple[str, dict]) -> list[bytes]:
    return [f"event: {e}\ndata: {json.dumps(d)}\n\n".encode() for e, d in events]


DONE = {
    "answer": "Use backups [S1].",
    "stop": "answer",
    "cached": False,
    "usage": {
        "input_tokens": 1200,
        "output_tokens": 80,
        "steps": 2,
    },
    "cost_usd": 0.0021,
    "trace_id": "abc",
}


async def test_measure_reads_ttft_from_the_first_token_event():
    async def body():
        yield _sse(("step", {"tool": "search_corpus"}))[0]
        await asyncio.sleep(0.1)  # before the first token
        yield _sse(("token", {"text": "Use "}))[0]
        await asyncio.sleep(0.1)
        yield _sse(("token", {"text": "backups."}))[0]
        yield _sse(("done", DONE))[0]

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/ask/stream"
        assert request.headers["X-API-Key"] == "k-bench"
        return httpx.Response(
            200, content=body(), headers={"content-type": "text/event-stream"}
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://bench"
    ) as client:
        r = await measure(
            client, "How?", "k-bench", question_id="one01", run=1, cold=True
        )
    assert 90 <= r.ttft_ms < r.total_ms and r.total_ms - r.ttft_ms >= 90
    assert (r.status, r.stop, r.error, r.cold, r.trace_id) == (
        200,
        "answer",
        None,
        True,
        "abc",
    )
    assert (r.input_tokens, r.output_tokens, r.cost_usd) == (1200, 80, 0.0021)


async def test_measure_waits_out_a_429_and_marks_the_row():
    calls = []
    waits = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(
                429,
                json={"error": {"code": "rate_limited", "message": "slow down"}},
                headers={"Retry-After": "2"},
            )
        return httpx.Response(200, content=b"".join(_sse(("done", DONE))))

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://bench"
    ) as client:
        r = await measure(client, "How?", "k", question_id="q", run=1, sleep=sleep)
    assert waits == [2] and len(calls) == 2
    assert r.waits_429 == 1 and r.status == 200 and r.stop == "answer"


async def test_an_error_event_is_a_failed_row():
    def handler(request: httpx.Request) -> httpx.Response:
        error = {"code": "provider_unavailable", "message": "x", "retry_after": 30}
        return httpx.Response(200, content=b"".join(_sse(("error", error))))

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://bench"
    ) as client:
        r = await measure(client, "How?", "k", question_id="q", run=1)
    assert (r.status, r.stop, r.error) == (200, None, "provider_unavailable")


async def test_a_refusal_before_the_stream_is_a_failed_row():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": {"code": "busy", "message": "x"}})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://bench"
    ) as client:
        r = await measure(client, "How?", "k", question_id="q", run=1)
    assert (r.status, r.error, r.ttft_ms) == (503, "busy", None)


# the review of step 37 ----------------------------------------------------------------------------


async def _one(handler, sleep=None):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://bench"
    ) as client:
        if sleep is None:
            return await measure(client, "How?", "k", question_id="q", run=1)
        return await measure(client, "How?", "k", question_id="q", run=1, sleep=sleep)


async def test_a_transport_error_is_a_failed_row_and_not_a_lost_run():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("the service went away", request=request)

    r = await _one(handler)
    assert (r.status, r.stop, r.error, r.ttft_ms) == (0, None, "ConnectError", None)


async def test_a_429_for_the_daily_budget_is_not_waited_out():
    waits = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    def handler(request: httpx.Request) -> httpx.Response:
        error = {"code": "budget_exhausted", "message": "x"}
        return httpx.Response(
            429, json={"error": error}, headers={"Retry-After": "50000"}
        )

    r = await _one(handler, sleep)
    assert waits == [] and (r.status, r.error, r.waits_429) == (
        429,
        "budget_exhausted",
        0,
    )


async def test_a_retry_after_that_is_no_number_waits_one_second_and_a_long_one_is_cut():
    waits = []
    calls = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        after = {1: "Wed, 21 Oct 2026 07:28:00 GMT", 2: "3600"}.get(len(calls))
        if after:
            error = {"code": "rate_limited", "message": "x"}
            return httpx.Response(
                429, json={"error": error}, headers={"Retry-After": after}
            )
        return httpx.Response(200, content=b"".join(_sse(("done", DONE))))

    r = await _one(handler, sleep)
    assert waits == [1, 60] and r.stop == "answer" and r.waits_429 == 2


async def test_a_refusal_whose_body_is_not_json_is_a_failed_row():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="<html>Bad gateway</html>")

    r = await _one(handler)
    assert (r.status, r.error) == (502, "http_502")


def test_each_stage_is_averaged_over_every_traced_request():
    # a cache hit has no model stage: it still counts in the mean, else model > total
    traces = [
        {
            "trace_id": "t1",
            "stages": [
                {"name": "model", "start_ms": 0, "ms": 1000},
                {"name": "total", "start_ms": 0, "ms": 1000},
            ],
        },
        {"trace_id": "t2", "stages": [{"name": "total", "start_ms": 0, "ms": 100}]},
    ]
    s = summary([row(trace_id="t1"), row(trace_id="t2")], traces)
    assert s["stages_ms_per_request"] == {"model": 500, "total": 550}


def test_a_blank_or_cut_trace_line_is_skipped(tmp_path):
    path = tmp_path / "api.jsonl"
    path.write_text(
        '{"trace_id": "t1", "stages": []}\n\n{"trace_id": "t2", "sta', encoding="utf-8"
    )
    assert [t["trace_id"] for t in read_traces(path, {"t1", "t2"})] == ["t1"]


def test_the_bench_report_reads_every_day(tmp_path):
    for name, tid in (
        ("api-2026-12-08.jsonl", "t1"),
        ("api-2026-12-09.jsonl", "t2"),
        ("api.jsonl", "t3"),  # a file written before the daily split
    ):
        (tmp_path / name).write_text(
            json.dumps({"trace_id": tid, "stages": []}) + "\n", encoding="utf-8"
        )
    found = read_traces(tmp_path / "api.jsonl", {"t1", "t2", "t3"})
    assert sorted(t["trace_id"] for t in found) == ["t1", "t2", "t3"]
