"""The local JSONL trace, the record the evals read, and the sink interface for Langfuse (spec §12).

ADR-0013: one JSON line per request is written locally, always; Langfuse mirrors it. A sink is any
object with the methods `start`, `model_call`, `tool_call`, `end` and `score` (Task 22.9 plugs the
Langfuse client in behind them). Every sink call goes through `_sink`, which catches and logs, so a
missing key or a Langfuse outage never fails a request or a test.

HW 4 (spec §10, ADR-0019): a tracer built with `redact` passes every string it hands to its two exits,
the JSONL writer and the sink, through it (dicts and lists are walked). A call site cannot forget it:
it has no other way to write. The CLI and the eval runner build theirs without `redact` (their traces
stay as in HW 3; F62 stays open for them).
"""

import json
import logging
import os
import sys
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

from src.agent.llm import Turn
from src.agent.loop import CallRecord, TurnResult

log = logging.getLogger(__name__)

RESULT_CHARS = 500
# Bumped when a key is renamed or removed; a reader may rely on every key of its version being
# there. Version 1 added `schema`, `ts`, `model`, `effort`, `team`, `run_id` and `tools_version` to
# the lines of 25.11, which have no `schema` key (patch 25.1).
TRACE_SCHEMA = 1
TRACE_KEYS = (
    "schema",
    "trace_id",
    "ts",
    "session_id",
    "run_id",
    "key_name",
    "endpoint",
    "job_id",
    "team",
    "model",
    "effort",
    "tools_version",
    "question",
    "prompt_version",
    "faults",
    "model_calls",
    "tool_calls",
    "critic",
    "retrieved_chunk_ids",
    "stop",
    "totals",
    "answer",
    # HW 4, no schema bump (a key added, none renamed): the service's stages (spec §11); an empty
    # list on a line of the CLI or the evals, and missing on a line written before step 35
    "stages",
)


def trace_files(path: Path) -> list[Path]:
    """Every trace file a reader should open for `path`: the daily files, oldest first, then the
    file itself when it exists (a service started before the daily split wrote it)."""
    path = Path(path)
    days = sorted(path.parent.glob(f"{path.stem}-*{path.suffix}"))
    return days + ([path] if path.is_file() else [])


def _redacted(value: Any, redact: Callable[[str], str]) -> Any:
    """A copy of `value` with every string passed through `redact`."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {k: _redacted(v, redact) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_redacted(v, redact) for v in value]
    return value


def _clip(text: str) -> str:
    """At most RESULT_CHARS: the head and the end, so a note appended to a result stays visible."""
    if len(text) <= RESULT_CHARS:
        return text
    tail = 140
    return text[: RESULT_CHARS - tail - 3] + " … " + text[-tail:]


def _model_call(t: Turn) -> dict:
    return {
        "stop_reason": t.stop_reason,
        "input_tokens": t.input_tokens,
        "output_tokens": t.output_tokens,
        "cache_read_tokens": t.cache_read_tokens,
        "cache_write_tokens": t.cache_write_tokens,
        "usd": t.cost_usd,
        "latency_ms": t.latency_ms,
        "attempts": t.attempts,
        # added by patch 25.4 without a schema bump (no key renamed or removed): a line written
        # before it has no `backoff_ms`, so a reader takes a missing value as unknown, not as 0
        "backoff_ms": t.backoff_ms,
        # HW 4, no schema bump: the time to the first text piece; None for a turn of tool calls
        "ttft_ms": t.ttft_ms,
        "tool_uses": [u.name for u in t.tool_uses],
        "text": t.text[:RESULT_CHARS],
    }


def _tool_call(r: CallRecord) -> dict:
    return {
        "step": r.step,
        "name": r.name,
        "input": r.input,
        "result": _clip(r.outcome.text),
        "is_error": r.outcome.is_error,
        "attempts": r.outcome.attempts,
        "faults": r.outcome.faults,
        "data": r.outcome.data,
        "ms": r.ms,
    }


class RequestTrace:
    def __init__(self, tracer: "Tracer", session_id: int, question: str, meta: dict):
        self.tracer = tracer
        # the service decides a request's id when the request arrives (HW 4, the X-Trace-Id header)
        self.trace_id = meta.get("trace_id") or uuid.uuid4().hex
        self._started = time.perf_counter()
        # `ts` is the wall clock at the start of the request, in UTC: it orders the lines of a day
        # and is not the frozen `today` of config/agent.yaml, which only the prompt sees.
        self.line: dict[str, Any] = {
            "schema": TRACE_SCHEMA,
            "trace_id": self.trace_id,
            "ts": tracer.now().isoformat(),
            "session_id": session_id,
            "run_id": meta.get("run_id"),
            # HW 4: the service's key name (never the key), endpoint and job; None in the CLI
            "key_name": meta.get("key_name"),
            "endpoint": meta.get("endpoint"),
            "job_id": meta.get("job_id"),
            "team": meta.get("team"),
            "model": meta.get("model"),
            "effort": meta.get("effort"),
            "tools_version": meta.get("tools_version"),
            "question": question,
            "prompt_version": meta.get("prompt_version"),
            "faults": list(meta.get("faults", [])),
            "model_calls": [],
            "tool_calls": [],
            "critic": [],
            "retrieved_chunk_ids": [],
            "stop": None,
            "totals": {},
            "answer": None,
            "stages": [],
        }
        self._ended = False
        # the arguments of the sink's `start`, sent with the first call that needs the sink (F74)
        self._sink_start: tuple | None = None

    def _offset_ms(self) -> int:
        return round((time.perf_counter() - self._started) * 1000)

    @contextmanager
    def stage(self, name: str, **decision: Any) -> Iterator[dict]:
        """A timed stage of the request (spec §11). The yielded dict takes decisions set inside;
        a stage that raises keeps its time."""
        started = time.perf_counter()
        entry: dict[str, Any] = {
            "name": name,
            "start_ms": self._offset_ms(),
            **decision,
        }
        self.line["stages"].append(entry)
        try:
            yield entry
        finally:
            entry["ms"] = round((time.perf_counter() - started) * 1000)

    def add_stage(self, name: str, ms: int, **decision: Any) -> None:
        """A stage whose time was measured elsewhere; it started `ms` before now."""
        start = max(self._offset_ms() - ms, 0)
        self.line["stages"].append(
            {"name": name, "start_ms": start, "ms": ms, **decision}
        )

    def _open_sink(self) -> None:
        """Open the Langfuse trace now, in the task that is running (F74).

        The service opens a request's trace in the request's task and may end it in another (a
        stream ends it in the task that runs it). Langfuse attaches its context in the task that
        opens the trace and detaches it in the one that ends it, and OpenTelemetry logs "Failed
        to detach context" when they differ. The trace is therefore opened by its first model or
        tool call, or by its end: always in the task that ends it. The cost: Langfuse's trace
        starts at that call, after the admission, whose time the local line keeps.
        """
        if self._sink_start is not None:
            args, self._sink_start = self._sink_start, None
            self.tracer._sink("start", *args)

    def set_question(self, question: str) -> None:
        """Replace the question the trace was opened with, before any call (HW 4, step 41).

        The service masks a follow-up's question again after the trace is open; the line and the
        Langfuse start that is still pending both keep the question as the model gets it.
        """
        self.line["question"] = question
        if self._sink_start is not None:
            trace_id, session_id, _opened_with, meta = self._sink_start
            self._sink_start = (trace_id, session_id, question, meta)

    def fill(self, session_id: int, meta: dict) -> None:
        """Set the session and the agent's meta fields on a trace its caller opened (HW 4).

        The service opens a request's trace before the agent runs, with what it knows; the session
        then fills what only it knows. The question stays the caller's.
        """
        self.line["session_id"] = session_id
        for key in (
            "run_id",
            "team",
            "model",
            "effort",
            "tools_version",
            "prompt_version",
        ):
            self.line[key] = meta.get(key)
        self.line["faults"] = list(meta.get("faults", []))

    def model_call(self, t: Turn) -> None:
        entry = _model_call(t)
        self.line["model_calls"].append(entry)
        self._open_sink()
        self.tracer._sink("model_call", self.trace_id, entry)

    def tool_call(self, record: CallRecord) -> None:
        self._open_sink()
        entry = _tool_call(record)
        self.line["tool_calls"].append(entry)
        if record.name == "search_corpus" and not record.outcome.is_error:
            for chunk_id in (record.outcome.data or {}).get("labels", {}).values():
                if chunk_id not in self.line["retrieved_chunk_ids"]:
                    self.line["retrieved_chunk_ids"].append(chunk_id)
        self.tracer._sink("tool_call", self.trace_id, entry)

    def critic(self, verdict: list[str]) -> None:
        self.line["critic"].append(list(verdict))

    def end(self, result: TurnResult) -> None:
        state = result.state
        self.line["stop"] = result.stop
        self.line["answer"] = result.answer
        self.line["totals"] = {
            "steps": state.steps,
            "tokens": state.tokens,
            "usd": round(state.usd, 6),
            "ms": round((time.perf_counter() - self._started) * 1000),
            "partial": result.partial,
        }
        self._ended = True

    def _fail(self, error: BaseException) -> None:
        self.line["stop"] = "error"
        self.line["answer"] = f"{type(error).__name__}: {error}"
        # the calls made before the error were paid: their cost stays in the totals (finding 6)
        calls = self.line["model_calls"]
        self.line["totals"] = {
            "steps": len(calls),
            "tokens": sum(
                c["input_tokens"]
                + c["output_tokens"]
                + c["cache_read_tokens"]
                + c["cache_write_tokens"]
                for c in calls
            ),
            "usd": round(sum(c["usd"] for c in calls), 6),
            "ms": round((time.perf_counter() - self._started) * 1000),
            "partial": True,
        }


class Tracer:
    def __init__(
        self,
        path: Path,
        *,
        langfuse: Any = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        redact: Callable[[str], str] | None = None,
        daily: bool = False,
    ):
        self.path = Path(path)
        # The service keeps one file per UTC day (`api.jsonl` -> `api-2026-12-09.jsonl`), so a file
        # stays small and an old day can be removed on its own; the CLI and the evals keep the
        # exact path they give.
        self.daily = daily
        self.langfuse = langfuse
        self.now = now
        self.redact = redact
        self._warned = False

    @contextmanager
    def request(
        self, session_id: int, question: str, meta: dict
    ) -> Iterator[RequestTrace]:
        t = RequestTrace(self, session_id, question, meta)
        t._sink_start = (t.trace_id, session_id, question, meta)  # sent later (F74)
        try:
            yield t
        except BaseException as error:
            t._fail(error)
            raise
        finally:
            try:
                self._write(t.line)
            except OSError as error:
                # The answer is made and a finding may be written by now: a full disk or a
                # read-only folder must not turn that into a failed request (review v1, P2-11)
                log.warning(
                    "the local trace was not written to %s: %s", self.path, error
                )
            finally:
                # whatever the write did, the Langfuse trace is closed (and opened first when no
                # call opened it: a refused request, a cache hit)
                t._open_sink()
                self._sink("end", t.trace_id, t.line)

    def score(
        self, trace_id: str, name: str, value: float, comment: str | None
    ) -> None:
        self._sink("score", trace_id, name, value, comment)

    def flush(self) -> None:
        """Send what the Langfuse sink has buffered (the service calls it once, at the stop).

        A no-op without a Langfuse sink; the local JSONL trace is written line by line and has
        nothing to flush. A failure is logged by `_sink`, never raised: it must not block the
        rest of the shut-down.
        """
        self._sink("flush")

    def _path_now(self) -> Path:
        """The file a line written now goes to: the day is taken at the write, not at the start."""
        if not self.daily:
            return self.path
        day = self.now().astimezone(UTC).date().isoformat()
        return self.path.with_name(f"{self.path.stem}-{day}{self.path.suffix}")

    def _write(self, line: dict) -> None:
        if self.redact is not None:
            line = _redacted(line, self.redact)
        path = self._path_now()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")

    def _sink(self, method: str, *args: Any) -> None:
        """Call the sink if there is one; a failure is logged (once loudly), never raised."""
        if self.langfuse is None:
            return
        if self.redact is not None:
            args = tuple(_redacted(a, self.redact) for a in args)
        try:
            getattr(self.langfuse, method)(*args)
        except Exception as error:  # noqa: BLE001 - tracing never fails a request (D16)
            level = logging.DEBUG if self._warned else logging.WARNING
            log.log(level, "Langfuse sink %s failed: %s", method, error)
            self._warned = True


# --- Langfuse sink (Task 22.9, D16) ---------------------------------------------------------
#
# Langfuse Python SDK 5.2 (uv add langfuse resolved 5.2.0; spec §12 named v4). The calls below were
# checked on 25.11 against the installed signatures and the Langfuse docs (Context7
# /langfuse/langfuse-docs): `start_as_current_observation(trace_context={"trace_id": …})` gives the
# trace our own id, `propagate_attributes(session_id=…, tags=…, metadata=…)` puts the session on the
# observations created inside it, `start_observation(as_type="generation" | "tool")` adds the children,
# `create_score(trace_id=…)` scores a trace, `flush()` sends what is buffered. The keys come from
# LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY and LANGFUSE_BASE_URL (LANGFUSE_HOST is deprecated).

KEYS = ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY")


class LangfuseSink:
    """The sink protocol of `Tracer` over the Langfuse client: one trace per request."""

    def __init__(self, client: Any, *, propagate: Any = None, flush_each: bool = True):
        if propagate is None:
            from langfuse import propagate_attributes as propagate
        self.client = client
        self.propagate = propagate
        # The CLI ends its process after a question and flushes each trace. The service lives on:
        # the client sends its batches from its own background thread (every flush_interval, 5 s
        # by default), so the service flushes once, at the stop (`Tracer.flush`, patch 40.5, F97).
        self.flush_each = flush_each
        self._open: dict[str, tuple[ExitStack, Any, dict]] = {}

    def start(self, trace_id: str, session_id: int, question: str, meta: dict) -> None:
        run_id = meta.get("run_id")
        session = f"{run_id}-s{session_id}" if run_id else f"chat-s{session_id}"
        tags = [f"prompt:{meta.get('prompt_version')}"]
        tags += [f"faults:{f}" for f in meta.get("faults", [])]
        if run_id:
            tags.append(f"run:{run_id}")
        stack = ExitStack()
        try:
            root = stack.enter_context(
                self.client.start_as_current_observation(
                    trace_context={"trace_id": trace_id},
                    name="agent-request",
                    as_type="agent",
                    input=question,
                )
            )
            stack.enter_context(
                self.propagate(
                    session_id=session,
                    tags=tags,
                    metadata={k: str(v) for k, v in meta.items() if k != "faults"},
                    trace_name="agent-request",
                )
            )
        except BaseException:
            stack.close()
            raise
        self._open[trace_id] = (stack, root, meta)

    def model_call(self, trace_id: str, entry: dict) -> None:
        _, root, meta = self._open[trace_id]
        root.start_observation(
            name="claude",
            as_type="generation",
            model=meta.get("model"),
            output=entry["text"],
            usage_details={
                "input": entry["input_tokens"],
                "output": entry["output_tokens"],
                "cache_read_input_tokens": entry["cache_read_tokens"],
                "cache_creation_input_tokens": entry["cache_write_tokens"],
            },
            cost_details={"total": entry["usd"]},
            metadata={
                "stop_reason": entry["stop_reason"],
                "latency_ms": entry["latency_ms"],
                "attempts": entry["attempts"],
                "backoff_ms": entry["backoff_ms"],
                "tool_uses": entry["tool_uses"],
            },
        ).end()

    def tool_call(self, trace_id: str, entry: dict) -> None:
        _, root, _ = self._open[trace_id]
        root.start_observation(
            name=entry["name"],
            as_type="tool",
            input=entry["input"],
            output=entry["result"],
            level="ERROR" if entry["is_error"] else "DEFAULT",
            metadata={
                "attempts": entry["attempts"],
                "faults": entry["faults"],
                "ms": entry["ms"],
            },
        ).end()

    def end(self, trace_id: str, line: dict) -> None:
        opened = self._open.pop(trace_id, None)
        if opened is None:
            return
        stack, root, _ = opened
        try:
            root.update(
                output=line["answer"],
                metadata={"stop": line["stop"], "totals": line["totals"]},
                level="ERROR" if line["stop"] == "error" else "DEFAULT",
            )
        finally:
            stack.close()
            if self.flush_each:
                self.client.flush()

    def score(
        self, trace_id: str, name: str, value: float, comment: str | None
    ) -> None:
        self.client.create_score(
            name=name, value=value, trace_id=trace_id, comment=comment
        )
        if self.flush_each:
            self.client.flush()

    def flush(self) -> None:
        """Send what is buffered; it blocks on the network, so an async caller uses a thread."""
        self.client.flush()


def make_langfuse(
    env: Mapping[str, str] | None = None,
    *,
    client_factory: Callable[..., Any] | None = None,
    flush_each: bool = True,
) -> LangfuseSink | None:
    """The Langfuse sink, or None (one warning) when the keys are missing or the client fails."""
    env = os.environ if env is None else env
    missing = [k for k in KEYS if not env.get(k)]
    if missing:
        log.warning(
            "Langfuse is off: %s not set; the local trace is still written",
            ", ".join(missing),
        )
        return None
    try:
        from langfuse import Langfuse, is_langfuse_span

        factory = client_factory or Langfuse
        # Export only the spans this code creates: Langfuse 5.2 would also export the Anthropic
        # SDK's own OpenTelemetry span of every call, which doubles each generation and its cost.
        return LangfuseSink(
            factory(should_export_span=is_langfuse_span), flush_each=flush_each
        )
    except Exception as error:  # noqa: BLE001 - tracing never fails a request (D16)
        log.warning("Langfuse is off: the client failed to start: %s", error)
        return None


def langfuse_check(
    env: Mapping[str, str] | None = None,
    *,
    client_factory: Callable[..., Any] | None = None,
    out: TextIO = sys.stdout,
) -> int:
    """`make langfuse-check`: one test trace, no Claude call ($0); exit 0 when Langfuse took it."""
    env = os.environ if env is None else env
    missing = [k for k in KEYS if not env.get(k)]
    if missing:
        out.write(f"Langfuse keys missing in .env: {', '.join(missing)}\n")
        return 1
    if client_factory is None:
        from langfuse import Langfuse as client_factory
    client = client_factory()
    base_url = env.get("LANGFUSE_BASE_URL", "https://cloud.langfuse.com")
    if not client.auth_check():
        out.write(
            f"Langfuse rejected the keys at {base_url}: check the keys and the region\n"
        )
        return 1
    with client.start_as_current_observation(
        name="langfuse-check",
        as_type="span",
        input="test trace from make langfuse-check",
    ) as span:
        span.update(output="ok")
        trace_id = span.trace_id
    client.flush()
    out.write(
        f"Langfuse accepted the keys at {base_url}; test trace: {client.get_trace_url(trace_id=trace_id)}\n"
    )
    return 0


if __name__ == "__main__":
    import argparse

    from dotenv import load_dotenv

    parser = argparse.ArgumentParser(description="Langfuse sink of the agent trace")
    parser.add_argument("--check", action="store_true", help="send one test trace ($0)")
    if parser.parse_args().check:
        load_dotenv()
        sys.exit(langfuse_check())
