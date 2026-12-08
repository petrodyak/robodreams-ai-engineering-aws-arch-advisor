"""The SQLite store of the agent (spec §11, D13, D14)."""

import sqlite3
import threading
from datetime import date, datetime, timedelta

import pytest

from src.agent.store import FindingRow, RecordOutcome, Store

TODAY = date(2026, 11, 24)


def _finding(**overrides) -> FindingRow:
    values = {
        "id": None,
        "architecture_id": "lakehouse-iceberg",
        "pillar": "Reliability",
        "best_practice": "REL09-BP01",
        "severity": "high",
        "summary": "No backup of the Glue Data Catalog.",
        "source_chunk_id": "wa-reliability#0042",
        "status": "open",
        "architecture_hash": "hash-1",
        "opened_at": TODAY,
        "resolved_at": None,
    }
    values.update(overrides)
    return FindingRow(**values)


def test_finding_insert_then_duplicate():
    store = Store(":memory:")
    first = store.insert_or_reopen_finding(_finding())
    second = store.insert_or_reopen_finding(
        _finding(opened_at=TODAY + timedelta(days=1))
    )
    assert first.status == "recorded"
    assert second.status == "already_open"
    assert second.since == TODAY
    assert second.finding_id == first.finding_id
    assert len(store.findings()) == 1


def test_finding_resolved_then_reopened():
    store = Store(":memory:")
    first = store.insert_or_reopen_finding(_finding())
    assert store.resolve_finding(first.finding_id, TODAY + timedelta(days=2)) is True
    assert store.findings(status="resolved")[0].resolved_at == TODAY + timedelta(days=2)

    again = store.insert_or_reopen_finding(
        _finding(architecture_hash="hash-2", opened_at=TODAY + timedelta(days=5))
    )
    assert again.status == "reopened"
    assert again.finding_id == first.finding_id
    rows = store.findings()
    assert len(rows) == 1
    row = rows[0]
    assert row.status == "open"
    assert row.reopened_count == 1
    assert row.architecture_hash == "hash-2"
    assert row.resolved_at is None


def test_resolve_unknown_finding_is_false():
    store = Store(":memory:")
    assert store.resolve_finding(999, TODAY) is False


def test_labels_are_per_session():
    store = Store(":memory:")
    s1 = store.new_session("data-platform")
    s2 = store.new_session("data-platform")
    store.add_labels(s1, {f"S{i}": f"doc#{i:04d}" for i in range(1, 6)})
    assert store.label_map(s1)["S3"] == "doc#0003"
    assert store.label_map(s2) == {}
    assert store.next_label(s1) == 6
    assert store.next_label(s2) == 1


def test_messages_round_trip():
    store = Store(":memory:")
    sid = store.new_session("data-platform")
    store.add_message(sid, "user", "Review lakehouse-iceberg", {"turn": 1})
    store.add_message(sid, "assistant", "Findings: …", {"turn": 1, "stop": "answer"})
    history = store.history(sid)
    assert [m.role for m in history] == ["user", "assistant"]
    assert history[1].meta == {"turn": 1, "stop": "answer"}
    assert isinstance(history[0].created_at, datetime)


def test_purge_keeps_findings_and_episodes():
    store = Store(":memory:")
    old = store.new_session("data-platform", started_at=datetime(2026, 10, 1, 9, 0))
    new = store.new_session("data-platform", started_at=datetime(2026, 11, 20, 9, 0))
    for sid in (old, new):
        store.add_message(sid, "user", "question", {})
        store.add_labels(sid, {"S1": "doc#0001"})
    store.add_episode(old, "Reviewed lakehouse-iceberg.", datetime(2026, 10, 1, 10, 0))
    store.insert_or_reopen_finding(_finding())

    assert store.purge_sessions(TODAY, days=30) == 1

    assert store.history(old) == []
    assert store.label_map(old) == {}
    assert len(store.history(new)) == 1
    assert store.label_map(new) == {"S1": "doc#0001"}
    assert len(store.findings()) == 1
    assert store.episodes() == ["Reviewed lakehouse-iceberg."]


def test_facts_set_replace_delete():
    store = Store(":memory:")
    assert store.set_fact("region", "eu-central-1") is None
    assert store.set_fact("region", "eu-west-1") == "eu-central-1"
    assert store.facts() == {"region": "eu-west-1"}
    assert store.delete_fact("region") is True
    assert store.facts() == {}


def test_episodes_capped_at_20():
    store = Store(":memory:")
    sid = store.new_session("data-platform")
    for i in range(1, 22):
        store.add_episode(sid, f"Session {i}")
    episodes = store.episodes()
    assert len(episodes) == 20
    assert episodes[0] == "Session 2"
    assert episodes[-1] == "Session 21"


def test_fact_survives_new_session():
    store = Store(":memory:")
    store.new_session("data-platform")
    store.set_fact("answer_style", "short")
    store.new_session("data-platform")
    assert store.facts() == {"answer_style": "short"}


# --- schema version (patch 25.1) -----------------------------------------------------------------


def _user_version(path) -> int:
    import sqlite3

    conn = sqlite3.connect(path)
    try:
        return conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()


def test_new_database_is_stamped_with_the_schema_version(tmp_path):
    from src.agent.store import SCHEMA_VERSION

    path = tmp_path / "agent.db"
    Store(path).close()
    assert SCHEMA_VERSION == 1
    assert _user_version(path) == 1


def test_database_of_before_the_stamp_is_adopted_with_its_rows(tmp_path):
    """A var/agent.db written before patch 25.1 has version 0 and the same tables."""
    import sqlite3

    from src.agent.store import DDL

    path = tmp_path / "agent.db"
    conn = sqlite3.connect(path)
    conn.executescript(DDL)
    conn.close()
    assert _user_version(path) == 0
    store = Store(path)
    store.insert_or_reopen_finding(_finding())
    store.close()
    assert _user_version(path) == 1
    assert len(Store(path).findings()) == 1


def test_database_of_another_schema_version_is_refused_untouched(tmp_path):
    import sqlite3

    import pytest

    from src.agent.store import SchemaVersionError

    path = tmp_path / "agent.db"
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA user_version = 2")
    conn.close()
    with pytest.raises(SchemaVersionError, match="schema version 2") as raised:
        Store(path)
    assert str(path) in str(raised.value)
    assert _user_version(path) == 2
    conn = sqlite3.connect(path)
    assert conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0] == 0
    conn.close()


def test_opening_a_stamped_database_does_not_write_to_it(tmp_path):
    """Review of patch 25.1: `make findings` must not rewrite the file header on every open."""
    path = tmp_path / "agent.db"
    Store(path).close()
    before = path.read_bytes()
    Store(path).close()
    assert path.read_bytes() == before


def test_open_finding_is_reported_and_not_changed():
    # review v1, P2-01: an open row is only reported; nothing of it follows a later call
    store = Store(":memory:")
    store.insert_or_reopen_finding(_finding())
    before = store.findings()[0]
    again = store.insert_or_reopen_finding(
        _finding(architecture_hash="hash-2", summary="Another text.")
    )
    assert again.status == "already_open"
    assert store.findings()[0] == before


def _race(path, first: Store) -> tuple[RecordOutcome, RecordOutcome, list[str]]:
    """Call `insert_or_reopen_finding` on `first`; when its transaction is about to begin, a second
    connection in another thread makes the same call and finishes. Returns both outcomes and the
    SQL statements of the first call."""
    second: list = []
    statements: list[str] = []

    def other() -> None:
        try:
            second.append(Store(path).insert_or_reopen_finding(_finding()))
        except Exception as error:  # noqa: BLE001 - the test shows what the second caller got
            second.append(error)

    thread = threading.Thread(target=other)

    def on_statement(sql: str) -> None:
        statements.append(sql)
        if sql.startswith("BEGIN") and thread.ident is None:
            thread.start()
            thread.join(5)

    first._conn.set_trace_callback(on_statement)
    try:
        outcome = first.insert_or_reopen_finding(_finding())
    finally:
        first._conn.set_trace_callback(None)
    assert isinstance(second[0], RecordOutcome), second[0]
    return outcome, second[0], statements


def test_two_callers_record_one_finding(tmp_path):
    # review v1, P2-08: the look at the row is inside the write transaction, so a second caller
    # cannot write between the look and the insert (it was `IntegrityError: UNIQUE`)
    path = tmp_path / "agent.db"
    first, second, statements = _race(path, Store(path))
    assert statements[0] == "BEGIN IMMEDIATE"
    assert {first.status, second.status} == {"recorded", "already_open"}
    assert second.finding_id == first.finding_id
    assert len(Store(path).findings()) == 1


def test_two_callers_reopen_a_finding_once(tmp_path):
    # review v1, P2-08: it was two `reopened` answers and `reopened_count` 2
    path = tmp_path / "agent.db"
    store = Store(path)
    recorded = store.insert_or_reopen_finding(_finding())
    store.resolve_finding(recorded.finding_id, TODAY)
    first, second, _ = _race(path, store)
    assert {first.status, second.status} == {"reopened", "already_open"}
    assert Store(path).findings()[0].reopened_count == 1


def test_a_question_and_its_answer_are_saved_together():
    # review v1, P2-11: a turn is in the history whole or not at all
    store = Store(":memory:")
    session = store.new_session("data-platform")
    store.add_exchange(session, "the question", "the answer", {"stop": "answer"})
    assert [(m.role, m.text) for m in store.history(session)] == [
        ("user", "the question"),
        ("assistant", "the answer"),
    ]
    assert store.history(session)[1].meta == {"stop": "answer"}
    with pytest.raises(sqlite3.IntegrityError):
        store.add_exchange(session, "a second question", None, {})
    assert len(store.history(session)) == 2


# conversations and the architectures a session read (step 41) ---------------------------------


@pytest.fixture
def store():
    s = Store(":memory:")
    yield s
    s.close()


def test_a_conversation_token_names_one_session(store):
    sid = store.new_session("payments")
    store.add_conversation("kX3vT9qLm2ZpA7cR", sid)
    assert store.conversation_session("kX3vT9qLm2ZpA7cR") == sid
    assert store.conversation_session("AAAAAAAAAAAAAAAA") is None


def test_the_architecture_read_again_becomes_the_last(store):
    sid = store.new_session("payments")
    store.note_architecture(sid, "a", "h1")
    store.note_architecture(sid, "b", "h2")
    store.note_architecture(sid, "a", "h3")
    assert list(store.architectures(sid).items()) == [("b", "h2"), ("a", "h3")]
    store.forget_architecture(sid, "a")
    assert store.architectures(sid) == {"b": "h2"}


def test_a_purged_session_takes_its_conversation_and_architectures(store):
    sid = store.new_session("payments", started_at=datetime(2026, 10, 24, 9, 0))
    store.add_conversation("kX3vT9qLm2ZpA7cR", sid)
    store.note_architecture(sid, "a", "h1")
    assert store.purge_sessions(TODAY, days=30) == 1
    assert store.conversation_session("kX3vT9qLm2ZpA7cR") is None
    assert store.architectures(sid) == {}


def test_exchanges_counts_the_stored_questions(store):
    sid = store.new_session("payments")
    assert store.exchanges(sid) == 0
    store.add_exchange(sid, "q1", "a1", {})
    store.add_exchange(sid, "q2", "a2", {})
    assert store.exchanges(sid) == 2


def test_only_the_request_that_stored_the_last_exchange_takes_it_back(store):
    sid = store.new_session("payments")
    store.add_exchange(sid, "q1", "a1", {"trace_id": "t1"})
    store.add_exchange(sid, "q2", "a2 (APIError: boom)", {"trace_id": "t2"})
    assert store.set_answer(sid, "t1", "x") is False  # not the last exchange
    assert store.drop_exchange(sid, "t1") is False
    assert store.set_answer(sid, "t2", "a2 (neutral)") is True
    assert [m.text for m in store.history(sid)] == ["q1", "a1", "q2", "a2 (neutral)"]
    assert store.drop_exchange(sid, "t2") is True
    assert [m.text for m in store.history(sid)] == ["q1", "a1"]
    assert store.exchanges(sid) == 1
    assert store.drop_exchange(store.new_session("payments"), "t1") is False  # empty


def test_a_database_made_before_this_step_gets_the_two_tables(tmp_path):
    path = tmp_path / "old.db"
    Store(path).close()
    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE conversations")
    conn.execute("DROP TABLE session_architectures")
    conn.commit()
    conn.close()

    reopened = Store(path)
    sid = reopened.new_session("payments")
    reopened.add_conversation("tok", sid)
    reopened.note_architecture(sid, "a", "h1")
    assert reopened.conversation_session("tok") == sid
    assert reopened.architectures(sid) == {"a": "h1"}
    reopened.close()
