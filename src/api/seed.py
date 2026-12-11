"""The memory seed of a team and the rebuild of the sandbox team (spec §7, D46, D47).

- A request through the API reads a team's facts and feedback rules and changes neither (D46). A
  team's memory comes from `data/api/memory/<team>.json`, a file in Git: it changes by a commit and
  a restart. Each fact is validated with the HW 3 argument model of `remember`, so the seed cannot
  hold a value the agent itself would have refused.
- `apply_seed` makes the facts equal to the seed. Rules are only added: the HW 3 store has no call
  that deletes a rule and its schema is not changed (§9), so a rule removed from a seed stays in a
  database that is not rebuilt (spec §24). The sandbox team is rebuilt at every start, so there it
  goes away.
- `rebuild_sandbox` renames, it never deletes: one generation is kept as `<file>.prev`, so a wrong
  `DEMO_KEY_NAME` cannot lose a team's findings for good. The team's folder of architectures added
  over the API is renamed the same way (patch 40.13), to `<team>.prev`.
"""

import hashlib
import shutil
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.agent.context import RememberArgs
from src.agent.store import MAX_RULES, Store
from src.api.settings import ADDED_DIR

SEED_DIR = Path("data/api/memory")
SANDBOX_FILES = ("{team}.db", "{team}.approvals.db")
# SQLite writes these beside a database in WAL mode
SIDE_SUFFIXES = ("", "-wal", "-shm")


class MemorySeed(BaseModel):
    model_config = ConfigDict(extra="forbid")

    facts: dict[str, str] = {}
    rules: list[str] = Field(default=[], max_length=MAX_RULES)

    @field_validator("facts")
    @classmethod
    def _facts_fit_remember(cls, facts: dict[str, str]) -> dict[str, str]:
        for key, value in facts.items():
            # raises for a key or a value that remember refuses
            RememberArgs(key=key, value=value)
        return facts


def _path(team: str, root: Path) -> Path:
    return root / f"{team}.json"


def load_seed(team: str, root: Path = SEED_DIR) -> MemorySeed:
    path = _path(team, root)
    if not path.is_file():
        return MemorySeed()
    return MemorySeed.model_validate_json(path.read_bytes())


def seed_hash(team: str, root: Path = SEED_DIR) -> str:
    """The sha256 of the seed file's bytes; "" when there is none (part of the state version, §8)."""
    path = _path(team, root)
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else ""


def apply_seed(store: Store, seed: MemorySeed) -> None:
    for key in set(store.facts()) - set(seed.facts):
        store.delete_fact(key)
    for key, value in seed.facts.items():
        store.set_fact(key, value)
    for rule in seed.rules:  # add_rule ignores a rule that is already there
        store.add_rule(rule)


def rebuild_sandbox(team: str, var_dir: Path) -> list[Path]:
    """Rename the sandbox team's files (and their -wal / -shm) to `.prev`; return what was renamed."""
    renamed = []
    for pattern in SANDBOX_FILES:
        for suffix in SIDE_SUFFIXES:
            path = var_dir / (pattern.format(team=team) + suffix)
            if path.is_file():
                # replaces an earlier .prev: one generation is kept
                path.replace(path.with_name(path.name + ".prev"))
                renamed.append(path)
    folder = var_dir / ADDED_DIR / team
    if folder.is_dir() and not folder.is_symlink():
        prev = folder.with_name(folder.name + ".prev")
        if prev.is_symlink():  # never followed: the link itself goes
            prev.unlink()
        elif prev.is_dir():
            # the earlier generation of a folder the service wrote itself (one is kept)
            shutil.rmtree(prev)
        folder.replace(prev)
        renamed.append(folder)
    return renamed
