"""The alert: model calls failing (spec §11 "Alert").

- **What is counted.** `ProviderHealth` hears the end of every model call of the service, once per
  call after its retries (a call that took three attempts is one): a success on each `model_call`
  event, a failure when a run stopped with `error` on a provider failure (`is_transient_call`: a
  429, a 5xx, a timeout, a broken connection), or with `max_seconds` on a `DeadlineExceeded` whose
  cause is one (the provider's timeouts used up the request's time). A refused model key or a bug
  is not the provider's failure and is not counted. Each failure also moves the metric of its kind.
- **The condition.** More than `share` (20 %) of the calls in the last `window_s` (five minutes)
  failed, with at least `min_calls` (five) calls in that window.
- **Once.** `evaluate` sends a `firing` event when the condition becomes true and a `resolved` one
  when it clears, never one per evaluation. `alert_loop` evaluates every `alert_every_s` (30 s).
- **Who gets it.** Every sink, each on its own: a sink that fails is logged and stops no other. The
  service's sinks: the log at error level (logger `api.alert`), one JSON line in `var/alerts.jsonl`
  (next to the traces: appended, never renamed, so a synced folder does not break it), and
  `ALERT_WEBHOOK_URL` when it is set.
"""

import asyncio
import json
import logging
import time
import urllib.request
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from src.agent.llm import DeadlineExceeded, is_transient_call
from src.agent.loop import TurnResult
from src.api.metrics import Metrics

log = logging.getLogger("api.alert")

Sink = Callable[[dict], Awaitable[None]]

# the service alert's own advice: what it counts is a 500, a 503 `not_configured` and a 503
# `not_ready` after start-up (`busy` and `provider_unavailable` are not counted: the provider alert
# speaks for the provider)
SERVICE_WHAT_TO_DO = (
    "500: a bug in the service; find the trace ids in the service log (`aaa_http_requests_total` "
    "by status says how many). 503 `not_configured`: set the model key (ANTHROPIC_API_KEY). "
    "503 `not_ready` after start-up: Redis is down or the index failed to load; check `/healthz` "
    "and the service log. A 'resolved' line follows when the share clears."
)
# the pauses between the webhook's three attempts (a receiver that blinked is tried again)
WEBHOOK_PAUSES_S = (1, 3)

WHAT_TO_DO = (
    "Check the provider's status page. The circuit is open and clients get cached answers or 503. "
    "If it lasts, raise the cache TTL and tell the clients. A 'resolved' line follows when it clears."
)
WEBHOOK_TIMEOUT_S = 5


class FailureWindow:
    """The outcomes of the last `window_s` seconds: model calls (the provider alert) or HTTP
    responses (the service alert)."""

    def __init__(self, window_s: float, clock: Callable[[], float] = time.monotonic):
        self.window_s = window_s
        self.clock = clock
        self._calls: deque[tuple[float, bool]] = deque()

    def record(self, ok: bool) -> None:
        self._calls.append((self.clock(), ok))

    def stats(self) -> tuple[int, float]:
        """The calls in the window and the share of them that failed (0.0 for none)."""
        since = self.clock() - self.window_s
        while self._calls and self._calls[0][0] < since:
            self._calls.popleft()
        n = len(self._calls)
        failed = sum(1 for _, ok in self._calls if not ok)
        return n, (round(failed / n, 4) if n else 0.0)


class ProviderHealth:
    """The one place that hears the end of every model call of the service."""

    def __init__(self, window: FailureWindow, metrics: Metrics):
        self.window = window
        self.metrics = metrics

    def record(self, ok: bool, error: BaseException | None = None) -> None:
        self.window.record(ok)
        if not ok and error is not None:
            self.metrics.model_error(error)
            # a call that failed is not in the trace's model calls: its attempts are counted
            # here (the retry sets them on the error it gives up with; 1 when it did not)
            self.metrics.model_attempts.inc(getattr(error, "attempts", None) or 1)

    def run_ended(self, result: TurnResult) -> None:
        """A failure of the provider that stopped a run; anything else is not counted here."""
        failure = provider_failure(result)
        if failure is not None:
            self.record(False, failure)


def provider_failure(result: TurnResult) -> BaseException | None:
    """The provider's error that stopped the run, or None (a success, a bug, a refused key)."""
    error = result.exception
    if error is None:
        return None
    if result.stop == "max_seconds" and isinstance(error, DeadlineExceeded):
        cause = error.__cause__
        if isinstance(cause, Exception) and is_transient_call(cause):
            return cause
        return None
    if (
        result.stop == "error"
        and isinstance(error, Exception)
        and is_transient_call(error)
    ):
        return error
    return None


class Alert:
    NAME = "provider_failure_rate"
    SERVICE_NAME = "service_error_rate"

    def __init__(
        self,
        window: FailureWindow,
        *,
        min_calls: int,
        share: float,
        sinks: list[Sink],
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        name: str = NAME,
        condition: str = "provider",
        what_to_do: str = WHAT_TO_DO,
    ):
        self.name = name
        self.condition = condition
        self.what_to_do = what_to_do
        self.window = window
        self.min_calls = min_calls
        self.share = share
        self.sinks = sinks
        self.now = now
        self.firing = False

    async def evaluate(self, *, held: bool = False) -> str | None:
        """ "firing" when the condition becomes true, "resolved" when it clears, else None.

        `held`: the circuit is open. An open circuit makes no model calls, so the window empties
        and the condition would read as clear while the provider is still down; a firing alert
        therefore stays firing for as long as it is held. It never makes an alert fire.
        """
        calls, failed_share = self.window.stats()
        condition = calls >= self.min_calls and failed_share > self.share
        if held and self.firing:
            condition = True
        if condition == self.firing:
            return None
        self.firing = condition
        state = "firing" if condition else "resolved"
        event = {
            "alert": self.name,
            "condition": self.condition,
            "state": state,
            "ts": self.now().isoformat(),
            "calls": calls,
            "failed_share": failed_share,
            "what_to_do": self.what_to_do,
        }
        for sink in self.sinks:
            try:
                await sink(event)
            except Exception as error:  # noqa: BLE001 - one sink never stops another
                logging.getLogger("src.api").warning(
                    "the alert was not sent to %s: %s",
                    getattr(sink, "__name__", sink),
                    error,
                )
        return state


async def log_sink(event: dict) -> None:
    level = logging.ERROR if event["state"] == "firing" else logging.WARNING
    log.log(level, "%s", json.dumps(event, ensure_ascii=False))


def file_sink(path: Path) -> Sink:
    def append(line: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")

    async def to_file(event: dict) -> None:
        await asyncio.to_thread(append, json.dumps(event, ensure_ascii=False))

    return to_file


def _post(url: str, body: bytes) -> None:
    request = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json"}, method="POST"
    )
    with urllib.request.urlopen(request, timeout=WEBHOOK_TIMEOUT_S):
        pass


def webhook_sink(
    url: str,
    *,
    post: Callable[[str, bytes], None] = _post,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> Sink:
    """POST the event as JSON (in a thread), three attempts 1 s and 3 s apart.

    A delivery that failed three times is one ERROR line, not a warning per attempt, and never
    raised: the file sink is the record.
    """

    async def to_webhook(event: dict) -> None:
        body = json.dumps(event, ensure_ascii=False).encode()
        for pause in (*WEBHOOK_PAUSES_S, None):
            try:
                await asyncio.to_thread(post, url, body)
                return
            except Exception as error:  # noqa: BLE001 - the log and the file still have it
                if pause is None:
                    logging.getLogger("src.api").error(
                        "the alert webhook failed after %d attempts: %s",
                        len(WEBHOOK_PAUSES_S) + 1,
                        error,
                    )
                else:
                    await sleep(pause)

    return to_webhook


def alerts_path(settings: Any) -> Path:
    """`var/alerts.jsonl`: next to the traces (`var/traces/`), outside the team databases."""
    return settings.agent.traces_dir.parent / "alerts.jsonl"


def sinks_for(settings: Any) -> list[Sink]:
    sinks: list[Sink] = [log_sink, file_sink(alerts_path(settings))]
    if settings.alert_webhook_url:
        sinks.append(webhook_sink(settings.alert_webhook_url))
    return sinks


def alerting(settings: Any, metrics: Metrics) -> tuple[ProviderHealth, Alert]:
    """The service's health record and its alert over one window (config/api.yaml)."""
    api = settings.api
    window = FailureWindow(api.alert_window_s)
    alert = Alert(
        window,
        min_calls=api.alert_min_calls,
        share=api.alert_failure_share,
        sinks=sinks_for(settings),
    )
    return ProviderHealth(window, metrics), alert


def service_alerting(settings: Any) -> Alert:
    """The second alert: the share of failed HTTP responses (spec §11).

    Its window is fed by the HTTP middleware; the sinks are the provider alert's.
    """
    api = settings.api
    return Alert(
        FailureWindow(api.alert_window_s),
        min_calls=api.alert_min_requests,
        share=api.alert_error_share,
        sinks=sinks_for(settings),
        name=Alert.SERVICE_NAME,
        condition="service",
        what_to_do=SERVICE_WHAT_TO_DO,
    )


async def alert_loop(
    alert: Alert,
    every_s: float,
    *,
    held: Callable[[], Awaitable[bool]] | None = None,
    also: tuple[Alert, ...] = (),
) -> None:
    """A task of the service: evaluate, then wait; a failure of one evaluation is logged.

    `held` is asked before the provider alert's evaluation (is the circuit open?); an error
    while asking counts as "not held" (the circuit's own `is_open` already says so on a Redis
    error), so the loop never stops on it. `also` are evaluated without the hold.
    """
    while True:
        try:
            is_held = False
            if held is not None:
                try:
                    is_held = await held()
                except Exception:
                    logging.getLogger("src.api").exception("the circuit was not asked")
            await alert.evaluate(held=is_held)
        except Exception:  # the next evaluation tries again (logged with its traceback)
            logging.getLogger("src.api").exception("the alert was not evaluated")
        for other in also:
            try:
                await other.evaluate()
            except Exception:
                logging.getLogger("src.api").exception("the alert was not evaluated")
        await asyncio.sleep(every_s)
