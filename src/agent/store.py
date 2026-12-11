"""The agent's state in one SQLite database (spec §11, D14, ADR-0012).

The tables of spec §11 are created in `DDL`. A new table goes in `DDL_CONVERSATIONS`, an
`IF NOT EXISTS` script run on every open, so an older file gets it without a bump. The database
carries its schema version in `PRAGMA user_version` (patch 25.1): only a change of an existing
table bumps `SCHEMA_VERSION` and adds its `ALTER` here, and a file of another version is refused
with one message, not with an `OperationalError` in the middle of a request. The store
holds one connection, owned by the thread that opened it (the main thread): `sqlite3` refuses a call
from any other thread, which is the rule of spec §9 "Threads" enforced by the library itself.

Idempotency of `record_finding` is a database property: `UNIQUE(architecture_id, best_practice)` on
`findings`, and `insert_or_reopen_finding` decides insert / already open / reopen inside one
transaction (D13, ADR-0010).
"""

import json
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

Role = Literal["user", "assistant"]
FindingStatus = Literal["open", "resolved"]
MAX_EPISODES = 20  # session summaries kept (spec §11)
MAX_RULES = 5  # feedback rules kept; the oldest goes first (spec §11)
# 0 is a new file or a database of before the stamp, which has the tables of version 1
SCHEMA_VERSION = 1


class SchemaVersionError(RuntimeError):
    """The database was written by code with another schema; it is left as it is."""


DDL = """
CREATE TABLE IF NOT EXISTS sessions (
    id          INTEGER PRIMARY KEY,
    team        TEXT NOT NULL,
    started_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id          INTEGER PRIMARY KEY,
    session_id  INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    role        TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    text        TEXT NOT NULL,
    meta        TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS labels (
    session_id  INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    n           INTEGER NOT NULL,
    chunk_id    TEXT NOT NULL,
    PRIMARY KEY (session_id, n)
);
CREATE TABLE IF NOT EXISTS facts (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS feedback_rules (
    id          INTEGER PRIMARY KEY,
    rule        TEXT NOT NULL UNIQUE,
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rejections (
    id                 INTEGER PRIMARY KEY,
    architecture_id    TEXT NOT NULL,
    best_practice      TEXT NOT NULL,
    reason             TEXT NOT NULL,
    architecture_hash  TEXT NOT NULL,
    created_at         TEXT NOT NULL,
    UNIQUE (architecture_id, best_practice, architecture_hash)
);
CREATE TABLE IF NOT EXISTS episodes (
    id          INTEGER PRIMARY KEY,
    session_id  INTEGER NOT NULL,
    text        TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS findings (
    id                 INTEGER PRIMARY KEY,
    architecture_id    TEXT NOT NULL,
    pillar             TEXT NOT NULL,
    best_practice      TEXT NOT NULL,
    severity           TEXT NOT NULL,
    summary            TEXT NOT NULL,
    source_chunk_id    TEXT NOT NULL,
    status             TEXT NOT NULL CHECK (status IN ('open', 'resolved')),
    architecture_hash  TEXT NOT NULL,
    opened_at          TEXT NOT NULL,
    resolved_at        TEXT,
    reopened_count     INTEGER NOT NULL DEFAULT 0,
    UNIQUE (architecture_id, best_practice)
);
CREATE TABLE IF NOT EXISTS scores (
    id          INTEGER PRIMARY KEY,
    session_id  INTEGER NOT NULL,
    trace_id    TEXT NOT NULL,
    value       INTEGER NOT NULL,
    comment     TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
"""
# episodes and scores carry a session id but no foreign key: they outlive the purge of their session.

# Added in step 41; runs on every open (see the module docstring for the rule).
DDL_CONVERSATIONS = """
CREATE TABLE IF NOT EXISTS conversations (
    token       TEXT PRIMARY KEY,
    session_id  INTEGER NOT NULL UNIQUE REFERENCES sessions(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS session_architectures (
    session_id         INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    architecture_id    TEXT NOT NULL,
    architecture_hash  TEXT NOT NULL,
    seq                INTEGER NOT NULL,
    PRIMARY KEY (session_id, architecture_id)
);
"""


class StoredMessage(BaseModel):
    role: Role
    text: str
    meta: dict
    created_at: datetime


class FindingRow(BaseModel):
    id: int | None
    architecture_id: str
    pillar: str
    best_practice: str
    severity: str
    summary: str
    source_chunk_id: str
    status: FindingStatus
    architecture_hash: str
    opened_at: date
    resolved_at: date | None
    reopened_count: int = 0


class RecordOutcome(BaseModel):
    status: Literal["recorded", "already_open", "reopened"]
    finding_id: int
    since: date | None  # the date the open row was opened; set for `already_open` only


class Store:
    def __init__(self, path: Path | str, *, busy_timeout_s: float = 10.0) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        # `timeout` is SQLite's busy timeout: how long a write waits for a lock (spec §9 "Threads")
        self._conn = sqlite3.connect(str(path), timeout=busy_timeout_s)
        self._conn.row_factory = sqlite3.Row
        found = self._conn.execute("PRAGMA user_version").fetchone()[0]
        if found not in (0, SCHEMA_VERSION):
            self._conn.close()
            raise SchemaVersionError(
                f"{path} has schema version {found}, this code needs {SCHEMA_VERSION}: "
                "move the file aside (the findings stay in it) or run the code that wrote it"
            )
        self._conn.execute("PRAGMA foreign_keys = ON")
        if found == 0:
            # a new file, or one of before the stamp: the tables of version 1 and the stamp. A
            # stamped file gets no write here; `DDL_CONVERSATIONS` below writes only when one of
            # its tables is missing (a file of before step 41, on its first open)
            self._conn.executescript(DDL)
            self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        self._conn.executescript(DDL_CONVERSATIONS)

    def close(self) -> None:
        self._conn.close()

    # sessions and messages -------------------------------------------------------------------

    def new_session(self, team: str, *, started_at: datetime | None = None) -> int:
        started = (started_at or datetime.now()).isoformat(timespec="seconds")
        with self._conn:
            cur = self._conn.execute(
                "INSERT INTO sessions (team, started_at) VALUES (?, ?)", (team, started)
            )
        return int(cur.lastrowid)

    def add_message(self, session_id: int, role: Role, text: str, meta: dict) -> None:
        with self._conn:
            self._insert_message(session_id, role, text, meta)

    def add_exchange(
        self, session_id: int, question: str, answer: str, meta: dict
    ) -> None:
        """One turn, the question and its answer, in one transaction: both rows or neither."""
        with self._conn:
            self._insert_message(session_id, "user", question, {})
            self._insert_message(session_id, "assistant", answer, meta)

    def _insert_message(
        self, session_id: int, role: Role, text: str, meta: dict
    ) -> None:
        self._conn.execute(
            "INSERT INTO messages (session_id, role, text, meta, created_at) VALUES (?, ?, ?, ?, ?)",
            (session_id, role, text, json.dumps(meta), datetime.now().isoformat()),
        )

    def history(self, session_id: int) -> list[StoredMessage]:
        rows = self._conn.execute(
            "SELECT role, text, meta, created_at FROM messages WHERE session_id = ? ORDER BY id",
            (session_id,),
        ).fetchall()
        return [
            StoredMessage(
                role=r["role"],
                text=r["text"],
                meta=json.loads(r["meta"]),
                created_at=datetime.fromisoformat(r["created_at"]),
            )
            for r in rows
        ]

    def purge_sessions(self, today: date, days: int = 30) -> int:
        """Delete sessions started more than `days` ago, with their messages and labels.

        Episodes, scores and findings stay: they have no foreign key to `sessions`.
        """
        cutoff = datetime.combine(today - timedelta(days=days), datetime.min.time())
        with self._conn:
            cur = self._conn.execute(
                "DELETE FROM sessions WHERE started_at < ?",
                (cutoff.isoformat(timespec="seconds"),),
            )
        return cur.rowcount

    # conversations and the architectures a session read (step 41) -----------------------------

    def add_conversation(self, token: str, session_id: int) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO conversations (token, session_id) VALUES (?, ?)",
                (token, session_id),
            )

    def conversation_session(self, token: str) -> int | None:
        row = self._conn.execute(
            "SELECT session_id FROM conversations WHERE token = ?", (token,)
        ).fetchone()
        return None if row is None else int(row["session_id"])

    def exchanges(self, session_id: int) -> int:
        """The number of stored user messages: one per question asked."""
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM messages WHERE session_id = ? AND role = 'user'",
            (session_id,),
        ).fetchone()
        return int(row["n"])

    def _last_exchange(self, session_id: int, trace_id: str) -> tuple[int, int] | None:
        """The ids (question, answer) of the session's last exchange when the request `trace_id`
        stored it; None when the last rows are not that exchange."""
        rows = self._conn.execute(
            "SELECT id, role, meta FROM messages WHERE session_id = ? ORDER BY id DESC LIMIT 2",
            (session_id,),
        ).fetchall()
        if len(rows) != 2:
            return None
        answer, question = rows
        if (answer["role"], question["role"]) != ("assistant", "user"):
            return None
        if json.loads(answer["meta"]).get("trace_id") != trace_id:
            return None
        return int(question["id"]), int(answer["id"])

    def drop_exchange(self, session_id: int, trace_id: str) -> bool:
        """Delete the last exchange when the request `trace_id` stored it (a follow-up of the
        service whose answer the client never got, step 41); True when it was deleted."""
        ids = self._last_exchange(session_id, trace_id)
        if ids is None:
            return False
        with self._conn:
            self._conn.execute("DELETE FROM messages WHERE id IN (?, ?)", ids)
        return True

    def set_answer(self, session_id: int, trace_id: str, text: str) -> bool:
        """Replace the stored answer of the last exchange when the request `trace_id` stored it
        (the service stores the answer its client got, step 41); True when it was replaced."""
        ids = self._last_exchange(session_id, trace_id)
        if ids is None:
            return False
        with self._conn:
            self._conn.execute(
                "UPDATE messages SET text = ? WHERE id = ?", (text, ids[1])
            )
        return True

    def note_architecture(
        self, session_id: int, architecture_id: str, architecture_hash: str
    ) -> None:
        """Record a read; one statement, so a read again moves it to the end (largest `seq`)."""
        with self._conn:
            self._conn.execute(
                "INSERT INTO session_architectures"
                " (session_id, architecture_id, architecture_hash, seq)"
                " VALUES (?, ?, ?, (SELECT COALESCE(MAX(seq), 0) + 1"
                " FROM session_architectures WHERE session_id = ?))"
                " ON CONFLICT (session_id, architecture_id) DO UPDATE SET"
                " architecture_hash = excluded.architecture_hash,"
                " seq = (SELECT COALESCE(MAX(seq), 0) + 1"
                " FROM session_architectures WHERE session_id = ?)",
                (
                    session_id,
                    architecture_id,
                    architecture_hash,
                    session_id,
                    session_id,
                ),
            )

    def architectures(self, session_id: int) -> dict[str, str]:
        """id -> hash in the order read; the one read last is last."""
        rows = self._conn.execute(
            "SELECT architecture_id, architecture_hash FROM session_architectures"
            " WHERE session_id = ? ORDER BY seq",
            (session_id,),
        ).fetchall()
        return {r["architecture_id"]: r["architecture_hash"] for r in rows}

    def forget_architecture(self, session_id: int, architecture_id: str) -> None:
        with self._conn:
            self._conn.execute(
                "DELETE FROM session_architectures"
                " WHERE session_id = ? AND architecture_id = ?",
                (session_id, architecture_id),
            )

    # session labels (spec §10) -----------------------------------------------------------------

    def add_labels(self, session_id: int, labels: dict[str, str]) -> None:
        """Store `{"S6": chunk_id, …}`; a label always means one chunk inside one session."""
        with self._conn:
            self._conn.executemany(
                "INSERT INTO labels (session_id, n, chunk_id) VALUES (?, ?, ?)",
                [
                    (session_id, _label_number(label), chunk_id)
                    for label, chunk_id in labels.items()
                ],
            )

    def label_map(self, session_id: int) -> dict[str, str]:
        rows = self._conn.execute(
            "SELECT n, chunk_id FROM labels WHERE session_id = ? ORDER BY n",
            (session_id,),
        ).fetchall()
        return {f"S{r['n']}": r["chunk_id"] for r in rows}

    def next_label(self, session_id: int) -> int:
        row = self._conn.execute(
            "SELECT MAX(n) AS n FROM labels WHERE session_id = ?", (session_id,)
        ).fetchone()
        return (row["n"] or 0) + 1

    # episodes (spec §11; the deterministic summary text is built in Task 24.3) -----------------

    def add_episode(
        self, session_id: int, text: str, created_at: datetime | None = None
    ) -> None:
        created = (created_at or datetime.now()).isoformat()
        with self._conn:
            self._conn.execute(
                "INSERT INTO episodes (session_id, text, created_at) VALUES (?, ?, ?)",
                (session_id, text, created),
            )
            # at most MAX_EPISODES are kept; the oldest goes first (spec §11)
            self._conn.execute(
                "DELETE FROM episodes WHERE id NOT IN "
                "(SELECT id FROM episodes ORDER BY id DESC LIMIT ?)",
                (MAX_EPISODES,),
            )

    def episodes(self) -> list[str]:
        rows = self._conn.execute("SELECT text FROM episodes ORDER BY id").fetchall()
        return [r["text"] for r in rows]

    # facts about the user (spec §11, D24): three keys, a new value replaces the old one -------------

    def set_fact(self, key: str, value: str, now: datetime | None = None) -> str | None:
        """Save `key=value`; return the value it replaced, if any."""
        with self._conn:
            row = self._conn.execute(
                "SELECT value FROM facts WHERE key = ?", (key,)
            ).fetchone()
            self._conn.execute(
                "INSERT INTO facts (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (key, value, (now or datetime.now()).isoformat(timespec="seconds")),
            )
        return row["value"] if row else None

    def facts(self) -> dict[str, str]:
        rows = self._conn.execute(
            "SELECT key, value FROM facts ORDER BY key"
        ).fetchall()
        return {r["key"]: r["value"] for r in rows}

    # feedback (spec §11): rules, rejections, scores ------------------------------------------

    def add_rule(self, rule: str) -> None:
        """A rule for the form of later answers, from `/down <comment>`: no duplicates, at most 5."""
        with self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO feedback_rules (rule, created_at) VALUES (?, ?)",
                (rule, datetime.now().isoformat()),
            )
            self._conn.execute(
                "DELETE FROM feedback_rules WHERE id NOT IN "
                "(SELECT id FROM feedback_rules ORDER BY id DESC LIMIT ?)",
                (MAX_RULES,),
            )

    def rules(self) -> list[str]:
        rows = self._conn.execute(
            "SELECT rule FROM feedback_rules ORDER BY id"
        ).fetchall()
        return [r["rule"] for r in rows]

    def add_rejection(
        self,
        architecture_id: str,
        best_practice: str,
        reason: str,
        architecture_hash: str,
        on: date,
    ) -> None:
        """`/reject`: valid for this version of the architecture only (its hash)."""
        with self._conn:
            self._conn.execute(
                "INSERT INTO rejections (architecture_id, best_practice, reason, architecture_hash, "
                "created_at) VALUES (?, ?, ?, ?, ?) ON CONFLICT(architecture_id, best_practice, "
                "architecture_hash) DO UPDATE SET reason = excluded.reason, created_at = excluded.created_at",
                (
                    architecture_id,
                    best_practice,
                    reason,
                    architecture_hash,
                    on.isoformat(),
                ),
            )

    def rejections(self, architecture_id: str, architecture_hash: str) -> list[dict]:
        rows = self._conn.execute(
            "SELECT best_practice, reason, created_at FROM rejections "
            "WHERE architecture_id = ? AND architecture_hash = ? ORDER BY id",
            (architecture_id, architecture_hash),
        ).fetchall()
        return [dict(r) for r in rows]

    def add_score(
        self, session_id: int, trace_id: str, value: int, comment: str
    ) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO scores (session_id, trace_id, value, comment, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (session_id, trace_id, value, comment, datetime.now().isoformat()),
            )

    def scores(self) -> list[dict]:
        rows = self._conn.execute(
            "SELECT trace_id, value, comment FROM scores ORDER BY id"
        ).fetchall()
        return [dict(r) for r in rows]

    def delete_fact(self, key: str) -> bool:
        with self._conn:
            cur = self._conn.execute("DELETE FROM facts WHERE key = ?", (key,))
        return cur.rowcount == 1

    # findings registry (D13, ADR-0010) ---------------------------------------------------------

    def insert_or_reopen_finding(self, f: FindingRow) -> RecordOutcome:
        """Insert a new finding, report an open one, or reopen a resolved one, in one transaction.

        An open row is reported and not changed (spec §11 edge cases). A resolved row is reopened
        with the new evidence and the architecture version it was seen on.

        `BEGIN IMMEDIATE` takes the write lock before the look at the row. Without it sqlite3 opens
        the transaction only at the first INSERT or UPDATE, so two connections could both see "no
        row" and both insert (review v1, P2-08).
        """
        with self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                "SELECT id, status, opened_at FROM findings "
                "WHERE architecture_id = ? AND best_practice = ?",
                (f.architecture_id, f.best_practice),
            ).fetchone()
            if row is None:
                cur = self._conn.execute(
                    "INSERT INTO findings (architecture_id, pillar, best_practice, severity, summary, "
                    "source_chunk_id, status, architecture_hash, opened_at, resolved_at, reopened_count) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?, NULL, 0)",
                    (
                        f.architecture_id,
                        f.pillar,
                        f.best_practice,
                        f.severity,
                        f.summary,
                        f.source_chunk_id,
                        f.architecture_hash,
                        f.opened_at.isoformat(),
                    ),
                )
                return RecordOutcome(
                    status="recorded", finding_id=int(cur.lastrowid), since=None
                )
            if row["status"] == "open":
                return RecordOutcome(
                    status="already_open",
                    finding_id=row["id"],
                    since=date.fromisoformat(row["opened_at"]),
                )
            self._conn.execute(
                "UPDATE findings SET status = 'open', resolved_at = NULL, "
                "reopened_count = reopened_count + 1, architecture_hash = ?, severity = ?, "
                "summary = ?, source_chunk_id = ? WHERE id = ?",
                (
                    f.architecture_hash,
                    f.severity,
                    f.summary,
                    f.source_chunk_id,
                    row["id"],
                ),
            )
            return RecordOutcome(status="reopened", finding_id=row["id"], since=None)

    def resolve_finding(self, finding_id: int, today: date) -> bool:
        with self._conn:
            cur = self._conn.execute(
                "UPDATE findings SET status = 'resolved', resolved_at = ? "
                "WHERE id = ? AND status = 'open'",
                (today.isoformat(), finding_id),
            )
        return cur.rowcount == 1

    def findings(self, status: FindingStatus | None = None) -> list[FindingRow]:
        sql = "SELECT * FROM findings"
        params: tuple = ()
        if status is not None:
            sql += " WHERE status = ?"
            params = (status,)
        rows = self._conn.execute(sql + " ORDER BY id", params).fetchall()
        return [FindingRow(**dict(r)) for r in rows]

    def find_finding(
        self, architecture_id: str, best_practice: str
    ) -> FindingRow | None:
        """The row of one idempotency key, if any (record_finding checks it before asking)."""
        row = self._conn.execute(
            "SELECT * FROM findings WHERE architecture_id = ? AND best_practice = ?",
            (architecture_id, best_practice),
        ).fetchone()
        return FindingRow(**dict(row)) if row else None


def _label_number(label: str) -> int:
    """`"S12"` or `"[S12]"` → 12."""
    return int(label.strip("[]").removeprefix("S"))
