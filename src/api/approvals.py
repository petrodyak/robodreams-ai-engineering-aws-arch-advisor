"""The approval queue: findings the agent proposed, waiting for a person (spec §9, ADR-0016).

- **A file of its own** per team, `var/api/<team>.approvals.db`, with its own connection, DDL and
  `PRAGMA user_version`: the HW 3 store, its tables and `SCHEMA_VERSION` are not touched, and the
  CLI's `var/agent.db` never has an approvals table.
- **Opened on first use.** A team that never proposed anything has no file; reading the queue of
  such a team is an empty list, not a new file.
- **One pending row per proposal.** A partial unique index on (architecture, best practice,
  architecture hash) of the pending rows: the same finding proposed twice, by one request or by
  two, is one row (the first one's text). Once decided, the same finding may be proposed again;
  the HW 3 checks (a rejection, an open finding) refuse it before it gets here.
- **A decision is made once.** `decide` changes a pending row only; a second decision returns the
  stored one, whatever it asks.
- Like the HW 3 store, the connection belongs to the thread that opened it: the event loop's.

**Deciding** (`approve`, `reject`). The two files are not written in one transaction: the finding
(or the rejection) is written first, then the approval is marked. The HW 3 idempotency key makes a
repeated write harmless, so a crash between the two is repaired by sending the decision again.
`approve` refuses an approval whose architecture changed or is gone (409 `stale_approval`): the
person saw a finding about a version that no longer exists. There is no `await` between the two
writes, so two decisions of one approval in this process cannot interleave there.
"""

import sqlite3
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from src.agent.findings import Proposal
from src.agent.mcp_client import UNAVAILABLE
from src.agent.store import FindingRow
from src.agent.tools import execute
from src.api.errors import ApiError

if TYPE_CHECKING:
    from src.api.runs import TeamRuntime

MCP_RETRY_AFTER_S = 5
# what `execute` and the MCP client say when the server did not answer (not an answer of the server)
NO_ANSWER = (UNAVAILABLE, "ERROR: service unavailable")

APPROVALS_SCHEMA_VERSION = 1
Status = Literal["pending", "approved", "rejected"]

DDL = """
CREATE TABLE IF NOT EXISTS approvals (
    id                 INTEGER PRIMARY KEY,
    architecture_id    TEXT NOT NULL,
    best_practice      TEXT NOT NULL,
    pillar             TEXT NOT NULL,
    severity           TEXT NOT NULL,
    summary            TEXT NOT NULL,
    source_label       TEXT NOT NULL,
    source_chunk_id    TEXT NOT NULL,
    architecture_hash  TEXT NOT NULL,
    status             TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected')),
    key_name           TEXT NOT NULL,
    trace_id           TEXT NOT NULL,
    created_at         TEXT NOT NULL,
    decided_at         TEXT,
    decided_by         TEXT,
    reason             TEXT,
    finding_id         INTEGER,
    outcome            TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_pending_per_proposal
    ON approvals (architecture_id, best_practice, architecture_hash)
    WHERE status = 'pending';
"""


class Approval(Proposal):
    id: int
    status: Status
    key_name: str
    trace_id: str
    created_at: datetime
    decided_at: datetime | None = None
    decided_by: str | None = None
    reason: str | None = None
    finding_id: int | None = None
    outcome: str | None = None


class ApprovalStore:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self._conn: sqlite3.Connection | None = None

    def _open(self) -> sqlite3.Connection:
        if self._conn is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self.path)
            conn.row_factory = sqlite3.Row
            found = conn.execute("PRAGMA user_version").fetchone()[0]
            if found not in (0, APPROVALS_SCHEMA_VERSION):
                conn.close()
                raise RuntimeError(
                    f"{self.path} has schema version {found}, this code needs "
                    f"{APPROVALS_SCHEMA_VERSION}: move the file aside"
                )
            if found == 0:
                conn.executescript(DDL)
                conn.execute(f"PRAGMA user_version = {APPROVALS_SCHEMA_VERSION}")
            self._conn = conn
        return self._conn

    def open(self) -> None:
        """Open (and create) the file now: a file that cannot be opened fails at the start."""
        self._open()

    def _reader(self) -> sqlite3.Connection | None:
        """The connection for a read; None when the file was never written (nothing to read)."""
        if self._conn is None and not self.path.exists():
            return None
        return self._open()

    def add(
        self, p: Proposal, *, key_name: str, trace_id: str, now: datetime
    ) -> Approval:
        """A new pending row, or the pending row this proposal already has."""
        conn = self._open()
        with conn:
            conn.execute(
                "INSERT OR IGNORE INTO approvals (architecture_id, best_practice, pillar, "
                "severity, summary, source_label, source_chunk_id, architecture_hash, status, "
                "key_name, trace_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)",
                (
                    p.architecture_id,
                    p.best_practice,
                    p.pillar,
                    p.severity,
                    p.summary,
                    p.source_label,
                    p.source_chunk_id,
                    p.architecture_hash,
                    key_name,
                    trace_id,
                    now.isoformat(),
                ),
            )
            row = conn.execute(
                "SELECT * FROM approvals WHERE architecture_id = ? AND best_practice = ? "
                "AND architecture_hash = ? AND status = 'pending'",
                (p.architecture_id, p.best_practice, p.architecture_hash),
            ).fetchone()
        return Approval(**dict(row))

    def get(self, approval_id: int) -> Approval | None:
        conn = self._reader()
        if conn is None:
            return None
        row = conn.execute(
            "SELECT * FROM approvals WHERE id = ?", (approval_id,)
        ).fetchone()
        return None if row is None else Approval(**dict(row))

    def pending(self) -> list[Approval]:
        conn = self._reader()
        if conn is None:
            return []
        rows = conn.execute(
            "SELECT * FROM approvals WHERE status = 'pending' ORDER BY id"
        ).fetchall()
        return [Approval(**dict(r)) for r in rows]

    def decided(
        self, statuses: tuple[Status, ...] = ("approved", "rejected"), *, limit: int
    ) -> list[Approval]:
        """The decided rows of `statuses`, the last decision first, at most `limit` (patch 40.21).

        The history a person reads on the page: what was approved or rejected, when and by whom.
        Ties of `decided_at` (one ISO string, so one microsecond) are broken by id, the later first.
        """
        if not statuses or "pending" in statuses:
            raise ValueError(f"decided rows are approved or rejected, not {statuses!r}")
        conn = self._reader()
        if conn is None:
            return []
        marks = ", ".join("?" * len(statuses))
        rows = conn.execute(
            f"SELECT * FROM approvals WHERE status IN ({marks}) "
            "ORDER BY decided_at DESC, id DESC LIMIT ?",
            (*statuses, limit),
        ).fetchall()
        return [Approval(**dict(r)) for r in rows]

    def decide(
        self,
        approval_id: int,
        status: Status,
        *,
        by: str,
        reason: str | None,
        finding_id: int | None,
        outcome: str | None,
        now: datetime,
    ) -> Approval:
        """Marks a pending row decided; a decided row is returned as it is (the first decision)."""
        if status not in ("approved", "rejected"):
            raise ValueError(f"a decision is approved or rejected, not {status!r}")
        conn = self._open()
        with conn:
            conn.execute(
                "UPDATE approvals SET status = ?, decided_at = ?, decided_by = ?, reason = ?, "
                "finding_id = ?, outcome = ? WHERE id = ? AND status = 'pending'",
                (status, now.isoformat(), by, reason, finding_id, outcome, approval_id),
            )
        decided = self.get(approval_id)
        if decided is None:
            raise KeyError(f"no approval {approval_id}")
        return decided

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None


def registry_busy(then: str = "the approval stays pending, try again") -> ApiError:
    """The team's MCP server gave no answer. `then` is what the caller is told to do: a route
    that only reads the registry says "try again", since no approval is part of its call."""
    return ApiError(
        503,
        "busy",
        f"the architecture registry does not answer; {then}",
        retry_after=MCP_RETRY_AFTER_S,
    )


async def current_hash(
    team: "TeamRuntime", architecture_id: str, *, timeout: float
) -> str | None:
    """The hash of the architecture as the registry holds it now; None when it is not there.

    Read through the team's MCP server, the way the agent read it (`get_architecture` and its
    checks), so the hash is computed as the one in the approval was.
    """
    if team.mcp is None:  # its server did not start
        raise registry_busy()
    hashes: dict[str, str] = {}
    entries = team.mcp.entries([], arch_hashes=hashes, timeout=timeout)
    outcome = await execute(
        "get_architecture",
        {"architecture_id": architecture_id},
        entries,
        timeout=timeout,
    )
    if not outcome.is_error:
        return hashes[architecture_id]
    if outcome.text.startswith(NO_ANSWER):
        raise registry_busy()
    return None  # not found, not this team's, or not a valid architecture any more


def approve(
    a: Approval,
    *,
    team: "TeamRuntime",
    current: str | None,
    by: str,
    today: date,
    now: datetime,
) -> Approval:
    """Writes the proposed finding (the HW 3 write), then marks the approval approved."""
    if a.status != "pending":
        return a
    if current != a.architecture_hash:
        raise ApiError(
            409,
            "stale_approval",
            f"{a.architecture_id} changed or is gone since the finding was proposed; "
            "reject it, or review the architecture again",
        )
    outcome = team.store.insert_or_reopen_finding(
        FindingRow(
            id=None,
            architecture_id=a.architecture_id,
            pillar=a.pillar,
            best_practice=a.best_practice,
            severity=a.severity,
            summary=a.summary,
            source_chunk_id=a.source_chunk_id,
            status="open",
            architecture_hash=a.architecture_hash,
            opened_at=today,
            resolved_at=None,
        )
    )
    return team.approvals.decide(
        a.id,
        "approved",
        by=by,
        reason=None,
        finding_id=outcome.finding_id,
        outcome=outcome.status,
        now=now,
    )


def reject(
    a: Approval,
    *,
    team: "TeamRuntime",
    by: str,
    reason: str,
    today: date,
    now: datetime,
) -> Approval:
    """What `/reject` of the CLI does, for the proposed version; then marks the approval rejected."""
    if a.status != "pending":
        return a
    store = team.store
    store.add_rejection(
        a.architecture_id, a.best_practice, reason, a.architecture_hash, today
    )
    open_row = store.find_finding(a.architecture_id, a.best_practice)
    # only a finding of the version this approval was proposed on: an approval of an older version
    # can be rejected after a finding of the current one was approved (review I2)
    if (
        open_row is not None
        and open_row.status == "open"
        and open_row.architecture_hash == a.architecture_hash
    ):
        store.resolve_finding(open_row.id, today)  # the reason is in the rejection
    return team.approvals.decide(
        a.id,
        "rejected",
        by=by,
        reason=reason,
        finding_id=None,
        outcome="rejected",
        now=now,
    )
