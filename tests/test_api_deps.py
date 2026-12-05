"""The packages of the HW 4 service are installed and usable (step 29, spec D44).

The first test fails until the runtime and dev packages are added; the second proves that
pytest runs `async def` tests on an event loop (pytest-asyncio, `asyncio_mode = "auto"`),
which every asynchronous test from step 30 on relies on.
"""

import asyncio


def test_the_service_packages_import():
    import fakeredis  # noqa: F401
    import fastapi  # noqa: F401
    import httpx  # noqa: F401
    import prometheus_client  # noqa: F401
    import redis.asyncio  # noqa: F401
    import uvicorn  # noqa: F401
    from fastapi.sse import EventSourceResponse, ServerSentEvent  # noqa: F401


async def test_an_async_test_runs_on_an_event_loop():
    assert asyncio.get_running_loop().is_running()
