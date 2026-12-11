"""Keys, key names, teams and demo mode (spec §7 "Keys").

- `API_KEYS` holds `name:key:team` entries separated by commas. The table keeps the sha256 of each
  key, never the key: a dump of the process state, a log line or a trace cannot leak it. Only the
  *name* of a key travels further (Redis, logs, traces).
- A key has at least 16 characters, and a refusal of the table never quotes a field of it.
- A key is compared with `hmac.compare_digest` against every entry, so the time of a refusal does not
  tell how many characters of a key were right.
- Demo mode (`DEMO_KEY_NAME`): a request **without** a key is the demo key's request. A request with
  a wrong key is still 401: demo mode opens the door to visitors without a key, not to bad keys.
"""

import hashlib
import hmac
import re
from dataclasses import dataclass

from src.api.errors import ApiError
from src.mcp_server.registry import TEAM_RE

NAME_RE = r"^[a-z0-9][a-z0-9_-]{0,39}$"
# A key is a secret, a name is a short label: a 16-character floor refuses a table whose name and
# key were swapped (the name lands where the key goes), so a key is never taken for a name and
# written to a log or a trace.
MIN_KEY_CHARS = 16


@dataclass(frozen=True)
class Caller:
    name: str
    team: str
    demo: bool


def _digest(key: str) -> bytes:
    return hashlib.sha256(key.encode("utf-8")).digest()


class KeyTable:
    def __init__(self, entries: list[tuple[str, bytes, str]]):
        self._entries = entries  # (name, sha256 of the key, team)
        self.names = [name for name, _, _ in entries]
        self.teams = {team for _, _, team in entries}

    def __repr__(self) -> str:
        return f"KeyTable(names={self.names})"

    @classmethod
    def parse(cls, spec: str) -> "KeyTable":
        entries: list[tuple[str, bytes, str]] = []
        for n, item in enumerate(filter(None, (p.strip() for p in spec.split(","))), 1):
            parts = item.split(":")
            # The message names the entry by its position only and never echoes a field: with the
            # fields in the wrong order, the "name" or the "team" may be the key.
            where = f"API_KEYS entry {n}"
            if len(parts) != 3:
                raise ValueError(f"{where}: expected name:key:team")
            name, key, team = (p.strip() for p in parts)
            if not re.fullmatch(NAME_RE, name):
                raise ValueError(f"{where}: the name does not match {NAME_RE}")
            if len(key) < MIN_KEY_CHARS:
                raise ValueError(
                    f"{where}: the key is shorter than {MIN_KEY_CHARS} characters"
                    " (are the fields in the order name:key:team?)"
                )
            if not re.fullmatch(TEAM_RE, team):
                raise ValueError(f"{where}: the team does not match {TEAM_RE}")
            if name in (e[0] for e in entries):
                raise ValueError(f"{where}: its name is used by an earlier entry")
            digest = _digest(key)
            if any(hmac.compare_digest(digest, e[1]) for e in entries):
                raise ValueError(f"{where}: its key is used by an earlier entry")
            entries.append((name, digest, team))
        return cls(entries)

    def find(self, key: str) -> Caller | None:
        digest = _digest(key)
        found = None
        for name, known, team in self._entries:  # every entry is compared, found or not
            if hmac.compare_digest(digest, known):
                found = Caller(name=name, team=team, demo=False)
        return found

    def by_name(self, name: str) -> Caller | None:
        for known, _, team in self._entries:
            if known == name:
                return Caller(name=known, team=team, demo=False)
        return None


def resolve(keys: KeyTable, demo_key_name: str | None, header: str | None) -> Caller:
    """The caller of a request from its `X-API-Key` header; ApiError 401 when there is none."""
    if not header:
        if demo_key_name:
            demo = keys.by_name(demo_key_name)
            if demo is not None:
                return Caller(name=demo.name, team=demo.team, demo=True)
        raise ApiError(401, "missing_key", "send your key in the X-API-Key header")
    caller = keys.find(header)
    if caller is None:
        raise ApiError(401, "unknown_key", "the key in X-API-Key is not known")
    return caller
