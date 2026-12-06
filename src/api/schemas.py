"""Request and response models of the service (spec §3).

A body that does not fit gets FastAPI's own 422 with the field named, never a 500. The question's
length limit is a constant here because a Pydantic model is fixed at import; a test ties it to
`max_question_chars` of `config/api.yaml`.
"""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints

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
