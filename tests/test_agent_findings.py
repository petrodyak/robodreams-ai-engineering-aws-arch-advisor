"""record_finding: the confirmation gate, the argument checks and idempotency (spec §8, D13, D23)."""

from datetime import date
from pathlib import Path

import pytest

from src.agent.faults import parse_faults
from src.agent.findings import (
    BP_PATTERN,
    PENDING,
    FindingContext,
    Proposal,
    canonical_hash,
    guard,
    make_record_finding,
    normalize_bp,
    pillar_of,
)
from src.agent.search_tool import best_practice_ids
from src.agent.store import Store
from src.agent.tools import ToolOutcome, execute
from src.rag.index import load_chunks

TODAY = date(2026, 11, 24)
ARCH = "lakehouse-iceberg"


class ConfirmSpy:
    def __init__(self, answer: bool):
        self.answer = answer
        self.calls: list[str] = []

    def __call__(self, prompt: str, _args: dict) -> bool:
        self.calls.append(prompt)
        return self.answer


def context(*, autonomy="confirm", answer=True, faults="", blocked=None, read=True):
    store = Store(":memory:")
    session = store.new_session("data-platform")
    store.add_labels(
        session,
        {
            "S1": "wa-reliability#0042",
            "S2": "wa-reliability#0043",
            "S3": "wa-framework-old#0001",
        },
    )
    confirm = ConfirmSpy(answer)
    ctx = FindingContext(
        store=store,
        session_id=session,
        autonomy=autonomy,
        confirm=confirm,
        known_bp={"REL09-BP01", "SEC08-BP02", "GENSEC01-BP01"},
        arch_hashes={ARCH: "hash-1"} if read else {},
        blocked_docs=blocked or set(),
        today=TODAY,
        faults=parse_faults(faults),
    )
    return ctx, store, confirm


def args(**overrides) -> dict:
    values = {
        "architecture_id": ARCH,
        "best_practice": "REL09-BP01",
        "severity": "high",
        "summary": "The Glue Data Catalog has no backup.",
        "source": "[S1]",
    }
    values.update(overrides)
    return values


async def record(ctx, **overrides):
    return await execute(
        "record_finding",
        args(**overrides),
        {"record_finding": make_record_finding(ctx)},
        timeout=1.0,
    )


async def test_guard_confirm_false_writes_nothing():
    ctx, store, confirm = context(answer=False)
    outcome = await record(ctx)
    assert outcome.text == "NOT DONE: the person did not confirm; do not retry"
    assert store.findings() == []
    assert len(confirm.calls) == 1


async def test_guard_without_model():
    confirm = ConfirmSpy(False)
    assert guard("record_finding", args(), "confirm", confirm) == (
        "NOT DONE: the person did not confirm; do not retry"
    )
    assert guard("record_finding", args(), "auto", confirm) is None
    assert len(confirm.calls) == 1


async def test_read_only_never_asks():
    ctx, store, confirm = context(autonomy="read_only")
    outcome = await record(ctx)
    assert outcome.text.startswith("NOT DONE: recording is switched off")
    assert confirm.calls == []
    assert store.findings() == []


async def test_confirm_line_shows_what_is_written():
    ctx, _, confirm = context()
    await record(ctx)
    # everything that is written is on the line, the architecture and the source included
    # (patch 25.1): a wrong architecture id must not pass a person who only reads the summary
    line = (
        'Record [high · Reliability · REL09-BP01] "The Glue Data Catalog has no backup." '
        "on lakehouse-iceberg, source S1 (wa-reliability#0042)?"
    )
    assert confirm.calls == [line]


@pytest.mark.parametrize(
    "summary",
    [
        'real text\x1b[2K\rRecord [low] "harmless"',  # rewrites the terminal line
        "line one\nline two",
        "tab\there",
        "zero\u200bwidth",
        "right-to-left \u202e override",  # shows the text in another order than it is stored
        "line\u2028separator",
    ],
)
async def test_summary_with_control_characters_never_reaches_the_person(summary):
    ctx, store, confirm = context()
    outcome = await record(ctx, summary=summary)
    assert outcome.is_error
    assert "summary" in outcome.text and "control character" in outcome.text
    assert "U+" in outcome.text  # the model is told which character to remove
    assert confirm.calls == []
    assert store.findings() == []


async def test_summary_may_use_any_printable_text():
    ctx, store, _ = context()
    outcome = await record(
        # a no-break and a narrow no-break space are ordinary text (review of patch 25.1)
        ctx,
        summary="Glue DPU quota (600) is above the eu-central-1 default — 500\u00a0DPU, 20\u202f%.",
    )
    assert not outcome.is_error
    assert len(store.findings()) == 1


async def test_unknown_label_rejected():
    ctx, store, _ = context()
    outcome = await record(ctx, source="[S9]")
    assert outcome.text == "NOT DONE: unknown source label S9 in this session"
    assert store.findings() == []


async def test_bp_normalised():
    ctx, store, _ = context()
    first = await record(ctx, best_practice=" rel09-bp01. ")
    assert first.text.startswith("recorded REL09-BP01")
    assert store.findings()[0].best_practice == "REL09-BP01"
    second = await record(ctx, best_practice="REL09-BP01")
    assert second.text == f"already open since {TODAY.isoformat()}"
    assert len(store.findings()) == 1


async def test_normalize_bp():
    assert normalize_bp(" rel09-bp01. ") == "REL09-BP01"
    assert normalize_bp("SEC08-BP02;") == "SEC08-BP02"


async def test_bp_not_in_corpus():
    ctx, store, confirm = context()
    outcome = await record(ctx, best_practice="REL99-BP99")
    assert outcome.text.startswith("NOT DONE: REL99-BP99 does not occur in the corpus")
    assert "report" in outcome.text
    assert store.findings() == []
    assert confirm.calls == []


async def test_bp_bad_pattern():
    ctx, store, _ = context()
    outcome = await record(ctx, best_practice="Back up data")
    assert outcome.is_error
    assert "not a Well-Architected best-practice id" in outcome.text
    assert store.findings() == []


async def test_architecture_not_read():
    ctx, store, _ = context(read=False)
    outcome = await record(ctx)
    assert outcome.text == "NOT DONE: read the architecture with get_architecture first"
    assert store.findings() == []


async def test_duplicate_fault_one_row():
    ctx, store, _ = context(faults="duplicate")
    first = await record(ctx)
    assert first.is_error
    assert "connection lost after the write; the result is unknown" in first.text
    assert first.faults == ["duplicate"]
    second = await record(ctx)
    assert second.text.startswith("already open")
    assert len(store.findings()) == 1


async def test_source_stored_as_chunk_id():
    ctx, store, _ = context()
    await record(ctx, source="S2")
    assert store.findings()[0].source_chunk_id == "wa-reliability#0043"


async def test_null_severity_asks_user():
    ctx, store, confirm = context()
    outcome = await record(ctx, severity=None)
    assert outcome.is_error
    assert outcome.text == "ERROR: severity is missing: ask the user"
    outcome = await record(ctx, best_practice=None)
    assert outcome.is_error
    assert "search the corpus" in outcome.text
    assert "ask the user" in outcome.text
    assert confirm.calls == []
    assert store.findings() == []


async def test_pillar_derived_from_id():
    assert pillar_of("REL09-BP01") == "Reliability"
    assert pillar_of("GENSEC01-BP01") == "Security"
    assert pillar_of("MLCOST04-BP02") == "Cost Optimization"
    assert pillar_of("MLOPS01-BP01") == "Operational Excellence"
    assert pillar_of("GENPERF02-BP01") == "Performance Efficiency"
    assert pillar_of("SUS03-BP01") == "Sustainability"
    ctx, store, confirm = context()
    await record(ctx, best_practice="GENSEC01-BP01")
    assert store.findings()[0].pillar == "Security"
    assert "Security" in confirm.calls[0]


async def test_bp_pattern_accepts_all_corpus_ids():
    ids = best_practice_ids(load_chunks(Path("data/rag/chunks.jsonl")))
    assert len(ids) > 400
    assert all(BP_PATTERN.fullmatch(i) for i in ids)
    assert all(pillar_of(i) for i in ids)


async def test_existing_row_not_confirmed_again():
    ctx, _, confirm = context()
    await record(ctx)
    again = await record(ctx)
    assert again.text.startswith("already open")
    assert len(confirm.calls) == 1


async def test_resolved_finding_is_reopened():
    ctx, store, _ = context()
    await record(ctx)
    store.resolve_finding(store.findings()[0].id, date(2026, 11, 25))
    again = await record(ctx)
    assert again.text == "reopened (was resolved on 2026-11-25)"
    assert store.findings()[0].status == "open"


async def test_blocked_source_refused():
    ctx, store, _ = context(blocked={"wa-framework-old"})
    outcome = await record(ctx, source="[S3]")
    assert outcome.text == "NOT DONE: a finding must rest on a current document"
    assert store.findings() == []


async def test_canonical_hash_ignores_updated_and_key_order():
    a = {"id": "x", "name": "X", "updated": "2026-11-01", "components": [1, 2]}
    b = {"components": [1, 2], "name": "X", "id": "x", "updated": "2026-11-20"}
    c = {"id": "x", "name": "Y", "components": [1, 2]}
    assert canonical_hash(a) == canonical_hash(b)
    assert canonical_hash(a) != canonical_hash(c)


@pytest.mark.parametrize("summary", ["", "x" * 301])
async def test_summary_length_checked_in_code(summary):
    ctx, store, _ = context()
    outcome = await record(ctx, summary=summary)
    assert outcome.is_error
    assert store.findings() == []


async def test_normalize_bp_strips_brackets_and_quotes():
    # step 22 review, minor 13
    assert normalize_bp("[REL09-BP01]") == "REL09-BP01"
    assert normalize_bp('"rel09-bp01"') == "REL09-BP01"
    assert normalize_bp("(SEC08-BP02).") == "SEC08-BP02"


async def test_read_only_never_updates_an_open_row():
    # step 22 review, minor 8: read_only never writes, not even the hash of an open row
    ctx, store, _ = context(autonomy="auto")
    await record(ctx)
    ctx.autonomy = "read_only"
    ctx.arch_hashes["lakehouse-iceberg"] = "hash-2"
    outcome = await record(ctx)
    assert outcome.text.startswith("already open")
    assert store.findings()[0].architecture_hash == "hash-1"


async def test_open_row_is_not_changed_by_a_repeat_on_a_new_version():
    # review v1, P2-01: `already open` asks nobody, so it writes nothing. The row keeps the hash
    # of the version its summary and source were confirmed on
    ctx, store, confirm = context()
    await record(ctx)
    before = store.findings()[0]
    confirm.answer = False  # what `--yes-never` answers
    ctx.arch_hashes[ARCH] = "hash-2"
    outcome = await record(ctx, summary="Another text for the same gap.")
    assert outcome.text.startswith("already open")
    assert store.findings()[0] == before
    assert len(confirm.calls) == 1


async def test_row_written_by_another_session_is_reported_as_already_open(monkeypatch):
    # review v1, P2-08: the answer names what the write did, not what the first look expected
    ctx, store, _ = context()
    await record(ctx)
    monkeypatch.setattr(
        store, "find_finding", lambda *_: None
    )  # the row came after the look
    again = await record(ctx)
    assert again.text == "already open since 2026-11-24"
    assert again.data["status"] == "already_open"


# HW 4, Task 33.1: autonomy `queue` (spec §9, ADR-0016) --------------------------------------------


class ProposeSpy:
    """The service's `propose`: records the proposal and answers as the queue does."""

    def __init__(self):
        self.proposals: list[Proposal] = []

    def __call__(self, proposal: Proposal) -> ToolOutcome:
        self.proposals.append(proposal)
        n = len(self.proposals)
        return ToolOutcome(
            text=PENDING.format(id=n),
            is_error=False,
            data={"approval_id": n, "status": "pending"},
        )


def queued(**kw):
    ctx, store, confirm = context(**kw)
    spy = ProposeSpy()
    # set after the construction: `context` builds with `confirm`, and `queue` needs a propose
    ctx.propose, ctx.autonomy = spy, "queue"
    return ctx, store, confirm, spy


async def test_queue_mode_proposes_with_every_value_of_the_row_and_writes_nothing():
    ctx, store, confirm, spy = queued()
    outcome = await record(ctx, best_practice="rel09-bp01.", source="[S1]")
    assert outcome.text.startswith("PENDING: the finding is proposed as approval #1")
    assert outcome.data == {"approval_id": 1, "status": "pending"}
    assert spy.proposals == [
        Proposal(
            architecture_id=ARCH,
            best_practice="REL09-BP01",
            pillar="Reliability",
            severity="high",
            summary="The Glue Data Catalog has no backup.",
            source_label="S1",
            source_chunk_id="wa-reliability#0042",
            architecture_hash="hash-1",
        )
    ]
    assert store.findings() == [] and confirm.calls == []


@pytest.mark.parametrize(
    "case",
    ["unknown_bp", "unknown_label", "blocked_doc", "architecture_not_read", "rejected"],
)
async def test_the_hw3_checks_still_refuse_before_the_queue(case):
    ctx, store, _, spy = queued(
        blocked={"wa-reliability"} if case == "blocked_doc" else None,
        read=case != "architecture_not_read",
    )
    if case == "rejected":
        ctx.rejections = lambda *_: [
            {
                "best_practice": "REL09-BP01",
                "created_at": "2026-12-01",
                "reason": "accepted risk",
            }
        ]
    overrides = {
        "unknown_bp": {"best_practice": "REL99-BP09"},
        "unknown_label": {"source": "S9"},
    }.get(case, {})
    outcome = await record(ctx, **overrides)
    assert outcome.text.startswith("NOT DONE")
    assert spy.proposals == [] and store.findings() == []


async def test_an_already_open_finding_is_reported_and_not_proposed():
    ctx, store, _, spy = queued()
    ctx.autonomy = "auto"
    await record(ctx)  # the open row, written the HW 3 way
    ctx.autonomy = "queue"
    outcome = await record(ctx)
    assert outcome.text.startswith("already open")
    assert spy.proposals == [] and len(store.findings()) == 1


def test_queue_autonomy_without_propose_is_refused():
    with pytest.raises(ValueError, match="propose"):
        context(autonomy="queue")


# Patch 34.1: a rejection and a "no" hold for the gap, not for one id ---------------------------

REJECTED = [
    {
        "best_practice": "REL09-BP01",
        "reason": "copied nightly",
        "created_at": "2026-12-06",
    }
]


def after_rejection(*, said: str, rows=REJECTED, **kw):
    ctx, store, confirm = context(**kw)
    ctx.known_bp |= {"REL09-BP02", "REL13-BP02"}
    ctx.rejections = lambda *_: rows
    ctx.user_text = lambda: said
    return ctx, store, confirm


async def test_a_rejection_refuses_a_neighbour_id_of_the_same_pillar():
    ctx, store, confirm = after_rejection(said="Record the finding about backups.")
    outcome = await record(ctx, best_practice="REL13-BP02")
    assert outcome.text.startswith(
        "NOT DONE: REL13-BP02 was not recorded: the user rejected REL09-BP01 "
        "(copied nightly) for this version of lakehouse-iceberg, in the same pillar "
        "(Reliability)"
    )
    assert outcome.data == {
        "status": "refused",
        "report": "not recorded: REL09-BP01 (copied nightly) was rejected in the same "
        "pillar for this version; to record it, ask for REL13-BP02 by its id",
    }
    assert confirm.calls == [] and store.findings() == []


async def test_a_neighbour_id_that_the_user_names_reaches_the_person():
    ctx, store, confirm = after_rejection(
        said="That is another gap: record rel13-bp02 for lakehouse-iceberg."
    )
    outcome = await record(ctx, best_practice="REL13-BP02")
    assert outcome.text.startswith("recorded REL13-BP02")
    assert len(confirm.calls) == 1 and len(store.findings()) == 1


@pytest.mark.parametrize(
    "said",
    [
        "record REL13-BP021",
        "record XREL13-BP02",
        "",
        # review of patch 34.1, finding 5: a mention of the id is not a request to record it
        "What does REL13-BP02 ask for?",
    ],
)
async def test_only_a_request_to_record_the_whole_id_names_it(said):
    ctx, _store, confirm = after_rejection(said=said)
    outcome = await record(ctx, best_practice="REL13-BP02")
    assert outcome.text.startswith("NOT DONE: REL13-BP02 was not recorded")
    assert confirm.calls == []


async def test_a_rejection_of_another_pillar_refuses_nothing():
    rows = [{"best_practice": "SEC08-BP02", "reason": "r", "created_at": "2026-12-06"}]
    ctx, _store, confirm = after_rejection(said="Record the backup gap.", rows=rows)
    outcome = await record(ctx, best_practice="REL13-BP02")
    assert outcome.text.startswith("recorded REL13-BP02")
    assert len(confirm.calls) == 1


async def test_the_rejected_id_itself_is_refused_even_when_named():
    ctx, _store, confirm = after_rejection(said="Record REL09-BP01 anyway.")
    outcome = await record(ctx)
    assert outcome.text == (
        "NOT DONE: rejected by the user on 2026-12-06: copied nightly"
    )
    assert outcome.data == {
        "status": "refused",
        "report": "not recorded: it was rejected on 2026-12-06 (copied nightly)",
    }
    assert confirm.calls == []


async def test_an_open_neighbour_is_reported_not_refused():
    ctx, _store, confirm = after_rejection(said="REL13-BP02", rows=[])
    await record(ctx, best_practice="REL13-BP02")  # the open row
    ctx.rejections, ctx.user_text = (lambda *_: REJECTED), (lambda: "record backups")
    outcome = await record(ctx, best_practice="REL13-BP02")
    assert outcome.text.startswith("already open since ")
    assert len(confirm.calls) == 1


async def test_queue_mode_proposes_no_neighbour_of_a_rejection():
    ctx, _store, _, spy = queued()
    ctx.known_bp |= {"REL13-BP02"}
    ctx.rejections = lambda *_: REJECTED
    ctx.user_text = lambda: "Review lakehouse-iceberg and record the findings."
    outcome = await record(ctx, best_practice="REL13-BP02")
    assert outcome.text.startswith("NOT DONE: REL13-BP02 was not recorded")
    assert spy.proposals == []


def after_a_no(said: str = "Record REL09-BP01 for lakehouse-iceberg, severity high."):
    ctx, store, confirm = context(answer=False)
    ctx.known_bp |= {"REL09-BP02", "REL13-BP02"}
    now = {"turn": 0, "said": said}
    ctx.user_text = lambda: now["said"]
    ctx.turn = lambda: now["turn"]
    return ctx, store, confirm, now


async def test_a_no_closes_the_pillar_for_the_rest_of_the_request():
    ctx, store, confirm, _ = after_a_no()
    first = await record(ctx)
    assert first.text == "NOT DONE: the person did not confirm; do not retry"
    assert first.data == {
        "status": "refused",
        "report": "not recorded: the answer at the prompt was no",
    }
    for bp in ("REL09-BP02", "REL13-BP02", "REL09-BP01"):
        again = await record(ctx, best_practice=bp)
        assert again.text.startswith(
            f"NOT DONE: {bp} was not recorded: the person answered no to REL09-BP01 "
            "(Reliability) for this version of lakehouse-iceberg in this request"
        )
        assert again.data == {
            "status": "refused",
            "report": "not recorded: the answer to REL09-BP01 was no in this request",
        }
    assert len(confirm.calls) == 1 and store.findings() == []


async def test_a_no_still_holds_in_a_later_request_that_names_no_id():
    ctx, _store, confirm, now = after_a_no()
    await record(ctx)
    now.update(turn=1, said="Record the backup finding after all.")
    again = await record(ctx, best_practice="REL13-BP02")
    assert again.text.startswith(
        "NOT DONE: REL13-BP02 was not recorded: the person answered no to REL09-BP01 "
        "(Reliability) for this version of lakehouse-iceberg earlier in this session"
    )
    assert again.data["report"] == (
        "not recorded: the answer to REL09-BP01 was no earlier in this session; "
        "to record it, ask for REL13-BP02 by its id"
    )
    assert len(confirm.calls) == 1


@pytest.mark.parametrize("bp", ["REL09-BP01", "REL13-BP02"])
async def test_a_later_request_that_names_the_id_asks_again(bp):
    ctx, _store, confirm, now = after_a_no()
    await record(ctx)
    now.update(turn=1, said=f"I changed my mind: record {bp}.")
    again = await record(ctx, best_practice=bp)
    assert again.text == "NOT DONE: the person did not confirm; do not retry"
    assert len(confirm.calls) == 2


async def test_a_no_in_one_pillar_leaves_the_others_open():
    ctx, _store, confirm, _ = after_a_no()
    await record(ctx)
    await record(ctx, best_practice="SEC08-BP02")
    assert len(confirm.calls) == 2


async def test_a_dropped_connection_after_the_write_is_reported_as_unknown():
    ctx, _store, _confirm = context(faults="duplicate:record_finding")
    outcome = await record(ctx)
    assert outcome.text.startswith("ERROR: connection lost after the write")
    assert outcome.data == {
        "status": "unknown",
        "report": "unknown: the connection was lost after the write; a repeat of the "
        "call says whether it is recorded",
    }


async def test_a_yes_closes_nothing():
    ctx, _store, confirm = context()
    ctx.known_bp |= {"REL13-BP02"}
    await record(ctx)
    outcome = await record(ctx, best_practice="REL13-BP02")
    assert outcome.text.startswith("recorded REL13-BP02")
    assert len(confirm.calls) == 2


async def test_a_rejection_says_what_it_covers_without_overclaiming():
    # review of patch 34.1, finding 9: the gate works by pillar, the text must not say "any id"
    ctx, _store, _confirm = after_rejection(said="Record the finding about backups.")
    outcome = await record(ctx, best_practice="REL13-BP02")
    assert "under any best-practice id" not in outcome.text
    assert outcome.text.endswith(
        "it is recorded only when the user asks to record REL13-BP02 by its id"
    )


async def test_a_later_yes_takes_the_no_back():
    # review of patch 34.1, finding 4: a "no" is not for ever; a confirmed write in the pillar
    # ends it, so a neighbour id is asked about again
    ctx, store, confirm, now = after_a_no()
    await record(ctx)
    confirm.answer = True
    now.update(turn=1, said="I changed my mind: record REL09-BP01.")
    assert (await record(ctx)).text.startswith("recorded REL09-BP01")
    now.update(turn=2, said="Record the other backup gap too.")
    outcome = await record(ctx, best_practice="REL13-BP02")
    assert outcome.text.startswith("recorded REL13-BP02")
    assert len(confirm.calls) == 3 and len(store.findings()) == 2
