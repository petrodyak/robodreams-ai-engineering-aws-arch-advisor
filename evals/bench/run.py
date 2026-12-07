"""The benchmark: a client of a running service, over HTTP (spec §13, Task 37.1).

It calls no model itself. Each question goes through `POST /v1/ask/stream`, so the time to first
token is the real one: `ttft_ms` is measured to the first `token` event, `total_ms` to `done` (or
to the `error` event, or to a refusal before the stream). A 429 `rate_limited` is waited out
(`Retry-After`, a number of seconds, at most a minute) and sent again, and the row says how many
times; `total_ms` is of the last try. Any other 429 (`budget_exhausted` waits until midnight) is
a failed row. A row is written for every request, a failed one too, a lost connection included;
the report counts the failures, it never drops them. The response's `usage` has the input
and output tokens only (spec §3); the provider's cache tokens are in the trace (`report.py`).

The first request of the run is marked `cold`: start the service just before (`make serve` with
`CACHE=off`), so that it is the first request after a start. `--concurrency N` keeps N requests
in flight; the default is one at a time.

    BENCH_KEY=… uv run python -m evals.bench.run --label baseline
"""

import argparse
import asyncio
import csv
import json
import os
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path

import httpx
from pydantic import BaseModel

QUESTIONS = Path("evals/bench/questions.jsonl")
RESULTS = Path("evals/bench/results")
BASE_URL = "http://127.0.0.1:8000"
PASSES = 3
TIMEOUT_S = (
    180  # longer than the service's own limit of a question (ask_max_seconds: 90)
)
MAX_429_WAITS = 5
MAX_WAIT_S = 60


class Row(BaseModel):
    question_id: str
    run: int
    cold: bool
    status: int
    stop: str | None  # the `stop` of `done`; None when the request failed
    error: str | None  # the code of a refusal or of an `error` event
    ttft_ms: int | None  # None when no token came (a cache hit, a failure)
    total_ms: int
    input_tokens: int
    output_tokens: int
    cost_usd: float
    cached: bool
    trace_id: str
    waits_429: int  # how many times a 429 was waited out before this result


def load_questions(path: Path = QUESTIONS) -> list[dict]:
    return [json.loads(line) for line in path.open(encoding="utf-8") if line.strip()]


def _ms(since: float) -> int:
    return round((time.perf_counter() - since) * 1000)


async def measure(
    client: httpx.AsyncClient,
    question: str,
    key: str,
    *,
    question_id: str,
    run: int,
    cold: bool = False,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> Row:
    waits = 0
    while True:
        started = time.perf_counter()
        try:
            got = await _once(
                client, question, key, question_id, run, cold, started, waits
            )
        except (
            httpx.HTTPError
        ) as e:  # the service went away, a timeout, a broken stream
            error = {"error": {"code": type(e).__name__}}
            return _failed(question_id, run, cold, 0, error, started, waits)
        if isinstance(got, Row):
            return got
        waits += 1
        await sleep(got)


def _wait_s(response: httpx.Response) -> float:
    """`Retry-After` in seconds, at most a minute; 1 s when it is not a number."""
    raw = response.headers.get("Retry-After", "").strip()
    return min(float(raw), MAX_WAIT_S) if raw.isdigit() else 1


def _body(raw: bytes, status: int) -> dict:
    """The refusal's JSON body, or a stand-in when it is not one (a proxy's page)."""
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        body = None
    if not isinstance(body, dict) or not isinstance(body.get("error"), dict):
        return {"error": {"code": f"http_{status}"}}
    return body


async def _once(client, question, key, question_id, run, cold, started, waits):
    """One try: its row, or the seconds to wait before the next try (a 429 `rate_limited`)."""
    ttft: int | None = None
    async with client.stream(
        "POST",
        "/v1/ask/stream",
        json={"question": question},
        headers={"X-API-Key": key},
        timeout=TIMEOUT_S,
    ) as response:
        if response.status_code != 200:
            body = _body(await response.aread(), response.status_code)
            limited = body["error"].get("code") == "rate_limited"
            if response.status_code == 429 and limited and waits < MAX_429_WAITS:
                return _wait_s(response)
            return _failed(
                question_id, run, cold, response.status_code, body, started, waits
            )
        event = None
        async for line in response.aiter_lines():
            if line.startswith("event: "):
                event = line[len("event: ") :]
            elif line.startswith("data: "):
                data = json.loads(line[len("data: ") :])
                if event == "token" and ttft is None:
                    ttft = _ms(started)
                elif event == "done":
                    return _done(question_id, run, cold, data, ttft, started, waits)
                elif event == "error":
                    return _failed(
                        question_id, run, cold, 200, {"error": data}, started, waits
                    )
        # the stream ended without `done` or `error`
        error = {"error": {"code": "no_done"}}
        return _failed(question_id, run, cold, 200, error, started, waits)


def _done(qid, run, cold, data, ttft, started, waits) -> Row:
    usage = data.get("usage", {})
    return Row(
        question_id=qid,
        run=run,
        cold=cold,
        status=200,
        stop=data.get("stop"),
        error=None,
        ttft_ms=ttft,
        total_ms=_ms(started),
        input_tokens=usage.get("input_tokens", 0),
        output_tokens=usage.get("output_tokens", 0),
        cost_usd=data.get("cost_usd", 0.0),
        cached=bool(data.get("cached")),
        trace_id=data.get("trace_id", ""),
        waits_429=waits,
    )


def _failed(qid, run, cold, status, body, started, waits) -> Row:
    error = body.get("error") or {}
    return Row(
        question_id=qid,
        run=run,
        cold=cold,
        status=status,
        stop=None,
        error=error.get("code", "unknown"),
        ttft_ms=None,
        total_ms=_ms(started),
        input_tokens=0,
        output_tokens=0,
        cost_usd=0.0,  # what a failed run spent is in its trace and charged; not seen here
        cached=False,
        trace_id=error.get("trace_id", "") or "",
        waits_429=waits,
    )


async def bench(
    base_url: str, key: str, questions: list[dict], passes: int, concurrency: int
) -> list[Row]:
    jobs = [(p, q) for p in range(1, passes + 1) for q in questions]
    rows: list[Row | None] = [None] * len(jobs)
    gate = asyncio.Semaphore(concurrency)

    async with httpx.AsyncClient(base_url=base_url) as client:

        async def one(i: int) -> None:
            run, q = jobs[i]
            async with gate:
                rows[i] = await measure(
                    client,
                    q["question"],
                    key,
                    question_id=q["question_id"],
                    run=run,
                    cold=i == 0,
                )
            r = rows[i]
            print(
                f"[{i + 1}/{len(jobs)}] {r.question_id} run {r.run}: {r.status} "
                f"{r.stop or r.error} ttft={r.ttft_ms} total={r.total_ms} ${r.cost_usd}",
                flush=True,
            )

        # the cold request alone first, so that nothing overlaps it
        await one(0)
        await asyncio.gather(*(one(i) for i in range(1, len(jobs))))
    return [r for r in rows if r is not None]


def write_csv(rows: list[Row], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(Row.model_fields))
        writer.writeheader()
        for r in rows:
            writer.writerow(r.model_dump())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--label", required=True)
    parser.add_argument("--base-url", default=BASE_URL)
    parser.add_argument("--passes", type=int, default=PASSES)
    parser.add_argument("--concurrency", type=int, default=1)
    parser.add_argument("--limit", type=int, help="only the first N questions")
    args = parser.parse_args()
    key = os.environ.get("BENCH_KEY")
    if not key:
        raise SystemExit(
            "set BENCH_KEY: the benchmark's own key (config/api.yaml: bench)"
        )
    questions = load_questions()[: args.limit]
    rows = asyncio.run(
        bench(args.base_url, key, questions, args.passes, args.concurrency)
    )
    path = RESULTS / f"{datetime.now(UTC).date().isoformat()}-{args.label}.csv"
    write_csv(rows, path)
    print(f"{len(rows)} rows → {path}")


if __name__ == "__main__":
    main()
