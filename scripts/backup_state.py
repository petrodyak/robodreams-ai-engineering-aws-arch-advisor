"""Copy every team database to var/backup/<date>/ (P13): `make backup`, nightly from cron.

Usage: uv run python scripts/backup_state.py [--source var/api] [--dest var/backup]

`sqlite3.Connection.backup` copies a consistent snapshot while the service keeps writing (a plain
`cp` of a database in WAL mode can give a file that does not open). Only committed data is copied.
The source folder defaults to `var_dir` of config/api.yaml (the VAR_DIR variable replaces it).
"""

import argparse
import os
import sqlite3
import sys
from datetime import UTC, date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def backup(source: Path, dest: Path, day: date | None = None) -> list[Path]:
    """Copy every `*.db` of `source` into `dest/<day>/`; return the copies."""
    day = day or datetime.now(UTC).date()
    target_dir = dest / day.isoformat()
    target_dir.mkdir(parents=True, exist_ok=True)
    copies = []
    for db in sorted(source.glob("*.db")):
        target = target_dir / db.name
        target.unlink(missing_ok=True)  # a second run on the same day replaces the copy
        src = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        dst = sqlite3.connect(target)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        copies.append(target)
    return copies


def _default_source() -> Path:
    # read the one key directly: load_settings also validates API_KEYS, which a cron job may lack
    import yaml

    var_dir = os.environ.get("VAR_DIR", "").strip()
    if not var_dir:
        cfg = yaml.safe_load((ROOT / "config" / "api.yaml").read_text(encoding="utf-8"))
        var_dir = cfg["var_dir"]
    return ROOT / Path(var_dir).expanduser()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source", type=Path, default=None)
    parser.add_argument("--dest", type=Path, default=ROOT / "var" / "backup")
    args = parser.parse_args()
    source = args.source or _default_source()
    if not source.is_dir():
        print(f"no database folder at {source}")
        return 1
    copies = backup(source, args.dest)
    for path in copies:
        print(f"backed up {path}")
    print(f"{len(copies)} database(s) copied to {args.dest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
