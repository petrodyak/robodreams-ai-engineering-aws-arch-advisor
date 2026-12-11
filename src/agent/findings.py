"""`record_finding`: the agent's one side effect, gated in code (spec §8, D13, D23, ADR-0010).

Order of checks, cheapest first, so a refusal or a repeat never reaches the person:

1. arguments: `null` severity / best practice (the strict-mode way to say "unknown"), the id pattern,
   the id occurs in the corpus, the source is a label of this session, the source is a current
   document, the architecture was read in this session;
2. a rejection of this best practice for this architecture version (Task 24.4);
3. a row that already exists and is open: `already open since <date>`, no question;
4. the person's earlier word for the same pillar of this version (patch 34.1): a rejection of another
   best practice, or a "no" at the `[y/N]` prompt in this session. The same gap has neighbour ids
   (a missing backup is REL09-BP01 and REL13-BP02), so the id alone does not carry the person's
   decision. The call passes only when the user's message of this request asks to record and
   names the id, as whole text (the idea of the `remember` gate, D24); a "no" also closes its
   pillar for the rest of the request it was given in, whatever the message names, and a later
   confirmed write in the pillar takes the "no" back. The gate works by pillar, so the same gap
   filed under an id of another pillar is not caught (F77), and it reads words, not intent:
   "do not record REL13-BP02" names the id too, and the call then reaches the person;
5. the guard: `read_only` never writes, `confirm` asks the person, `auto` (tests only) writes;
6. the write: insert, or reopen a resolved row, in one transaction (`Store.insert_or_reopen_finding`).

HW 4 (spec §9, ADR-0016): with autonomy `queue` (the service's), steps 1-4 run unchanged and steps 5-6
are replaced by `propose`: the validated row goes to the team's approval queue, and the model reads
`PENDING`. A person's decision over the API makes the write.

A refusal that rests on the person's word or on the mode, and the lost connection after a write,
carry `data["report"]`: the line the code shows the person about this call (`recording_report` in
`recording.py`). Any other refusal (an argument error, an unknown label) gets its line from the
first line of its text there. Either way the report of a write does not depend on the model's words
(patch 34.1). A report names no "you": over the API the person who rejected may be another holder
of the team's key.

The pillar is derived from the id, not sent by the model (ADR-0002). The `duplicate` fault commits the
write and then reports a dropped connection; the tool is never retried automatically, and a second
call meets the `UNIQUE` key.
"""

import hashlib
import json
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.agent.faults import ConnectionDropped, Fault, faults_for
from src.agent.store import FindingRow, Store
from src.agent.tools import ToolEntry, ToolOutcome

Confirm = Callable[[str, dict], bool]

# spec §8 (amended 25.11): 3-7 letters, so GENSEC01-BP01 and MLCOST04-BP02 pass
BP_PATTERN = re.compile(r"^[A-Z]{3,7}\d{2}-BP\d{2}$")
ARCH_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{2,39}$")
# the last letters of an id's prefix name its pillar (REL09 → Reliability, GENSEC01 → Security)
PILLARS = {
    "OPS": "Operational Excellence",
    "SEC": "Security",
    "REL": "Reliability",
    "PERF": "Performance Efficiency",
    "COST": "Cost Optimization",
    "SUS": "Sustainability",
}
NOT_CONFIRMED = "NOT DONE: the person did not confirm; do not retry"
READ_ONLY = "NOT DONE: recording is switched off (autonomy read_only); report the finding in the answer"
PENDING = (
    "PENDING: the finding is proposed as approval #{id} and waits for a person; "
    "do not call record_finding again for it"
)


# Unicode categories a terminal does not show as a glyph or a space: control, format, line and
# paragraph separators, surrogates, private use, unassigned
_NOT_SHOWN = {"Cc", "Cf", "Zl", "Zp", "Cs", "Co", "Cn"}


def not_shown(value: str) -> list[str]:
    """The characters of `value` that a terminal does not show as a glyph or a space, sorted."""
    return sorted({c for c in value if unicodedata.category(c) in _NOT_SHOWN})


def one_line(value: str) -> str:
    """`value` as one line of shown text: a line break or a control character becomes a space.

    For text the code prints next to its own words (the report of a write): a value from a
    person or the model must not start a line that reads as the code's (review of patch 34.1).
    """
    shown = (" " if unicodedata.category(c) in _NOT_SHOWN else c for c in value)
    return " ".join("".join(shown).split())


# The person's word for a write (patch 34.1). `asks_to_record` is the wide net: "record ..." in
# English and the Ukrainian verbs a user of this chat writes (the answer is English, the question
# need not be), nouns included ("an alias record"). It decides whether the answer gets the code's
# report, where a miss is a silent skip and a false hit costs one true line (F79).
_ASKS = re.compile(r"\brecord|запи[сш]|занес|зафікс", re.IGNORECASE)
# `requests_a_record` is the narrow one: the verb with what follows it ("record it", "record the
# finding", "record REL09-BP01"), not the noun ("an alias record", "DNS records", "DNS-запис").
# It decides what the answer cache skips, where a false hit costs a paid run on every repeat.
_REQUESTS = re.compile(
    r"\brecord\s+(?:(?:it|this|that|these|those|them|the|a|an|all|both|each|every|any|one|"
    r"my|our|finding|findings|number|[a-z]{3,7}\d{2}-bp\d{2})\b|#|\d)"
    r"|запиш|записат|занес|зафікс",
    re.IGNORECASE,
)


def asks_to_record(text: str) -> bool:
    return _ASKS.search(text) is not None


def requests_a_record(text: str) -> bool:
    return _REQUESTS.search(text) is not None


class RecordFindingArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    architecture_id: str = Field(pattern=ARCH_PATTERN.pattern)
    best_practice: str | None
    severity: Literal["high", "medium", "low"] | None
    summary: str = Field(min_length=1, max_length=300)
    source: str

    @field_validator("summary")
    @classmethod
    def _printable(cls, value: str) -> str:
        # The summary is shown at the [y/N] prompt and stored. A control or format character (ESC,
        # CR, a line break, a zero-width space, a right-to-left override) could make the terminal
        # show other text than the row that is written, so it is refused in code; strict tool
        # schemas carry no such pattern (patch 25.1). Spaces of any width are ordinary text.
        bad = not_shown(value)
        if bad:
            codes = ", ".join(f"U+{ord(c):04X}" for c in bad)
            raise ValueError(
                f"summary must be one line without control characters (found {codes})"
            )
        return value


def normalize_bp(raw: str) -> str:
    """` rel09-bp01. `, `[REL09-BP01]`, `"rel09-bp01"` → `REL09-BP01`: trimmed, punctuation, brackets
    and quotes off, upper case."""
    return (
        raw.strip()
        .strip("[](){}\"'`")
        .rstrip(".,;:!?")
        .strip("[](){}\"'`")
        .strip()
        .upper()
    )


def pillar_of(best_practice: str) -> str:
    letters = re.match(r"[A-Z]+", best_practice)
    if letters:
        for suffix, pillar in PILLARS.items():
            if letters.group().endswith(suffix):
                return pillar
    raise ValueError(f"no pillar for {best_practice}")


def names(best_practice: str, text: str) -> bool:
    """The id occurs in `text` as a whole id, case-insensitive: `REL13-BP02`, not `REL13-BP021`."""
    return (
        re.search(
            rf"(?<![\w-]){re.escape(best_practice)}(?![\w-])", text, re.IGNORECASE
        )
        is not None
    )


def _pillar_or_none(best_practice: str) -> str | None:
    try:
        return pillar_of(best_practice)
    except ValueError:
        return None


def canonical_hash(doc: dict) -> str:
    """sha256 of the sorted-key JSON without `updated`: formatting or a new date is the same version."""
    body = {k: v for k, v in doc.items() if k != "updated"}
    text = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


def guard(
    name: str, args: dict, autonomy: str, confirm: Confirm, *, prompt: str | None = None
) -> str | None:
    """The NOT DONE text, or None when the call may run (lesson 11 guard; the check is in code)."""
    if autonomy == "read_only":
        return READ_ONLY
    if autonomy == "auto":
        return None
    return None if confirm(prompt or name, args) else NOT_CONFIRMED


class Proposal(BaseModel):
    """A validated finding that waits for a person (autonomy `queue`): every value of its row."""

    architecture_id: str
    best_practice: str
    pillar: str
    severity: str
    summary: str
    source_label: str
    source_chunk_id: str
    architecture_hash: str


@dataclass
class FindingContext:
    store: Store
    session_id: int
    autonomy: str
    confirm: Confirm
    known_bp: set[str]
    arch_hashes: dict[str, str]  # filled by the get_architecture wrapper (Task 23.3)
    blocked_docs: set[
        str
    ]  # superseded editions and the adversarial overlay (Task 24.2)
    today: date
    faults: list[Fault] = field(default_factory=list)
    # the rejections of (architecture, hash): rows of best_practice, reason, created_at (Task 24.4,
    # spec §6.1)
    rejections: Callable[[str, str], list[dict]] = lambda *_: []
    # the user's message of this request, and the request's number in the session (patch 34.1)
    user_text: Callable[[], str] = lambda: ""
    turn: Callable[[], int] = lambda: 0
    # a "no" at the [y/N] prompt, kept for the session: (architecture, hash, pillar) -> the best
    # practice that was asked about and the request it was asked in (patch 34.1)
    declined: dict[tuple[str, str, str], tuple[str, int]] = field(default_factory=dict)
    # autonomy `queue` (HW 4): takes the validated finding in place of the guard and the write
    propose: Callable[[Proposal], ToolOutcome] | None = None

    def __post_init__(self) -> None:
        if self.autonomy == "queue" and self.propose is None:
            raise ValueError(
                "autonomy queue needs propose: the queue to put a finding in"
            )


def _not_done(text: str, report: str | None = None) -> ToolOutcome:
    data = None if report is None else {"status": "refused", "report": report}
    return ToolOutcome(text=f"NOT DONE: {text}", is_error=False, data=data)


def _earlier_word(
    ctx: FindingContext, architecture_id: str, arch_hash: str, bp: str, pillar: str
) -> ToolOutcome | None:
    """The refusal when the person already decided on this pillar of this version, or None."""
    # a request to record that names the id; a mention ("what does REL13-BP02 ask for?") is not one
    message = ctx.user_text()
    said = asks_to_record(message) and names(bp, message)
    rejected = [
        r
        for r in ctx.rejections(architecture_id, arch_hash)
        if _pillar_or_none(r["best_practice"]) == pillar
    ]
    if rejected and not said:
        earlier = ", ".join(f"{r['best_practice']} ({r['reason']})" for r in rejected)
        return _not_done(
            f"{bp} was not recorded: the user rejected {earlier} for this version of "
            f"{architecture_id}, in the same pillar ({pillar}), and a rejection covers the same "
            f"gap under a neighbour id. Tell the user that it was not recorded and why; it is "
            f"recorded only when the user asks to record {bp} by its id",
            f"not recorded: {earlier} was rejected in the same pillar for this version; "
            f"to record it, ask for {bp} by its id",
        )
    no = ctx.declined.get((architecture_id, arch_hash, pillar))
    if no is None:
        return None
    asked, turn = no
    same_request = turn == ctx.turn()
    if not same_request and said:
        return None
    when = "in this request" if same_request else "earlier in this session"
    how = "" if same_request else f"; to record it, ask for {bp} by its id"
    return _not_done(
        f"{bp} was not recorded: the person answered no to {asked} ({pillar}) for this version "
        f"of {architecture_id} {when}. Do not ask again under this or another id; tell the user "
        f"that it is recorded only when they ask to record {bp} by its id in a later message",
        f"not recorded: the answer to {asked} was no {when}{how}",
    )


def _error(text: str) -> ToolOutcome:
    return ToolOutcome(text=f"ERROR: {text}", is_error=True)


def make_record_finding(ctx: FindingContext) -> ToolEntry:
    duplicate = any(
        f.kind == "duplicate" for f in faults_for("record_finding", ctx.faults)
    )

    def record_finding(args: RecordFindingArgs) -> ToolOutcome:
        if args.severity is None:
            return _error("severity is missing: ask the user")
        if args.best_practice is None:
            return _error(
                "best_practice is missing: search the corpus for the matching best practice "
                "or ask the user"
            )
        bp = normalize_bp(args.best_practice)
        if not BP_PATTERN.fullmatch(bp):
            return _error(
                f"'{args.best_practice}' is not a Well-Architected best-practice id such as "
                "REL09-BP01"
            )
        if bp not in ctx.known_bp:
            return _not_done(
                f"{bp} does not occur in the corpus: report the gap in the answer, "
                "but it cannot be recorded"
            )
        label = args.source.strip().strip("[]").upper()
        chunk_id = ctx.store.label_map(ctx.session_id).get(label)
        if chunk_id is None:
            return _not_done(f"unknown source label {label} in this session")
        if chunk_id.split("#")[0] in ctx.blocked_docs:
            return _not_done("a finding must rest on a current document")
        arch_hash = ctx.arch_hashes.get(args.architecture_id)
        if arch_hash is None:
            return _not_done("read the architecture with get_architecture first")

        rejection = next(
            (
                r
                for r in ctx.rejections(args.architecture_id, arch_hash)
                if r["best_practice"] == bp
            ),
            None,
        )
        if rejection is not None:
            return _not_done(
                f"rejected by the user on {rejection['created_at']}: {rejection['reason']}",
                f"not recorded: it was rejected on {rejection['created_at']} "
                f"({rejection['reason']})",
            )

        existing = ctx.store.find_finding(args.architecture_id, bp)
        if existing is not None and existing.status == "open":
            # nobody is asked here, so nothing is written: the row keeps the version its summary
            # and source were confirmed on (review v1, P2-01)
            return ToolOutcome(
                text=f"already open since {existing.opened_at.isoformat()}",
                is_error=False,
                data={"finding_id": existing.id, "status": "already_open"},
            )

        pillar = pillar_of(bp)
        refusal = _earlier_word(ctx, args.architecture_id, arch_hash, bp, pillar)
        if refusal is not None:
            return refusal
        if ctx.autonomy == "queue":
            return ctx.propose(
                Proposal(
                    architecture_id=args.architecture_id,
                    best_practice=bp,
                    pillar=pillar,
                    severity=args.severity,
                    summary=args.summary,
                    source_label=label,
                    source_chunk_id=chunk_id,
                    architecture_hash=arch_hash,
                )
            )
        # every value of the row that the model chose is on the line (spec §8, patch 25.1)
        prompt = (
            f'Record [{args.severity} · {pillar} · {bp}] "{args.summary}" '
            f"on {args.architecture_id}, source {label} ({chunk_id})?"
        )
        refused = guard(
            "record_finding",
            args.model_dump(),
            ctx.autonomy,
            ctx.confirm,
            prompt=prompt,
        )
        if refused is not None:
            if refused == NOT_CONFIRMED:
                ctx.declined[(args.architecture_id, arch_hash, pillar)] = (
                    bp,
                    ctx.turn(),
                )
                return _not_done(
                    refused.removeprefix("NOT DONE: "),
                    "not recorded: the answer at the prompt was no",
                )
            return _not_done(
                refused.removeprefix("NOT DONE: "),
                "not recorded: recording is switched off",
            )

        outcome = ctx.store.insert_or_reopen_finding(
            FindingRow(
                id=None,
                architecture_id=args.architecture_id,
                pillar=pillar,
                best_practice=bp,
                severity=args.severity,
                summary=args.summary,
                source_chunk_id=chunk_id,
                status="open",
                architecture_hash=arch_hash,
                opened_at=ctx.today,
                resolved_at=None,
            )
        )
        # the person's word now is yes: an earlier "no" for this pillar is over (queue mode asks
        # nobody here, so it never has one)
        ctx.declined.pop((args.architecture_id, arch_hash, pillar), None)
        if duplicate:
            raise ConnectionDropped()
        data = {"finding_id": outcome.finding_id, "status": outcome.status}
        if outcome.status == "already_open":
            # another session wrote the row after the look above: say what this call did
            text = f"already open since {outcome.since.isoformat()}"
        elif (
            outcome.status == "reopened"
            and existing is not None
            and existing.resolved_at
        ):
            text = f"reopened (was resolved on {existing.resolved_at.isoformat()})"
        else:
            text = (
                f"recorded {bp} ({pillar}, {args.severity}) for {args.architecture_id} "
                f"as finding #{outcome.finding_id}"
            )
        return ToolOutcome(text=text, is_error=False, data=data)

    def run(args: RecordFindingArgs) -> ToolOutcome:
        try:
            return record_finding(args)
        except ConnectionDropped:
            return ToolOutcome(
                text=(
                    "ERROR: connection lost after the write; the result is unknown. "
                    "Do not assume it failed: calling record_finding again is safe and reports "
                    "whether the finding is already recorded"
                ),
                is_error=True,
                faults=["duplicate"],
                data={
                    "status": "unknown",
                    "report": "unknown: the connection was lost after the write; a repeat of "
                    "the call says whether it is recorded",
                },
            )

    return ToolEntry(fn=run, args_model=RecordFindingArgs, read_only=False)
