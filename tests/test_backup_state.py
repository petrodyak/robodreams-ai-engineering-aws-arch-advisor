"""scripts/backup_state.py: a copy of every team database that opens (P13)."""

import importlib.util
import sqlite3
from datetime import date
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "backup_state.py"


def _load():
    spec = importlib.util.spec_from_file_location("backup_state", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_backup_is_a_database_that_opens(tmp_path: Path):
    src = tmp_path / "api"
    src.mkdir()
    db = src / "payments.db"
    writer = sqlite3.connect(db, isolation_level=None)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("CREATE TABLE t (n INTEGER)")
    writer.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(50)])
    # a write in progress on another connection: begun, not committed
    writer.execute("BEGIN IMMEDIATE")
    writer.execute("INSERT INTO t VALUES (999)")
    try:
        copied = _load().backup(src, tmp_path / "backup", day=date(2026, 12, 9))
    finally:
        writer.execute("ROLLBACK")
        writer.close()
    target = tmp_path / "backup" / "2026-12-09" / "payments.db"
    assert copied == [target]
    check = sqlite3.connect(target)
    try:
        assert check.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert check.execute("SELECT count(*) FROM t").fetchone() == (50,)
    finally:
        check.close()
