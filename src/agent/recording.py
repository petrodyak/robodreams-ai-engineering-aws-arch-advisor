"""What the person is told about `record_finding` in a request: built by code from the tool log
(patch 34.1).

The lecturer's feedback on HW 3: "a direct request to record a finding may be skipped silently". Before
this patch the report of a write was the model's prose (rule 8 of the system prompt), and three paths
lost it: the model answered without calling the tool, the critic's retry rewrote the answer without
the sentence (F61, t29 of run 3), and a tool call in the wrap-up response was never run. The side
effect is gated in code (ADR-0010); its report is now code too, in the way `partial_result` is.

`AgentSession` appends `recording_report` to the answer after the critic, so a retry cannot remove
it. The block is there when the tool was called or cut, when the user's message has a word of
recording (`asks_to_record`, the wide net), or when the model's own text says something was recorded
(`claims_a_record`): after "say so if you want one recorded", the reply "yes, go ahead" has no such
word, and the model's "Recorded." without a call must not stand alone. Every other answer is
unchanged.

What the block is made of (review of patch 34.1): only the code's words, ids that match their
pattern, and values put on one line. A rejection reason or a tool argument can therefore not start a
line that reads as the code's, and a copy of the header written by the model is renamed (`disown`).
Both nets read words, not intent; what they miss is in F79.
"""

import re
from collections.abc import Sequence
from typing import Any

from src.agent.findings import ARCH_PATTERN, BP_PATTERN, normalize_bp, one_line
from src.agent.loop import BUDGET_USED

TOOL = "record_finding"
HEAD = "Recording, from the tool log"
# what a copy of the header in the model's text becomes: the header is the code's alone
MODEL_HEAD = "Recording, in the model's words"
NOTHING = f"{HEAD}: nothing was recorded in this request ({TOOL} was not called)."
OVER_THE_CAP = (
    f"not recorded: the limit of {TOOL} calls for one request was reached; "
    "ask again to record it"
)
NO_BP = "a finding without a valid best-practice id"
NO_ARCH = "an unnamed architecture"
MAX_REASON_CHARS = (
    200  # of a refusal that carries no line of its own (an argument error)
)

# The model's text says that something was written or proposed. A sentence that says the opposite
# ("was not recorded") matches too: the block then says the same thing, from the log.
_CLAIMS = re.compile(
    r"\b(?:recorded|reopened)\b|\b(?:finding|approval) #\d+", re.IGNORECASE
)
_HEAD = re.compile(re.escape(HEAD), re.IGNORECASE)


def claims_a_record(answer: str) -> bool:
    return _CLAIMS.search(answer) is not None


def disown(answer: str) -> tuple[str, bool]:
    """The model's text with a copy of the code's header renamed, and whether there was one.

    The block is kept in the history, so in a chat the model sees it and may write its own. A reader
    must be able to tell the two apart: the code's block is the one under the unchanged header.
    """
    text = _HEAD.sub(MODEL_HEAD, answer)
    return text, text != answer


def _subject(tool_input: dict) -> str:
    # the model's arguments as it sent them: a call that failed validation never had them checked,
    # so an id is printed only when it is one
    bp = normalize_bp(str(tool_input.get("best_practice") or ""))
    arch = str(tool_input.get("architecture_id") or "")
    return (
        f"{bp if BP_PATTERN.fullmatch(bp) else NO_BP} on "
        f"{arch if ARCH_PATTERN.fullmatch(arch) else NO_ARCH}"
    )


def _what(outcome: Any) -> str:
    data = outcome.data or {}
    status = data.get("status")
    if status == "recorded":
        return f"recorded as finding #{data.get('finding_id')}"
    if status == "reopened":
        return f"reopened as finding #{data.get('finding_id')}"
    if status == "already_open":
        return f"{outcome.text}, nothing was written"
    if status == "pending":
        return (
            f"proposed as approval #{data.get('approval_id')}; it is recorded when a person "
            "approves it"
        )
    if "report" in data:
        return data["report"]
    if outcome.text.startswith(BUDGET_USED):
        return OVER_THE_CAP
    reason = outcome.text.removeprefix("NOT DONE: ").removeprefix("ERROR: ")
    return f"not recorded: {reason[:MAX_REASON_CHARS]}"


def recording_report(
    calls: Sequence[Any],
    dropped: Sequence[tuple[str, dict]] = (),
    *,
    stop: str = "answer",
    asked: bool = False,
) -> str:
    """The lines for this request's `record_finding` calls, or "" when there is nothing to say.

    `calls` are the loop's `CallRecord`s, `dropped` the (name, input) pairs of tool calls the model
    asked for that never ran, `stop` why the request ended, `asked` whether anything says the request
    is about recording (the user's message or the model's text).
    """
    said = [f"{_subject(c.input)}: {_what(c.outcome)}" for c in calls if c.name == TOOL]
    said += [
        f"{_subject(tool_input)}: not run: the request stopped ({stop}) before this call"
        for name, tool_input in dropped
        if name == TOOL
    ]
    if said:
        # one call, one line: whatever a reason or an error text carries stays inside its line
        return "\n".join(
            [
                f"{HEAD} (nothing else was recorded in this request):",
                *(f"- {one_line(line)}" for line in said),
            ]
        )
    return NOTHING if asked else ""
