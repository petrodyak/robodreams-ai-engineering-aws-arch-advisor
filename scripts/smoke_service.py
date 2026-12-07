"""Smoke check of a running service, free of charge (step 39; spec §15, §17).

    python3 scripts/smoke_service.py [BASE_URL]        # default http://127.0.0.1:8000

What a clean clone started from `.env.example` must do: answer `/healthz` with the index ready,
serve the page and `/docs`, answer `/metrics`, list the demo team's architectures through the MCP
server, and, with no model key, refuse a question with 503 `not_configured`. With a model key set
(`/healthz` says `configured`) the question is not sent: it would be a paid run. CI runs this
against `docker compose up` (`.github/workflows/image.yml`); the README's clean-clone check runs
it against `make serve`. Standard library only, so it runs with any Python 3 on the host.
A check that cannot reach the service, or gets a body it cannot read, is a FAIL line, not a crash.
"""

import json
import sys
import urllib.error
import urllib.request

TIMEOUT_S = 30


def fetch(base: str, path: str, body: dict | None = None) -> tuple[int, dict, str]:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        base + path, data=data, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:
            return response.status, dict(response.headers), response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers), error.read().decode()


def error_code(text: str) -> str | None:
    error = json.loads(text).get("error")
    return error.get("code") if isinstance(error, dict) else None


def check_health(base: str) -> tuple[bool, str, str]:
    status, _, text = fetch(base, "/healthz")
    health = json.loads(text)
    ok = (
        status == 200 and health.get("index") == "ready" and health.get("redis") == "ok"
    )
    return ok, f"{status} {text[:200]}", health.get("model", "")


def check_page(base: str) -> tuple[bool, str]:
    status, headers, text = fetch(base, "/")
    csp = {k.lower(): v for k, v in headers.items()}.get("content-security-policy", "")
    ok = status == 200 and "AWS Architecture Advisor" in text and "sha256-" in csp
    return ok, f"{status}, policy {'set' if csp else 'missing'}"


def check_docs(base: str) -> tuple[bool, str]:
    status, _, _ = fetch(base, "/docs")
    return status == 200, str(status)


def check_metrics(base: str) -> tuple[bool, str]:
    status, _, text = fetch(base, "/metrics")
    return status == 200 and "aaa_" in text, str(status)


def check_architectures(base: str) -> tuple[bool, str]:
    status, _, text = fetch(base, "/v1/architectures")
    names = [
        a.get("architecture_id") for a in json.loads(text).get("architectures", [])
    ]
    return status == 200 and bool(names), f"{status} {names}"


def check_ask_refused(base: str) -> tuple[bool, str]:
    status, _, text = fetch(
        base, "/v1/ask", {"question": "How should I back up an Amazon S3 data lake?"}
    )
    code = error_code(text)
    return (status, code) == (503, "not_configured"), f"{status} {code}"


def run(name: str, check, *args) -> tuple[bool, str]:
    try:
        ok, detail = check(*args)
    except (
        OSError,
        ValueError,
        AttributeError,
    ) as error:  # unreachable, or not the JSON expected
        ok, detail = False, f"{type(error).__name__}: {error}"
    print(f"{'ok  ' if ok else 'FAIL'} {name} ({detail})")
    return ok


def main() -> int:
    base = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")
    results = []
    model = ""
    try:
        ok, detail, model = check_health(base)
    except (OSError, ValueError, AttributeError) as error:
        ok, detail = False, f"{type(error).__name__}: {error}"
    print(
        f"{'ok  ' if ok else 'FAIL'} /healthz: index ready, Redis up (model: {model or '?'}; {detail})"
    )
    results.append(ok)
    results.append(run("/: the page with its policy", check_page, base))
    results.append(run("/docs: the OpenAPI page", check_docs, base))
    results.append(run("/metrics", check_metrics, base))
    results.append(
        run("/v1/architectures: the demo team's, over MCP", check_architectures, base)
    )
    if model == "configured":
        print("skip /v1/ask: a model key is set, and a question would be a paid run")
    else:
        results.append(
            run(
                "/v1/ask without a model key: 503 not_configured",
                check_ask_refused,
                base,
            )
        )
    failed = results.count(False)
    print(f"{failed} of the checks failed" if failed else "all checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
