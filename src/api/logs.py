"""The service log: personal data out of it (spec §10 "PII", ADR-0019), one line per request (§11).

`request_log` is the line of one request, logged as JSON by the logger `api.request` when the request
ends: its trace id, key name (never the key), endpoint, status, duration, cost and stop reason. No
question and no answer: those are in the trace.

`install_redaction` wraps logging's record factory, so the message and the arguments of every record
pass through `redact` when the record is made, whatever logger and handler it goes to: a filter on
the root logger is not applied to the records of child loggers, a factory is.

- A string argument is redacted as a string; a number, a bool and None stay as they are; any other
  argument (an exception, an object) is replaced by the redacted text of `str()`. The arguments keep
  their shape (a tuple, or one mapping), because a formatter may unpack them: uvicorn's access
  formatter does.
- Not covered: the text of a traceback (`exc_info`), formatted later by the handler. The service's
  own messages name an error by its text in the arguments, which are covered.
"""

import json
import logging
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from src.agent.tracing import RequestTrace

_KEEP = (int, float, bool, type(None))
request_logger = logging.getLogger("api.request")


def request_log(
    trace: RequestTrace, *, endpoint: str, key_name: str, status: int
) -> dict:
    """The log line of a request whose trace is complete; logged at INFO and returned."""
    line = trace.line
    total = [s["ms"] for s in line.get("stages", []) if s["name"] == "total"]
    entry = {
        "ts": datetime.now(UTC).isoformat(),
        "trace_id": trace.trace_id,
        "key": key_name,
        "endpoint": endpoint,
        "status": status,
        "ms": total[-1] if total else (line.get("totals") or {}).get("ms"),
        "usd": round(sum(c["usd"] for c in line["model_calls"]), 6),
        "stop": line.get("stop"),
    }
    request_logger.info("%s", json.dumps(entry, ensure_ascii=False))
    return entry


def http_log(
    *,
    trace_id: str,
    method: str,
    route: str,
    status: int,
    ms: int,
    key_name: str | None,
) -> dict:
    """The line of a request that has no admission (patch 40.6): a poll, a refusal, a 404.

    The same logger and stream as `request_log`; `key` is left out when no key resolved.
    """
    entry = {
        "ts": datetime.now(UTC).isoformat(),
        "trace_id": trace_id,
        "method": method,
        "route": route,
        "status": status,
        "ms": ms,
    }
    if key_name is not None:
        entry["key"] = key_name
    request_logger.info("%s", json.dumps(entry, ensure_ascii=False))
    return entry


def log_requests_to_stdout() -> Callable[[], None]:
    """Send the request lines to standard output (spec §11); returns the function that stops it.

    uvicorn configures its own loggers only, and the root logger drops INFO, so the line needs a
    handler of its own. The record still propagates, so a test's capture sees it too.
    """
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(message)s"))
    old_level = request_logger.level
    request_logger.setLevel(logging.INFO)
    request_logger.addHandler(handler)

    def stop() -> None:
        request_logger.removeHandler(handler)
        request_logger.setLevel(old_level)

    return stop


def configure_logging() -> Callable[[], None]:
    """Give the service's own lines (logger `src`) a time and a level; returns the undo (patch 40.6).

    Without a handler the root logger drops INFO and Python's last-resort handler prints WARNING and
    above with neither time nor level. The JSON request log is not under `src` (it is `api.request`),
    so it keeps its own handler and a request line is not printed twice. The alert's logger
    (`api.alert`) is outside `src` too: without the same handler its lines would come out bare, from
    Python's last-resort handler.
    """
    loggers = [logging.getLogger("src"), logging.getLogger("api.alert")]
    handler = logging.StreamHandler()
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    )
    handler.setLevel(logging.INFO)
    old_levels = [lg.level for lg in loggers]
    for lg in loggers:
        lg.setLevel(logging.INFO)
        lg.addHandler(handler)

    def stop() -> None:
        for lg, level in zip(loggers, old_levels):
            lg.removeHandler(handler)
            lg.setLevel(level)

    return stop


def _arg(value: Any, redact: Callable[[str], str]) -> Any:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, _KEEP):
        return value
    return redact(str(value))


def install_redaction(redact: Callable[[str], str]) -> Callable[[], None]:
    """Redacts every log record from now on; returns the function that restores the old factory."""
    old = logging.getLogRecordFactory()

    def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = old(*args, **kwargs)
        if isinstance(record.msg, str):
            record.msg = redact(record.msg)
        if isinstance(record.args, dict):
            record.args = {k: _arg(v, redact) for k, v in record.args.items()}
        elif record.args:
            record.args = tuple(_arg(v, redact) for v in record.args)
        return record

    logging.setLogRecordFactory(factory)

    def restore() -> None:
        logging.setLogRecordFactory(old)

    return restore
