"""`GET /v1/stats` (patch 40.18): the counters of `/metrics` as JSON, for the page.

The page shows what the service did since it started: spend, the share of cached answers,
latency, errors, the limits. It could read `/metrics` and do the sums in the browser; they are
done here, in `Metrics.summary`, so they are tested as the counters are and a second client gets
them as well.

It needs a key, as every `/v1` route does, and is counted in the key's bucket of every route. The
numbers are the whole service's, every key together, as `/metrics` gives them to anyone without a
key; the one number of the caller's own is the share of its daily budget. They are counters of
the process: a restart starts them at zero.
"""

from fastapi import APIRouter

from src.api.deps import CallerDep, ResourcesDep
from src.api.routes.ops import read_gauges
from src.api.schemas import Stats

router = APIRouter()


@router.get("/stats")
async def stats(caller: CallerDep, res: ResourcesDep) -> Stats:
    await read_gauges(
        res
    )  # the circuit, the run slots, the jobs, the budget: as of now
    return Stats(**res.metrics.summary(key=caller.name))
