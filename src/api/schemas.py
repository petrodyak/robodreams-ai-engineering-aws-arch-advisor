"""Request and response models of the service (spec §3).

A body that does not fit gets FastAPI's own 422 with the field named, never a 500. The question's
length limit is a constant here because a Pydantic model is fixed at import; a test ties it to
`max_question_chars` of `config/api.yaml`.
"""

import math
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from src.agent.findings import not_shown
from src.mcp_server.registry import ARCH_ID, REGION_RE

MAX_QUESTION_CHARS = 4000

Question = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=MAX_QUESTION_CHARS
    ),
]


# `secrets.token_urlsafe(12)`: 16 characters, 96 random bits (step 41, design §5.1)
ConversationId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{16}$")]
# the id pattern of the registry, the same one `ReviewRequest` spells out
ArchitectureId = Annotated[str, StringConstraints(pattern=ARCH_ID)]


class AskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    question: Question
    # start a conversation with this question, or continue one (D48); neither: as before
    new_conversation: bool = False
    conversation_id: ConversationId | None = None
    # ask within this architecture of the team (patch 40.25): checked before the admission, and
    # the model gets the question with a prefix the service writes; None: the question as typed
    architecture_id: ArchitectureId | None = None

    @model_validator(mode="after")
    def _start_or_continue(self) -> "AskRequest":
        if self.new_conversation and self.conversation_id is not None:
            raise ValueError(
                "new_conversation and conversation_id together: send one of them"
            )
        return self


class Source(BaseModel):
    label: str
    title: str
    section: str
    url: str


class Usage(BaseModel):
    input_tokens: int
    output_tokens: int
    steps: int


class PendingApproval(BaseModel):
    id: int
    architecture_id: str
    best_practice: str
    severity: str
    summary: str


class StageTime(BaseModel):
    """Milliseconds of the request in one stage, summed over its calls (patch 40.18)."""

    name: str
    ms: int


class AskResponse(BaseModel):
    answer: str
    sources: list[Source]
    stop: str
    partial: bool
    cached: bool = False
    degraded: bool = False
    cached_age_s: int | None = None
    pending_approvals: list[PendingApproval] = []
    usage: Usage
    cost_usd: float
    trace_id: str
    # the token of the conversation the request started or continued, else None (D48); never
    # part of a cache entry (CACHED_FIELDS of src/api/runs.py)
    conversation_id: str | None = None
    # where this request's time went (patch 40.18): the stages of its own trace by name, and
    # `total`, the time up to this answer. Never part of a cache entry either: a hit shows the
    # stages of the request that read it. Empty in a job record stored before the patch
    stages: list[StageTime] = []


class Bound(BaseModel):
    """A quantile read from a histogram: at most `s` seconds; with `over`, more than `s`."""

    s: float
    over: bool = False


class StatsEfficiency(BaseModel):
    spend_usd: float
    avg_cost_usd: (
        float | None
    )  # per answer, cached ones included; None before the first
    cache_hit_rate: float | None  # cached answers among the answers to questions
    tokens_in: int
    tokens_out: int


class StatsSpeed(BaseModel):
    # a request's duration, from its admission; a 429 rate_limited has none (no trace)
    p50: Bound | None
    p95: Bound | None
    avg_ttft_s: float | None  # to the first token of a streamed answer
    avg_model_s: float | None  # one model call
    avg_embed_s: float | None  # the three parts of one search_corpus call
    avg_retrieve_s: float | None
    avg_rerank_s: float | None


class StatsReliability(BaseModel):
    # questions and reviews that reached the admission, refused ones included (a 429
    # rate_limited too); a refused key (401) and a body that does not fit (422) never do
    requests: int
    answered: int  # of them, ended with an answer (200)
    server_failures: (
        int  # of them, a 500 or a 503 other than busy and provider_unavailable
    )
    provider_errors: int  # model calls that failed after their retries
    model_retries: int  # attempts past the first, of the calls that returned
    degraded: dict[str, int]  # outage decisions: partial, cached, unavailable
    circuit: Literal["closed", "open"]
    stops: dict[str, int]  # answers by stop reason
    not_found: int  # answers after searches that found nothing relevant


class StatsLimits(BaseModel):
    guardrail_blocks: int
    rejections: dict[str, int]  # rate_limited, budget_exhausted, busy
    # of the caller's key, today; None: never read since the process started (a failed read
    # after a good one keeps the share of that one)
    budget_used_share: float | None
    budget_used_share_total: float | None  # of the service's daily cap over all keys
    runs_running: int
    runs_waiting: int
    jobs_queued: int
    jobs_running: int


class Stats(BaseModel):
    """`GET /v1/stats`: the counters of `/metrics` since the process started (patch 40.18)."""

    efficiency: StatsEfficiency
    speed: StatsSpeed
    reliability: StatsReliability
    limits: StatsLimits


def _one_shown_line(value: str) -> str:
    # the reason is stored, read by the model and shown in the report of a write: a line break or
    # a control character in it could pass for the code's own line (review of patch 34.1)
    if not_shown(value):
        raise ValueError("the reason must be one line without control characters")
    return value


Reason = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=300),
    AfterValidator(_one_shown_line),
]


class Decision(BaseModel):
    """`POST /v1/approvals/{id}`: a person's decision on one proposed finding (spec §9)."""

    model_config = ConfigDict(extra="forbid")

    decision: Literal["approve", "reject"]
    reason: Reason | None = None

    @model_validator(mode="after")
    def _a_reject_has_a_reason(self) -> "Decision":
        # the HW 3 rejection stores why (rejections.reason is NOT NULL): the next review reads it
        if self.decision == "reject" and self.reason is None:
            raise ValueError("a reject needs a reason")
        return self


class ReviewRequest(BaseModel):
    """`POST /v1/reviews`: the architecture to review, by the id pattern of the registry."""

    model_config = ConfigDict(extra="forbid", strict=True)

    architecture_id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{2,39}$")


# an architecture added or changed over the API (patch 40.13, design §5.2) ----------------------
# Stricter than the registry's `Architecture`: the same fields and types, with limits that fit
# `max_body_bytes` (a body at every limit is about 45 KB of ASCII). `id`, `team` and `updated` are
# the server's, so a body that names one is a 422.


def _text(max_length: int) -> Any:
    return Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=max_length),
    ]


SettingKey = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,39}$")]
MAX_SETTING_CHARS = 100
MAX_SETTING_NUMBER = 10**15  # more digits than any setting of the registry has


def _short_value(value: object) -> object:
    # after the union, not inside it: a union names its first member ("….bool: Input should be a
    # valid boolean") for a value that is only too long or too large
    if isinstance(value, str) and len(value) > MAX_SETTING_CHARS:
        raise ValueError(f"a text value has at most {MAX_SETTING_CHARS} characters")
    # json.loads reads Infinity and NaN, which no JSON writer stores (final review, 09.12)
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("a number is finite")
    number = isinstance(value, int | float) and not isinstance(value, bool)
    if number and abs(value) > MAX_SETTING_NUMBER:
        raise ValueError(f"a number is at most {MAX_SETTING_NUMBER} in size")
    return value


SettingValue = Annotated[bool | int | float | str, AfterValidator(_short_value)]


class NfrBody(BaseModel):
    """The registry's `Nfr`, with the type each number was sent with and a range it can have."""

    model_config = ConfigDict(extra="forbid", strict=True)

    rpo_minutes: int = Field(ge=0, le=10**6)
    rto_minutes: int = Field(ge=0, le=10**6)
    availability: float = Field(gt=0, le=100, allow_inf_nan=False)
    budget_usd_month: int = Field(ge=0, le=10**9)


class ComponentBody(BaseModel):
    # strict: a setting keeps the JSON type it was sent with (true is no 1, "2" is no 2)
    model_config = ConfigDict(extra="forbid", strict=True)

    service: _text(100)
    purpose: _text(300)
    settings: dict[SettingKey, SettingValue] = Field(max_length=20)


class ArchitectureBody(BaseModel):
    """`PUT /v1/architectures/{id}`: what a person writes of an architecture."""

    model_config = ConfigDict(extra="forbid", strict=True)

    name: _text(100)
    description: _text(2000)
    region: str = Field(pattern=REGION_RE)
    components: list[ComponentBody] = Field(min_length=1, max_length=12)
    nfr: NfrBody
