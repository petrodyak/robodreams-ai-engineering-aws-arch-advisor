"""Request and response models of the service (spec §3).

A body that does not fit gets FastAPI's own 422 with the field named, never a 500. The question's
length limit is a constant here because a Pydantic model is fixed at import; a test ties it to
`max_question_chars` of `config/api.yaml`.
"""

from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

MAX_QUESTION_CHARS = 4000

Question = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=MAX_QUESTION_CHARS
    ),
]


class AskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    question: Question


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


Reason = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)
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
