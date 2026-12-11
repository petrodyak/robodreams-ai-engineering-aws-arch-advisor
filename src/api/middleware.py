"""What runs around every request, before a route is chosen (spec §7).

From the outside in:

- **`TraceIdMiddleware`** gives the request its id, puts it on the response and turns a bug into a
  500 body. It is the outermost, so the refusals of the middlewares inside it carry the id too.
- **`HostCheckMiddleware`** (patch 40.3) refuses a request whose `Host` header names a host that
  is not in `ALLOWED_HOSTS` (empty: `localhost`, `127.0.0.1`, `[::1]`) with 400 `invalid_host`.
  The port is published on this machine only, but a browser on this machine can be sent to it by
  a page of another origin whose name resolves to 127.0.0.1 (DNS rebinding); in demo mode that page
  would act with the demo key. Such a request carries the page's own name in `Host`. Our own
  class, not Starlette's `TrustedHostMiddleware`: that one takes its hosts when it is added, and
  the settings are loaded later.
- **`BodyLimitMiddleware`** (patch 40.3) refuses a body larger than `max_body_bytes` with 413
  `payload_too_large`. A declared `Content-Length` over the limit is refused without reading
  anything; a body with no declared length is counted as it arrives. This is before the key is
  checked and before the JSON is parsed: without it anyone who reaches the port could make the
  process read and parse a body of any size.

The settings are read from the application's state at request time: they are loaded in the
lifespan, after the middlewares are added.
"""

import logging
import time
import uuid

from fastapi.responses import JSONResponse
from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import ClientDisconnect
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.api.logs import http_log

log = logging.getLogger("src.api")

TRACE_HEADER = "X-Trace-Id"


def error_body(
    status: int, code: str, message: str, trace_id: str, **headers
) -> JSONResponse:
    return JSONResponse(
        {"error": {"code": code, "message": message, "trace_id": trace_id}},
        status_code=status,
        headers={k.replace("_", "-"): str(v) for k, v in headers.items()},
    )


# nginx's code: the client went away, no response was sent (as `_status_of`)
CLIENT_LEFT = 499
# the server accepts any token as a method, so the label is taken from a fixed set
METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})


# 503s that are the service doing what it should, not failing: load shedding and the provider's
# outage (the provider alert's job). `not_ready` is on purpose only while the index is loading.
REFUSALS_ON_PURPOSE = frozenset({"busy", "provider_unavailable"})


def service_failure(status: int, scope: Scope, loading: bool = False) -> bool:
    """Is this response a failure of the service for the service alert (spec §11)?

    A 500, or a 503 whose error code (`scope["error_code"]`, set where the `ApiError` becomes a
    response) is not a refusal on purpose. A 503 with no code on the scope counts: unknown is a
    failure. `not_ready` is on purpose only while the index is still `loading` (compose polls
    `/healthz` while it starts); with the index loaded it means Redis is down, and with an index
    that failed to load it means the service cannot start: both count.
    """
    if status == 500:
        return True
    if status != 503:
        return False
    code = scope.get("error_code")
    if code == "not_ready":
        return not loading
    return code not in REFUSALS_ON_PURPOSE


def route_of(scope: Scope) -> str:
    """The matched route's template, or `unmatched`: never the raw path (a label must stay small).

    Starlette's router puts the route it matched on `scope["route"]` (starlette/routing.py,
    `Router.app`). FastAPI 0.165 includes a router lazily, so that route's `path` has no prefix
    (`/jobs/{job_id}`, not `/v1/jobs/{job_id}`); the full template is the `path_format` of the
    effective route context FastAPI keeps under `scope["fastapi"]` (fastapi/routing.py). That is
    not a documented interface, so the route's own path is the fallback, and a test pins the full
    template. A request no route matched, or one a middleware refused before routing, has none.
    """
    route = scope.get("route")
    if route is None:
        return "unmatched"
    context = scope.get("fastapi", {}).get("effective_route_context")
    return (
        getattr(context, "path_format", None)
        or getattr(route, "path", None)
        or "unmatched"
    )


class TraceIdMiddleware:
    """Gives every HTTP request its id, puts it on the response, turns a bug into a 500 body.

    It also observes every response (patch 40.6): `aaa_http_requests_total` and
    `aaa_http_request_seconds` count it once, and a request that wrote no line of its own (an
    admission writes one, `request_log`) gets a short JSON line. The status is the one sent
    (`http.response.start`); a client that left before any is 499 and a bug before any is the 500
    sent here, so a request is counted once, as what the client saw.
    """

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        trace_id = scope["trace_id"] = uuid.uuid4().hex
        started = False
        status: int | None = None
        began = time.perf_counter()

        async def send_with_id(message: Message) -> None:
            nonlocal started, status
            if message["type"] == "http.response.start":
                started = True
                status = message["status"]
                MutableHeaders(scope=message)[TRACE_HEADER] = trace_id
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        except ClientDisconnect:
            # the client went away: not a bug, and nobody is there to read a response
            log.info("request %s: the client disconnected", trace_id)
        except Exception:
            log.exception("unexpected error in request %s", trace_id)
            if started:  # the status line is gone: nothing honest can be sent any more
                raise
            response = error_body(
                500,
                "internal",
                "an unexpected error; the trace id names it in the service log",
                trace_id,
            )
            await response(scope, receive, send_with_id)
        finally:
            # also for a cancelled request (BaseException): no status was sent, so 499
            self._observe(scope, status or CLIENT_LEFT, time.perf_counter() - began)

    @staticmethod
    def _observe(scope: Scope, status: int, seconds: float) -> None:
        """Count the request and, without an admission's line, log it; never breaks the request."""
        trace_id = scope.get("trace_id")
        try:
            route = route_of(scope)
            method = scope.get("method", "")
            method = method if method in METHODS else "other"
            app = scope.get("app")
            res = getattr(getattr(app, "state", None), "resources", None)
        except Exception:
            log.exception("could not observe request %s", trace_id)
            return
        # each step has its own guard: one that fails does not skip the others
        if res is not None:  # None: before the lifespan has run
            try:
                res.metrics.http(route, method, status, seconds)
            except Exception:
                log.exception("could not count request %s", trace_id)
            try:
                # the service alert's window holds the API's own traffic only: `/healthz` (polled
                # every 10 s), `/metrics`, the page and 404s would dilute the share. A
                # 499, the client leaving, is not a failure.
                if route.startswith("/v1/"):
                    loading = res.index is None and not res.index_error
                    res.service_alert.window.record(
                        not service_failure(status, scope, loading)
                    )
            except Exception:
                log.exception("could not record request %s for the alert", trace_id)
        if not scope.get("request_line"):
            try:
                http_log(
                    trace_id=trace_id,
                    method=method,
                    route=route,
                    status=status,
                    ms=round(seconds * 1000),
                    key_name=scope.get("key_name"),
                )
            except Exception:
                log.exception("could not log request %s", trace_id)


# used only until the settings exist (a request cannot arrive before the lifespan has run them)
DEFAULT_MAX_BODY_BYTES = 65_536


def _max_body_bytes(scope: Scope) -> int:
    res = getattr(scope["app"].state, "resources", None)
    return DEFAULT_MAX_BODY_BYTES if res is None else res.settings.api.max_body_bytes


class BodyLimitMiddleware:
    """Refuses a request body over `max_body_bytes` (413), declared or counted."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit = _max_body_bytes(scope)

        async def refuse() -> None:
            response = error_body(
                413,
                "payload_too_large",
                f"the request body is larger than {limit} bytes",
                scope.get("trace_id", ""),
            )
            await response(scope, receive, send)

        # a number of more digits than the limit has is over it, whatever the digits: int() is
        # not asked to read thousands of them (it refuses over 4,300). What is not a plain
        # number is left to the count below.
        declared = Headers(scope=scope).get("content-length", "").lstrip("0")
        if (
            declared.isascii()
            and declared.isdigit()
            and (len(declared) > len(str(limit)) or int(declared) > limit)
        ):
            await refuse()
            return
        seen = 0
        over = False

        async def counted() -> Message:
            nonlocal seen, over
            if over:
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body", b""))
                if seen > limit:
                    # answered here, at once: the application reads no more of the body (it sees
                    # a client that left), and whatever it then sends or raises is dropped
                    over = True
                    await refuse()
            return {"type": "http.disconnect"} if over else message

        async def send_unless_refused(message: Message) -> None:
            if not over:
                await send(message)

        try:
            await self.app(scope, counted, send_unless_refused)
        except Exception:
            if not over:
                raise


def host_of(header: str) -> str:
    """The host of a `Host` header without its port, in lower case (`[::1]:8000` → `[::1]`)."""
    host = header.strip().lower()
    if host.startswith("["):  # an IPv6 literal: only a port may come after the bracket
        end = host.find("]") + 1
        rest = host[end:]
        return host[:end] if rest == "" or rest.startswith(":") else host
    return host.rsplit(":", 1)[0] if ":" in host else host


class HostCheckMiddleware:
    """Refuses a request whose `Host` is not one of the settings' `allowed_hosts` (400)."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        res = getattr(scope["app"].state, "resources", None)
        allowed = None if res is None else res.settings.allowed_hosts
        host = host_of(Headers(scope=scope).get("host", ""))
        if allowed is None or "*" in allowed or host in allowed:
            await self.app(scope, receive, send)
            return
        log.warning(
            "request %s: refused, its Host header names %r", scope.get("trace_id"), host
        )
        response = error_body(
            400,
            "invalid_host",
            "this service does not answer under that host name (ALLOWED_HOSTS)",
            scope.get("trace_id", ""),
        )
        await response(scope, receive, send)
