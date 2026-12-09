"""The answer cache in Redis (spec §8 "Cache").

- **The key** is a sha256 of everything that makes an answer what it is: the team, the question
  (case and whitespace do not count), the model and its effort, the prompt and tool versions, `k`,
  the indexed corpus, the team's architecture files, its memory seed and the team's state version.
  A change to any of them is a miss, never a stale answer of another configuration. The key names
  no question, so `KEYS aaa:cache:*` shows no user text.
- **The state version** (`aaa:state:<team>`) is bumped when a team's state is rebuilt (the sandbox
  at every start, D47): the answers made over the old state stop matching.
- **An entry** is `{"at", "body"}` kept for `ttl_s + stale_s`. Within `ttl_s` it is a hit; after
  it, only a caller that allows stale answers gets it (the degraded mode of step 36), marked stale.
  The body is the response's `CACHED_FIELDS` (src/api/runs.py) and, kept out of the response, the
  run's `labels` (label → chunk id) and `architectures` (id → hash, the last read last): what a
  hit that starts a conversation writes into its new session (format 2, step 41, design §5.3).
  The key holds the team's architecture-files hash, so the stored hashes are the current files'.
- **What is cached** (`cacheable`): a complete answer only. A partial run, an error, a run that
  called a tool with a side effect, or a run with faults injected is never stored: each depends on
  something the key does not hold.
- An error here (Redis, an unreadable file, an entry of another shape) is the caller's to log and
  turn into a miss: the cache is an optimisation, the request goes on. `CACHE_FORMAT` is in the
  key, so a change of the entry's shape is a miss, not an error.
"""

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.agent.config import AgentConfig
from src.api.limits import PREFIX
from src.mcp_server.registry import REGISTRY
from src.rag.index import Index

# raised when the stored entry or its body changes shape: old entries then stop matching
# (2: the body also holds the run's labels and architectures, step 41)
CACHE_FORMAT = 2

if TYPE_CHECKING:
    from src.api.runs import AgentRun
    from src.api.settings import Settings


def normalise(question: str) -> str:
    """Inner whitespace to one space, ends stripped, lower case."""
    return " ".join(question.split()).lower()


def team_files_hash(
    team: str, registry: Path = REGISTRY, added: Path | None = None
) -> str:
    """The sha256 over the sorted (name, bytes) of the team's architecture files.

    `added` (patch 40.13): the folder of architectures added over the API. Its files of the team
    follow a separator, so a write moves every cache key of the team; with none the value is the
    one before the patch.
    """
    digest = hashlib.sha256()
    for path in sorted((registry / team).glob("*.json")):
        digest.update(path.name.encode() + b"\0" + path.read_bytes() + b"\0")
    extra = sorted((added / team).glob("*.json")) if added is not None else []
    if extra:
        digest.update(b"\0added\0")
        for path in extra:
            digest.update(path.name.encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


def corpus_hash(index: Index) -> str:
    """The sha256 over the chunk ids and texts in index order (the overlay changes it)."""
    digest = hashlib.sha256()
    for chunk in index.chunks:
        digest.update(chunk.chunk_id.encode() + b"\0" + chunk.text.encode() + b"\0")
    return digest.hexdigest()


def cache_key(
    *,
    team: str,
    question: str,
    agent: AgentConfig,
    corpus_hash: str,
    files_hash: str,
    seed_hash: str,
    state_version: int,
) -> str:
    parts = [
        CACHE_FORMAT,
        team,
        normalise(question),
        agent.model,
        agent.effort,
        agent.prompt_version,
        agent.tools_version,
        agent.k,
        corpus_hash,
        files_hash,
        seed_hash,
        state_version,
    ]
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def _state_key(team: str) -> str:
    return f"{PREFIX}state:{team}"


async def state_version(redis: Any, team: str) -> int:
    return int(await redis.get(_state_key(team)) or 0)


async def bump_state(redis: Any, team: str) -> int:
    return int(await redis.incr(_state_key(team)))


@dataclass
class CachedAnswer:
    body: dict
    age_s: int
    stale: bool


class AnswerCache:
    def __init__(self, redis: Any, *, ttl_s: int, stale_s: int):
        self.redis = redis
        self.ttl_s = ttl_s
        self.stale_s = stale_s

    async def get(
        self, key: str, *, allow_stale: bool = False, now: float
    ) -> CachedAnswer | None:
        raw = await self.redis.get(f"{PREFIX}cache:{key}")
        if raw is None:
            return None
        entry = json.loads(raw)
        age = now - entry["at"]
        stale = age > self.ttl_s
        if stale and not allow_stale:
            return None
        return CachedAnswer(body=entry["body"], age_s=max(0, int(age)), stale=stale)

    async def put(self, key: str, body: dict, *, now: float) -> None:
        entry = json.dumps({"at": now, "body": body})
        await self.redis.set(
            f"{PREFIX}cache:{key}", entry, ex=self.ttl_s + self.stale_s
        )


def cacheable(run: "AgentRun", settings: "Settings") -> bool:
    result = run.result
    return (
        settings.cache_enabled
        and result.stop == "answer"
        and not result.partial
        and not run.wrote
        and not settings.faults
    )
