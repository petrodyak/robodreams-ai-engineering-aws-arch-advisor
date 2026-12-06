"""The one error of the service (spec §3 "Errors").

Every refusal is an `ApiError`; the application turns it into
`{"error": {"code", "message", "trace_id"}}` with its status, and a `Retry-After` header when
`retry_after` is set (429 and 503, except `not_configured`).
"""


class ApiError(Exception):
    def __init__(
        self, status: int, code: str, message: str, *, retry_after: int | None = None
    ):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.retry_after = retry_after
