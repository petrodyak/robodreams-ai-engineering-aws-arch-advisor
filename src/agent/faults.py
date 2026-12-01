"""The FAULTS= wrapper around every tool call (spec §7).

`FAULTS=timeout,503,429,schema,duplicate` (or `--faults`) replaces real responses so the evals can check
how the agent behaves when a tool fails. A fault may be limited to one tool: `503:search_corpus`.

- `timeout`, `503`, `429` are injected here (`inject`): the tool is not called at all, the error is
  raised at once (no real wait). `schema` and `duplicate` are applied by their owners through
  `faults_for` (the MCP client, Task 23.3; `record_finding`, Task 22.5).
- `with_retries` retries **read-only** tools only: at most 2 retries, backoff 0.5 s then 1 s, with the
  sleep injected so tests and evals never wait. A tool that writes is never retried automatically: a
  retried write is exactly the duplicate the idempotency key guards against.
- The retries are attempts of one call: `attempts` goes to the trace, `max_repeats` does not count them.
- `429:model` is the one fault on the model call itself (patch 25.4), so that a run can show its
  backoff: the first two attempts of the first model call of a request raise the SDK's rate-limit
  error before the API is reached, the third is a real call. The retry, the two waits (1 s, 2 s; they
  are real, also in an eval) and the time limit are the code every model call runs
  (`call_with_retry`, src/agent/llm.py); only the failure is injected. No tool is touched.
"""

import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any, Literal

import anthropic
from pydantic import BaseModel

from src.agent.tools import Attempted, ToolEntry, ToolTimeout, ToolUnavailable

__all__ = [
    "ConnectionDropped",
    "Fault",
    "ToolUnavailable",
    "apply_faults",
    "faults_for",
    "inject",
    "model_with_faults",
    "parse_faults",
    "rate_limited",
    "with_retries",
]

FaultKind = Literal["timeout", "503", "429", "schema", "duplicate"]
KINDS: tuple[str, ...] = ("timeout", "503", "429", "schema", "duplicate")
INJECTED = ("timeout", "503", "429")
BACKOFF_S = (0.5, 1.0)  # one value per retry: 2 retries, 3 attempts in all
# the faults applied by their owner touch only that tool, so only that tool's calls carry them
OWNERS = {"schema": "get_service_quota", "duplicate": "record_finding"}
MODEL = "model"  # the target of a fault on the model call; no tool has this name
MODEL_KINDS: tuple[str, ...] = ("429",)
MODEL_FAILURES = 2  # of the 3 attempts a model call has: the third one reaches the API


class Fault(BaseModel):
    kind: FaultKind
    tool: str | None


class ConnectionDropped(Exception):
    """The `duplicate` fault: the write committed, then the connection "dropped" (spec §7)."""


def parse_faults(spec: str) -> list[Fault]:
    """`"503:search_corpus,duplicate"` → two faults; an unknown kind raises ValueError."""
    faults = []
    for item in filter(None, (part.strip() for part in spec.split(","))):
        kind, _, tool = item.partition(":")
        if kind not in KINDS:
            raise ValueError(
                f"unknown fault {kind!r}: expected one of {', '.join(KINDS)}"
            )
        if tool == MODEL and kind not in MODEL_KINDS:
            raise ValueError(
                f"fault {kind!r} cannot target the model call: only "
                f"{', '.join(MODEL_KINDS)} can ({MODEL_KINDS[0]}:{MODEL})"
            )
        faults.append(Fault(kind=kind, tool=tool or None))
    return faults


def faults_for(tool: str, faults: list[Fault]) -> list[Fault]:
    return [f for f in faults if f.tool in (None, tool)]


def inject(kind: str, entry: ToolEntry) -> ToolEntry:
    """An entry that fails with `kind` on every call and never reaches the real tool."""
    if kind not in INJECTED:
        raise ValueError(f"{kind!r} is applied by its tool's owner, not injected here")

    def failing(_args):
        if kind == "timeout":
            raise ToolTimeout()
        raise ToolUnavailable(kind)

    return replace(entry, fn=failing)


def with_retries(
    entry: ToolEntry,
    faults: list[Fault],
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> ToolEntry:
    """Retry a read-only tool on `ToolUnavailable`; tag every result with its attempts and faults."""
    kinds = [f.kind for f in faults]
    attempts_allowed = len(BACKOFF_S) + 1 if entry.read_only else 1
    inner = entry.fn

    def run(args):
        for attempt in range(1, attempts_allowed + 1):
            try:
                return Attempted(value=inner(args), attempts=attempt, faults=kinds)
            except ToolUnavailable as error:
                if attempt == attempts_allowed:
                    error.attempts = attempt
                    error.faults = kinds
                    raise
                sleep(BACKOFF_S[attempt - 1])
        raise AssertionError("unreachable")

    return replace(entry, fn=run)


def apply_faults(
    registry: dict[str, ToolEntry],
    faults: list[Fault],
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, ToolEntry]:
    """Wrap every tool: injected faults first, then the retry layer.

    Inside this wrapper only an injected fault raises `ToolUnavailable`. A real MCP failure comes back
    as a `ToolOutcome` (src/agent/mcp_client.py) and a real timeout is raised outside it, by
    `call_with_timeout`, so neither is retried (spec §7; F43, open, planned for stage 4).
    """
    wrapped = {}
    for name, entry in registry.items():
        mine = [f for f in faults_for(name, faults) if OWNERS.get(f.kind, name) == name]
        for fault in mine:
            if fault.kind in INJECTED:
                entry = inject(fault.kind, entry)
        wrapped[name] = with_retries(entry, mine, sleep=sleep)
    return wrapped


def rate_limited() -> anthropic.RateLimitError:
    """The error the SDK raises for an HTTP 429, built here: no request leaves the machine."""
    # The Anthropic SDK 1.x builds its errors on httpx2, which it installs itself. Imported here and
    # not at the top, so that the agent depends on that library only while this fault is on.
    import httpx2

    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    return anthropic.RateLimitError(
        "HTTP 429 (injected by FAULTS=429:model)",
        response=httpx2.Response(429, request=request),
        body=None,
    )


class FaultyModel:
    """The model client of one request: the first attempts of its first call are rate limited."""

    def __init__(self, llm: Any, failures: int = MODEL_FAILURES):
        self._llm = llm
        self._left = failures

    def _fail(self) -> None:
        if self._left > 0:
            self._left -= 1
            raise rate_limited()

    def call(
        self, system: list[dict], tools: list[dict], messages: list[dict], **kwargs: Any
    ) -> Any:
        return self._llm.call(
            system, tools, messages, before_attempt=self._fail, **kwargs
        )


def model_with_faults(llm: Any, faults: list[Fault]) -> Any:
    """`llm` itself when no fault targets the model call, else its wrapper for one request."""
    if any(f.tool == MODEL for f in faults):
        return FaultyModel(llm)
    return llm
