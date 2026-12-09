"""Architectures added and changed over the API (patch 40.13, design 2026-12-09, ADR-0020).

An added architecture is a file of the team's folder under `<var_dir>/architectures/`, the second
root of the registry: the team's MCP server reads it after the shipped registry, so a review, the
approvals and a conversation see it as they see a shipped one. The model has no tool that writes
here; this module, called by `PUT /v1/architectures/{id}`, is the only writer.

- **The registry's own checks.** The path comes from `team_dir` / `resolve_path` of
  `src/mcp_server/registry.py` (no link, inside the team's folder, the id by its pattern), and the
  document is built as the registry's `Architecture`, so the server loads exactly what is written.
- **Read by a model, unreviewed.** A shipped file was read by a person; an added one was not. So
  every text is checked for an instruction to the model (`blocked_field`, as typed and as stored)
  and stored with personal data masked (`masked`, ADR-0019 as amended by patch 40.3).
- **One writer at a time.** No function here awaits: the service is one process (patch 40.5), so
  the count of the limit, the checks and the rename of one save cannot interleave with another.
  The file is written to a temporary name and renamed, so a reader never sees half of it.
"""

import json
import os
import uuid
from collections.abc import Iterator
from datetime import date
from pathlib import Path

from src.api.errors import ApiError
from src.api.guardrails import injection, pii
from src.api.runs import NOT_READY_RETRY_S
from src.api.schemas import ArchitectureBody, ComponentBody
from src.mcp_server.registry import REGISTRY, Architecture, resolve_path, team_dir


def _texts(body: ArchitectureBody) -> Iterator[tuple[str, str]]:
    """(field, text) of every text a model will read, in the order a refusal names the first."""
    yield "name", body.name
    yield "description", body.description
    for i, component in enumerate(body.components):
        where = f"components.{i}"
        yield f"{where}.service", component.service
        yield f"{where}.purpose", component.purpose
        for key, value in component.settings.items():
            yield f"{where}.settings", key.replace("_", " ")
            if isinstance(value, str):
                yield f"{where}.settings", value


def _joined(body: ArchitectureBody) -> Iterator[tuple[str, str]]:
    """The texts a model reads together: a setting's key with its value, then the whole document.

    The model reads the file as one text, so an instruction split over a key and its value, or
    over the name and the description, is still one instruction (final review, 09.12).
    """
    for i, component in enumerate(body.components):
        for key, value in component.settings.items():
            if isinstance(value, str):
                yield f"components.{i}.settings", f"{key.replace('_', ' ')} {value}"
    yield "document", " ".join(text for _field, text in _texts(body))


def blocked_field(body: ArchitectureBody) -> tuple[str, str] | None:
    """(field, family) of the first text that reads as an instruction, as typed or as stored.

    Each text alone first, so a refusal names the narrowest field it can.
    """
    for field, text in (*_texts(body), *_joined(body)):
        family = injection.check(text) or injection.check(pii.redact_for_memory(text))
        if family is not None:
            return field, family
    return None


def _mask(value: object) -> object:
    return pii.redact_for_memory(value) if isinstance(value, str) else value


def masked(body: ArchitectureBody) -> ArchitectureBody:
    """Every text with personal data masked; keys, numbers and booleans as they are."""
    components = [
        ComponentBody.model_construct(
            service=pii.redact_for_memory(c.service),
            purpose=pii.redact_for_memory(c.purpose),
            settings={k: _mask(v) for k, v in c.settings.items()},
        )
        for c in body.components
    ]
    return body.model_copy(
        update={
            "name": pii.redact_for_memory(body.name),
            "description": pii.redact_for_memory(body.description),
            "components": components,
        }
    )


def added_ids(root: Path, team: str) -> set[str]:
    """The ids of the team's added architectures, by file name only."""
    folder = root / team
    if not folder.is_dir():
        return set()
    return {path.stem for path in folder.glob("*.json")}


def _unwritable() -> ApiError:
    return ApiError(
        503,
        "not_ready",
        "the folder of added architectures cannot be written; try again shortly",
        retry_after=NOT_READY_RETRY_S,
    )


def save(
    root: Path,
    team: str,
    architecture_id: str,
    body: ArchitectureBody,
    *,
    limit: int,
    today: date,
    new_only: bool = False,
) -> tuple[Architecture, bool]:
    """Write one added architecture of `team`; the document and whether it is new.

    `new_only` (the client sent `If-None-Match: *`) refuses an id the team already added, so a
    new architecture never replaces one in silence.
    """
    if resolve_path(REGISTRY, team, architecture_id).is_file():
        raise ApiError(
            409,
            "shipped_architecture",
            f"architecture {architecture_id} ships with the service; "
            "save it under another id",
        )
    try:
        folder = team_dir(root, team)  # a folder that is a link is refused here
        path = resolve_path(root, team, architecture_id)
    except ValueError:
        raise _unwritable() from None
    created = not path.is_file()
    if new_only and not created:
        raise ApiError(
            409,
            "architecture_exists",
            f"architecture {architecture_id} exists; open it with Edit to change it",
        )
    if created and len(added_ids(root, team)) >= limit:
        raise ApiError(
            409,
            "architecture_limit",
            f"your team already has {limit} added architectures",
        )
    doc = Architecture(
        id=architecture_id,
        team=team,
        updated=today,
        **masked(body).model_dump(mode="json"),
    )
    folder.mkdir(parents=True, exist_ok=True)
    # not *.json: a reader that globs the folder never sees it
    temporary = folder / f".{architecture_id}.{uuid.uuid4().hex}.tmp"
    try:
        temporary.write_text(
            json.dumps(doc.model_dump(mode="json"), indent=2, ensure_ascii=False)
            + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return doc, created
