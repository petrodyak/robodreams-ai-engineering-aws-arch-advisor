"""The benchmark's summary: pure functions over its rows and the service's trace lines (spec §13).

- **Latency.** TTFT and end-to-end, p50 and p99 by nearest rank, of the answered requests without
  the cold one; `n` stands beside each, because a p99 of 90 requests is the second-worst of them.
  The cold request (the first after a start) is reported apart.
- **Cost of 1,000 requests**: the mean `cost_usd` of the rows times 1,000. The tokens by kind
  (input, output, cache read, cache write), per request: input and output from the responses,
  the cache tokens from the traces (the response's `usage` has none, spec §3).
- **Where the time goes**: the stages of each request's trace line (step 35), summed per request and
  averaged; the local work as seconds per request: `embed_ms` and `rerank_ms` of the searches (the
  embedding and the reranker are local models, so their cost is CPU time).
- A failed row is counted (`failed`) and stays in `requests`; the percentiles are of the answered.

    uv run python -m evals.bench.report evals/bench/results/<date>-<label>.csv
"""

import argparse
import csv
import json
import math
from collections import defaultdict
from pathlib import Path
from statistics import mean

from evals.bench.run import Row
from src.agent.tracing import trace_files

TRACES = Path("var/traces/api.jsonl")


def percentile(values: list[float], p: float) -> float:
    """Nearest rank: the smallest value with at least p of the values at or below it."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(p * len(ordered)) - 1)]


def _spread(values: list[float]) -> dict:
    if not values:
        return {"n": 0, "p50": None, "p99": None}
    return {
        "n": len(values),
        "p50": percentile(values, 0.5),
        "p99": percentile(values, 0.99),
    }


def _mean_of_calls(traced: list[dict], field: str) -> int:
    """The mean per traced request of a field summed over its model calls."""
    if not traced:
        return 0
    totals = [sum(c.get(field, 0) for c in t.get("model_calls", [])) for t in traced]
    return round(mean(totals))


def _failed(r: Row) -> bool:
    return r.status != 200 or r.error is not None


def summary(rows: list[Row], traces: list[dict]) -> dict:
    answered = [r for r in rows if not _failed(r)]
    warm = [r for r in answered if not r.cold]
    cold = next((r for r in rows if r.cold), None)
    n = len(rows) or 1

    by_id = {t.get("trace_id"): t for t in traces}
    traced = [by_id[r.trace_id] for r in answered if r.trace_id in by_id]
    stage_totals: dict[str, list[float]] = defaultdict(list)
    embed, rerank = [], []
    for line in traced:
        per_request: dict[str, float] = defaultdict(float)
        e = rr = 0.0
        for stage in line.get("stages", []):
            per_request[stage["name"]] += stage["ms"]
            e += stage.get("embed_ms", 0)
            rr += stage.get("rerank_ms", 0)
        for name, ms in per_request.items():
            stage_totals[name].append(ms)
        embed.append(e)
        rerank.append(rr)

    return {
        "requests": len(rows),
        "failed": len(rows) - len(answered),
        "cached": sum(r.cached for r in rows),
        "waits_429": sum(r.waits_429 for r in rows),
        "cold": None
        if cold is None
        else {"ttft_ms": cold.ttft_ms, "total_ms": cold.total_ms},
        "ttft_ms": _spread([r.ttft_ms for r in warm if r.ttft_ms is not None]),
        "total_ms": _spread([r.total_ms for r in warm]),
        "cost_per_1000_usd": round(mean(r.cost_usd for r in rows) * 1000, 4)
        if rows
        else 0.0,
        "tokens_per_request": {
            "input": round(sum(r.input_tokens for r in rows) / n),
            "output": round(sum(r.output_tokens for r in rows) / n),
            # the response's usage has no cache tokens (spec §3): the traced requests
            "cache_read": _mean_of_calls(traced, "cache_read_tokens"),
            "cache_write": _mean_of_calls(traced, "cache_write_tokens"),
        },
        "traced": len(traced),
        "stages_ms_per_request": {
            # over every traced request: a cache hit has no model stage and counts as 0
            name: round(sum(values) / len(traced))
            for name, values in sorted(stage_totals.items())
        },
        "local_s_per_request": {
            "embed": round(mean(embed) / 1000, 3) if embed else 0.0,
            "rerank": round(mean(rerank) / 1000, 3) if rerank else 0.0,
        },
    }


def read_rows(path: Path) -> list[Row]:
    def value(name: str, raw: str):
        kind = Row.model_fields[name].annotation
        if raw == "" and name in ("stop", "error", "ttft_ms"):
            return None
        if kind is bool:
            return raw == "True"
        return raw

    with path.open(encoding="utf-8") as f:
        return [
            Row(**{k: value(k, v) for k, v in rec.items()}) for rec in csv.DictReader(f)
        ]


def read_traces(path: Path, trace_ids: set[str]) -> list[dict]:
    """The lines of the wanted requests from every daily file (`api-*.jsonl`) and the old `api.jsonl`."""
    lines = []
    for file in trace_files(path):
        with file.open(encoding="utf-8") as f:
            for raw in f:
                try:
                    line = json.loads(raw)
                except ValueError:  # a blank line, or the last one half written
                    continue
                if line.get("trace_id") in trace_ids:
                    lines.append(line)
    return lines


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("csv", type=Path)
    parser.add_argument("--traces", type=Path, default=TRACES)
    args = parser.parse_args()
    rows = read_rows(args.csv)
    traces = read_traces(args.traces, {r.trace_id for r in rows})
    result = summary(rows, traces)
    out = args.csv.with_name(args.csv.stem + "-summary.json")
    out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, indent=2))
    print(f"→ {out}")


if __name__ == "__main__":
    main()
