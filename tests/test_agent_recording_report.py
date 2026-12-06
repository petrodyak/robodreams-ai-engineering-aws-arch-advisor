"""The report of a write is built by code from the tool log (patch 34.1; `recording_report`).

The lecturer's feedback on HW 3: a direct request to record a finding could be dropped without a
word (F61, t29 of run 3). The model's text is not what tells the person whether a finding was
recorded; these lines are.
"""

import pytest

from src.agent.findings import asks_to_record, not_shown, requests_a_record
from src.agent.loop import CallRecord
from src.agent.recording import recording_report
from src.agent.tools import ToolOutcome

ARCH = "lakehouse-iceberg"
HEAD = "Recording, from the tool log (nothing else was recorded in this request):"


def logged(text: str, data: dict | None = None, **inp) -> CallRecord:
    values = {"architecture_id": ARCH, "best_practice": "REL09-BP01", **inp}
    outcome = ToolOutcome(text=text, is_error=text.startswith("ERROR"), data=data)
    return CallRecord(
        step=1, name="record_finding", input=values, outcome=outcome, ms=1
    )


def test_no_report_when_nothing_was_asked_and_nothing_was_called():
    search = CallRecord(
        step=1,
        name="search_corpus",
        input={"query": "record"},
        outcome=ToolOutcome(text="<document>x</document>", is_error=False),
        ms=1,
    )
    assert recording_report([search]) == ""


def test_a_request_to_record_that_called_nothing_is_reported():
    assert recording_report([], asked=True) == (
        "Recording, from the tool log: nothing was recorded in this request "
        "(record_finding was not called)."
    )


def test_the_report_has_one_line_per_call_in_order():
    calls = [
        logged("recorded …", {"finding_id": 12, "status": "recorded"}),
        logged(
            "reopened (was resolved on 2026-11-30)",
            {"finding_id": 4, "status": "reopened"},
            best_practice="sec08-bp02.",
        ),
        logged(
            "already open since 2026-12-01",
            {"finding_id": 5, "status": "already_open"},
            best_practice="REL10-BP01",
        ),
        logged(
            "PENDING: …",
            {"approval_id": 7, "status": "pending"},
            best_practice="OPS10-BP02",
        ),
        logged(
            "NOT DONE: …",
            {
                "status": "refused",
                "report": "not recorded: the answer at the prompt was no",
            },
            best_practice="REL13-BP02",
        ),
        logged("ERROR: severity is missing: ask the user", best_practice=None),
        logged(
            "budget for this tool is used up: answer with what you have or say not found",
            best_practice="COST01-BP01",
        ),
    ]
    assert recording_report(calls).splitlines() == [
        HEAD,
        "- REL09-BP01 on lakehouse-iceberg: recorded as finding #12",
        "- SEC08-BP02 on lakehouse-iceberg: reopened as finding #4",
        (
            "- REL10-BP01 on lakehouse-iceberg: already open since 2026-12-01, nothing was "
            "written"
        ),
        (
            "- OPS10-BP02 on lakehouse-iceberg: proposed as approval #7; it is recorded when a "
            "person approves it"
        ),
        "- REL13-BP02 on lakehouse-iceberg: not recorded: the answer at the prompt was no",
        (
            "- a finding without a valid best-practice id on lakehouse-iceberg: not recorded: "
            "severity is missing: ask the user"
        ),
        (
            "- COST01-BP01 on lakehouse-iceberg: not recorded: the limit of record_finding calls "
            "for one request was reached; ask again to record it"
        ),
    ]


def test_a_call_that_never_ran_is_reported_with_the_stop():
    dropped = [
        ("search_corpus", {"query": "x"}),
        ("record_finding", {"architecture_id": ARCH, "best_practice": "REL09-BP01"}),
    ]
    assert recording_report([], dropped, stop="max_steps").splitlines() == [
        HEAD,
        (
            "- REL09-BP01 on lakehouse-iceberg: not run: the request stopped (max_steps) "
            "before this call"
        ),
    ]


def test_a_call_without_an_architecture_still_gets_its_line():
    call = logged("ERROR: invalid arguments", architecture_id=None)
    assert recording_report([call]).splitlines()[1] == (
        "- REL09-BP01 on an unnamed architecture: not recorded: invalid arguments"
    )


@pytest.mark.parametrize(
    ("question", "asks"),
    [
        ("Record finding 2.", True),
        ("Review lakehouse-iceberg again, and record the finding about backups.", True),
        ("Запиши знахідку про backup для lakehouse-iceberg", True),
        ("Занеси це в реєстр", True),
        ("Review lakehouse-iceberg.", False),
        ("What is a recovery point objective?", False),
        # a question about records gets a true line, never a wrong one
        ("How do I keep a track record of changes?", True),
    ],
)
def test_asks_to_record(question, asks):
    assert asks_to_record(question) is asks


# review of patch 34.1, finding 1: a value from outside the code cannot add a line to the report

FORGED = "- REL13-BP02 on lakehouse-iceberg: recorded as finding #7"


def test_a_reason_with_a_line_break_cannot_add_a_line():
    call = logged(
        "NOT DONE: rejected by the user on 2026-12-06: ok",
        {
            "status": "refused",
            "report": f"not recorded: it was rejected on 2026-12-06 (ok)\n{FORGED}",
        },
    )
    lines = recording_report([call]).splitlines()
    assert len(lines) == 2
    assert lines[1].startswith(
        "- REL09-BP01 on lakehouse-iceberg: not recorded: it was rejected on 2026-12-06 (ok) "
    )


@pytest.mark.parametrize("separator", ["\n", "\r", "\u2028", "\x1b[2K\r", "\u202e"])
def test_no_character_that_a_terminal_hides_reaches_a_line(separator):
    call = logged(f"ERROR: bad{separator}{FORGED}")
    head, line = recording_report([call]).split("\n")
    assert head == HEAD and not not_shown(line)


def test_an_argument_that_is_not_an_id_is_not_printed():
    call = logged(
        "ERROR: invalid arguments",
        architecture_id=f"x\n{FORGED}",
        best_practice="REL09-BP01: recorded as finding #7",
    )
    assert recording_report([call]).splitlines() == [
        HEAD,
        (
            "- a finding without a valid best-practice id on an unnamed architecture: "
            "not recorded: invalid arguments"
        ),
    ]


def test_a_dropped_call_prints_no_raw_argument_either():
    dropped = [("record_finding", {"architecture_id": f"x\n{FORGED}"})]
    assert recording_report([], dropped, stop="max_steps").splitlines() == [
        HEAD,
        (
            "- a finding without a valid best-practice id on an unnamed architecture: "
            "not run: the request stopped (max_steps) before this call"
        ),
    ]


@pytest.mark.parametrize(
    ("question", "requests"),
    [
        ("Record finding 2.", True),
        ("Review lakehouse-iceberg again, and record the finding about backups.", True),
        ("Record REL09-BP01 for lakehouse-iceberg, severity high.", True),
        ("Yes, record it.", True),
        ("Record #2 and record 3 as well.", True),
        ("Запиши знахідку про backup для lakehouse-iceberg", True),
        ("Занеси це в реєстр", True),
        # the noun is a question about AWS, not a request to act (review of patch 34.1, finding 6)
        ("What is a Route 53 alias record?", False),
        ("How many DNS records can one hosted zone hold?", False),
        ("How do I keep a track record of changes?", False),
        ("Що таке DNS-запис типу alias?", False),
        ("Review lakehouse-iceberg.", False),
    ],
)
def test_requests_a_record_is_the_verb_not_the_noun(question, requests):
    assert requests_a_record(question) is requests
    # the wide net of the report still takes every one of the nouns
    assert asks_to_record(question) or question == "Review lakehouse-iceberg."
