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
