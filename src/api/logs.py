"""Personal data out of the service log (spec §10 "PII", ADR-0019).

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

import logging
from collections.abc import Callable
from typing import Any

_KEEP = (int, float, bool, type(None))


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
