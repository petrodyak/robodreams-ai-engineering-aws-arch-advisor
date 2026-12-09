"""`config/api.yaml` and the environment → `Settings`, read once at start-up (spec §7, §15).

- A setting that would make the service wrong is refused at start-up with `ValueError`: a malformed
  `API_KEYS` entry, a duplicate key name, a team with no folder under `architectures/`, a
  `DEMO_KEY_NAME` that names no key. A missing `API_KEYS` is an empty table (every `/v1/*` call is a
  401); a missing or empty `DEMO_KEY_NAME` is demo mode off.
- A `key_limits` name that names no key is only a warning: the shipped file names `demo` and
  `bench`, and a deployment may have neither.
- Of `ANTHROPIC_API_KEY` only its presence is read: the SDK reads the key itself.
- The example keys of `.env.example` next to a model key are a warning that names them (patch
  40.2): they are in a public repository, and `cp .env.example .env` plus a model key is the
  README's quick start. A warning and not a refusal, so that quick start keeps working; the port
  is published on 127.0.0.1 only (`compose.yaml`).
- `VAR_DIR` replaces `var_dir` of `config/api.yaml` (the team databases and approvals), `~` expanded.
  A checkout inside a folder a sync client watches (OneDrive) needs it: the client moved an open
  SQLite file away, and SQLite then refuses every write (F75). Empty = the value of the file.
- A value that cannot work is refused at start-up with a `ValidationError` that names the field
  (patch 40.4, F103): `daily_usd: 0` was a division by zero in `/metrics`, `max_concurrent_runs:
  0` refused every request as `busy`. Each field has its range below.
"""

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.agent.config import AgentConfig, load_agent_config
from src.agent.faults import Fault, parse_faults
from src.api.auth import KeyTable
from src.mcp_server.registry import REGISTRY

# the folder of architectures added over the API, under var_dir (patch 40.13, ADR-0020)
ADDED_DIR = "architectures"

log = logging.getLogger("src.api")

DEFAULT_REDIS_URL = "redis://localhost:6379/0"
# what every key of `.env.example` contains, and no key of one's own should
EXAMPLE_KEY_MARK = "replace-me"


def example_key_names(spec: str) -> list[str]:
    """The names of the `API_KEYS` entries whose key is an example of `.env.example`.

    Read from the text, after `KeyTable.parse` has accepted it: the table keeps only digests.
    """
    names = []
    for item in filter(None, (p.strip() for p in spec.split(","))):
        name, key, _team = (p.strip() for p in item.split(":"))
        if EXAMPLE_KEY_MARK in key:
            names.append(name)
    return names


class KeyLimits(BaseModel):
    model_config = ConfigDict(extra="forbid")

    requests_per_minute: int = Field(ge=1)
    daily_usd: float = Field(gt=0)
    # what one key may hold of the service's slots at once (patch 40.4, S7c): the benchmark's
    # key holds four requests in flight, so its entry in config/api.yaml says 4
    max_runs: int = Field(default=2, ge=1)
    max_jobs: int = Field(default=1, ge=1)


class ApiConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    default_limits: KeyLimits
    key_limits: dict[str, KeyLimits]
    # every route with a key, a minute (patch 40.4, S7b); /v1/ask and /v1/reviews keep their own
    requests_per_minute_all: int = Field(ge=1)
    # refused keys a minute from one client host, then 429 in place of 401
    failed_keys_per_minute: int = Field(ge=1)
    # what all keys together may spend in a UTC day (patch 40.4, P14)
    daily_usd_total: float = Field(gt=0)
    # what a request cancelled after its run started settles at least (patch 40.4, F95)
    cancelled_call_usd: float = Field(ge=0)
    cache_ttl_s: int = Field(ge=0)
    cache_stale_s: int = Field(ge=0)
    ask_max_seconds: float = Field(gt=0)
    max_question_chars: int = Field(ge=1)
    max_body_bytes: int = Field(ge=1)
    # the exchanges a conversation may hold (step 41, D48): the next turn is 409 conversation_full
    max_conversation_turns: int = Field(ge=1)
    # the architectures a team may add over the API (patch 40.13)
    max_added_architectures: int = Field(ge=1)
    max_concurrent_runs: int = Field(ge=1)
    run_wait_s: float = Field(ge=0)
    max_concurrent_jobs: int = Field(ge=1)
    job_ttl_s: int = Field(ge=1)
    circuit_failures: int = Field(ge=1)
    circuit_open_s: int = Field(ge=1)
    alert_window_s: int = Field(ge=1)
    alert_min_calls: int = Field(ge=1)
    alert_failure_share: float = Field(gt=0, le=1)
    alert_every_s: int = Field(ge=1)
    # the service alert (patch 40.6.5): the share of failed /v1 responses (500; 503 except busy, provider_unavailable and not_ready while loading)
    alert_error_share: float = Field(gt=0, le=1)
    alert_min_requests: int = Field(ge=1)
    var_dir: Path

    @model_validator(mode="after")
    def _alert_within_its_window(self) -> "ApiConfig":
        if self.alert_every_s > self.alert_window_s:
            raise ValueError(
                f"alert_every_s ({self.alert_every_s}) is longer than alert_window_s "
                f"({self.alert_window_s}): the alert would miss whole windows"
            )
        return self


# what `make serve` and compose.yaml are reached by: the port is published on this machine only
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "[::1]"})


def parse_hosts(spec: str) -> frozenset[str]:
    """`ALLOWED_HOSTS`: names separated by commas, without a port; empty means the local names."""
    names = {name.strip().lower() for name in spec.split(",")}
    names.discard("")
    return frozenset(names) or LOCAL_HOSTS


@dataclass(frozen=True)
class Settings:
    api: ApiConfig
    agent: AgentConfig
    keys: KeyTable
    demo_key_name: str | None
    ui_enabled: bool
    redis_url: str
    alert_webhook_url: str | None
    model_configured: bool
    faults: list[Fault]
    overlay: bool
    cache_enabled: bool
    # the names a request may carry in its Host header (patch 40.3); "*" is any
    allowed_hosts: frozenset[str] = LOCAL_HOSTS

    def limits_for(self, name: str) -> KeyLimits:
        return self.api.key_limits.get(name, self.api.default_limits)

    @property
    def added_registry(self) -> Path:
        """The folder of added architectures, absolute: the MCP server runs from the repository
        root and refuses a relative `ADDED_REGISTRY` (patch 40.13)."""
        return (self.api.var_dir / ADDED_DIR).resolve()

    @property
    def sandbox_team(self) -> str | None:
        """The demo key's team (spec D47), or None with demo mode off."""
        if not self.demo_key_name:
            return None
        caller = self.keys.by_name(self.demo_key_name)
        return caller.team if caller else None


def load_settings(
    env: Mapping[str, str] = os.environ,
    *,
    api_path: Path = Path("config/api.yaml"),
    agent_path: Path = Path("config/agent.yaml"),
    registry: Path = REGISTRY,
) -> Settings:
    api = ApiConfig.model_validate(yaml.safe_load(api_path.read_text(encoding="utf-8")))
    var_dir = env.get("VAR_DIR", "").strip()
    if var_dir:
        api = api.model_copy(update={"var_dir": Path(var_dir).expanduser()})
    keys = KeyTable.parse(env.get("API_KEYS", ""))
    for team in sorted(keys.teams):
        if not (registry / team).is_dir():
            raise ValueError(
                f"API_KEYS binds a key to the team {team!r}, which has no folder in {registry}"
            )
    demo = env.get("DEMO_KEY_NAME", "").strip() or None
    if demo is not None and keys.by_name(demo) is None:
        raise ValueError(f"DEMO_KEY_NAME {demo!r} names no key in API_KEYS")
    for name in sorted(set(api.key_limits) - set(keys.names)):
        log.warning(
            "config/api.yaml has limits for the key %r, which API_KEYS does not list",
            name,
        )
    model_configured = bool(env.get("ANTHROPIC_API_KEY", ""))
    examples = example_key_names(env.get("API_KEYS", ""))
    if model_configured and examples:
        log.warning(
            "API_KEYS still holds the public example key of %s next to a model key: whoever "
            "reaches the port can spend it. Before the port is published, replace them in .env "
            "and empty DEMO_KEY_NAME (in demo mode a request needs no key at all)",
            ", ".join(repr(name) for name in examples),
        )
    return Settings(
        api=api,
        agent=load_agent_config(agent_path),
        keys=keys,
        demo_key_name=demo,
        ui_enabled=env.get("UI_ENABLED", "") == "1",
        redis_url=env.get("REDIS_URL", "") or DEFAULT_REDIS_URL,
        alert_webhook_url=env.get("ALERT_WEBHOOK_URL", "") or None,
        model_configured=model_configured,
        faults=parse_faults(env.get("FAULTS", "")),
        overlay=env.get("OVERLAY", "") == "adversarial",
        cache_enabled=env.get("CACHE", "").lower() != "off",
        allowed_hosts=parse_hosts(env.get("ALLOWED_HOSTS", "")),
    )
