"""The architecture registry behind the MCP server (spec §9, D11; src/mcp_server/registry.py)."""

import json
import shutil
from pathlib import Path

import pytest

from src.mcp_server.registry import (
    REGISTRY,
    Architecture,
    InvalidArchitecture,
    find_file,
    list_roots,
    list_team,
    load_architecture,
    owner_of,
    resolve_path,
    team_dir,
)

SCHEMA_FILE = REGISTRY / "architecture.schema.json"


def _files() -> list[Path]:
    return sorted(REGISTRY.glob("*/*.json"))


def test_registry_has_the_planned_architectures():
    assert {p.stem for p in _files()} >= {
        "lakehouse-iceberg",
        "streaming-ingest",
        "payments-core",
    }


def test_registry_files_validate():
    for path in _files():
        arch = load_architecture(path)
        assert arch.team == path.parent.name, path
        assert arch.id == path.stem, path


def test_schema_file_is_current():
    expected = json.dumps(Architecture.model_json_schema(), indent=2) + "\n"
    assert SCHEMA_FILE.read_text(encoding="utf-8") == expected


@pytest.mark.parametrize(
    "bad", ["../payments/payments-core", "a/../../x", "ab", "Lakehouse", "x" * 41, ""]
)
def test_path_traversal_rejected(bad):
    with pytest.raises(ValueError):
        resolve_path(REGISTRY, "data-platform", bad)


def test_resolve_path_stays_in_team_folder():
    path = resolve_path(REGISTRY, "data-platform", "lakehouse-iceberg")
    assert path.parent == team_dir(REGISTRY, "data-platform")
    with pytest.raises(ValueError):
        team_dir(REGISTRY, "../payments")


def test_owner_of_other_team():
    assert owner_of(REGISTRY, "payments-core") == "payments"
    assert owner_of(REGISTRY, "lakehouse-iceberg") == "data-platform"
    assert owner_of(REGISTRY, "no-such-arch") is None


def test_owner_of_reads_no_file(monkeypatch):
    def spy(*_args, **_kwargs):
        raise AssertionError("owner_of must not open a file")

    monkeypatch.setattr(Path, "read_text", spy)
    monkeypatch.setattr(Path, "open", spy)
    assert owner_of(REGISTRY, "payments-core") == "payments"


def test_architecture_ids_unique_across_teams():
    stems = [p.stem for p in _files()]
    assert len(stems) == len(set(stems))


def test_list_team_only_lists_its_own_folder():
    rows, broken = list_team(REGISTRY, "data-platform")
    assert {r["architecture_id"] for r in rows} == {
        "lakehouse-iceberg",
        "streaming-ingest",
    }
    assert all(set(r) == {"architecture_id", "name", "updated"} for r in rows)
    assert broken == []


def test_broken_file_named(tmp_path: Path):
    # Review Focus 1: Petro edits an architecture by hand and breaks it
    root = tmp_path / "architectures"
    shutil.copytree(REGISTRY, root)
    path = root / "data-platform" / "streaming-ingest.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    del doc["components"][0]["service"]
    path.write_text(json.dumps(doc), encoding="utf-8")

    with pytest.raises(InvalidArchitecture) as error:
        load_architecture(path)
    assert error.value.field == "components.0.service"
    assert error.value.file == "streaming-ingest.json"
    assert "components.0.service" in str(error.value)

    rows, broken = list_team(root, "data-platform")
    assert [r["architecture_id"] for r in rows] == ["lakehouse-iceberg"]
    assert broken == ["streaming-ingest.json"]


def test_not_json_is_invalid(tmp_path: Path):
    path = tmp_path / "x-arch.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(InvalidArchitecture):
        load_architecture(path)


def test_lakehouse_has_the_planned_gaps():
    # architectures/README.md lists these; the review tasks rely on them
    arch = load_architecture(
        resolve_path(REGISTRY, "data-platform", "lakehouse-iceberg")
    )
    services = {c.service for c in arch.components}
    assert {
        "Amazon S3 Tables",
        "AWS Glue",
        "Amazon Athena",
        "AWS Lake Formation",
    } <= services
    s3 = next(c for c in arch.components if c.service == "Amazon S3 Tables")
    assert s3.settings["backup"] == "none"
    glue = next(c for c in arch.components if c.service == "AWS Glue")
    assert glue.settings["concurrent_jobs"] * glue.settings["dpus_per_job"] > 500
    assert arch.region == "eu-central-1"


# --- step 23 review fixes (25.11) ----------------------------------------------------------


def test_list_team_skips_links_out_of_the_folder(tmp_path: Path):
    # review Important 1: a symlink in a team folder must not list another team's architecture
    root = tmp_path / "architectures"
    shutil.copytree(REGISTRY, root)
    (root / "data-platform" / "mirror.json").symlink_to(
        root / "payments" / "payments-core.json"
    )
    rows, broken = list_team(root, "data-platform")
    assert "payments-core" not in {r["architecture_id"] for r in rows}
    assert "mirror.json" in broken


def test_id_must_match_file_name(tmp_path: Path):
    # review Important 2: a hand-copied file that keeps the old id
    root = tmp_path / "architectures"
    shutil.copytree(REGISTRY, root)
    folder = root / "data-platform"
    shutil.copy(folder / "streaming-ingest.json", folder / "copy-of-stream.json")
    with pytest.raises(InvalidArchitecture) as error:
        load_architecture(folder / "copy-of-stream.json")
    assert error.value.field == "id"
    rows, broken = list_team(root, "data-platform")
    assert [r["architecture_id"] for r in rows].count("streaming-ingest") == 1
    assert "copy-of-stream.json" in broken


def test_team_must_match_folder(tmp_path: Path):
    root = tmp_path / "architectures"
    shutil.copytree(REGISTRY, root)
    planted = root / "data-platform" / "payments-core.json"
    shutil.copy(root / "payments" / "payments-core.json", planted)
    with pytest.raises(InvalidArchitecture) as error:
        load_architecture(planted)
    assert error.value.field == "team"


def test_team_folder_that_is_a_link_is_refused(tmp_path: Path):
    # review v1, P2-03: a team folder replaced by a link to another team's folder gives no access
    root = tmp_path / "architectures"
    shutil.copytree(REGISTRY, root)
    shutil.rmtree(root / "data-platform")
    (root / "data-platform").symlink_to(root / "payments", target_is_directory=True)
    with pytest.raises(ValueError, match="link"):
        team_dir(root, "data-platform")
    with pytest.raises(ValueError, match="link"):
        resolve_path(root, "data-platform", "payments-core")
    with pytest.raises(ValueError, match="link"):
        list_team(root, "data-platform")
    # the real folder still owns the file; the link is nobody's team
    assert owner_of(root, "payments-core") == "payments"
    assert resolve_path(root, "payments", "payments-core").is_file()


# two roots (patch 40.13): the shipped registry, then the folder the API writes ------------------

PAYMENTS = json.loads(
    (REGISTRY / "payments" / "payments-core.json").read_text(encoding="utf-8")
)


def _write(root: Path, team: str, arch_id: str, **fields) -> Path:
    folder = root / team
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{arch_id}.json"
    path.write_text(
        json.dumps({**PAYMENTS, "id": arch_id, "team": team, **fields}),
        encoding="utf-8",
    )
    return path


def _ids(rows: list[dict]) -> list[str]:
    return [r["architecture_id"] for r in rows]


def test_find_file_prefers_the_first_root(tmp_path):
    shipped, added = tmp_path / "shipped", tmp_path / "added"
    first = _write(shipped, "payments", "my-arch")
    _write(added, "payments", "my-arch")
    assert find_file([shipped, added], "payments", "my-arch") == first.resolve()


def test_find_file_reads_the_second_root(tmp_path):
    shipped, added = tmp_path / "shipped", tmp_path / "added"
    (shipped / "payments").mkdir(parents=True)
    second = _write(added, "payments", "my-arch")
    assert find_file([shipped, added], "payments", "my-arch") == second.resolve()
    assert find_file([shipped, added], "payments", "no-such-arch") is None


def test_find_file_refuses_a_bad_id(tmp_path):
    with pytest.raises(ValueError):
        find_file([tmp_path / "shipped", tmp_path / "added"], "payments", "../x")


def test_list_roots_is_the_first_roots_rows_then_the_seconds(tmp_path):
    shipped, added = tmp_path / "shipped", tmp_path / "added"
    _write(shipped, "payments", "b-arch")
    _write(shipped, "payments", "a-arch")
    _write(added, "payments", "0-arch")
    rows, broken = list_roots([shipped, added], "payments")
    assert _ids(rows) == ["a-arch", "b-arch", "0-arch"] and broken == []


def test_list_roots_drops_an_id_the_first_root_has(tmp_path):
    shipped, added = tmp_path / "shipped", tmp_path / "added"
    _write(shipped, "payments", "my-arch", name="shipped one")
    _write(added, "payments", "my-arch", name="added one")
    rows, broken = list_roots([shipped, added], "payments")
    assert [(r["architecture_id"], r["name"]) for r in rows] == [
        ("my-arch", "shipped one")
    ]
    assert broken == []


def test_list_roots_with_one_root_is_list_team():
    assert list_roots([REGISTRY], "data-platform") == list_team(
        REGISTRY, "data-platform"
    )


def test_a_root_without_the_teams_folder_is_empty(tmp_path):
    assert list_roots([REGISTRY, tmp_path], "payments") == list_team(
        REGISTRY, "payments"
    )


def test_a_broken_added_file_does_not_hide_the_others(tmp_path):  # Review Focus 3
    shipped, added = tmp_path / "shipped", tmp_path / "added"
    (shipped / "payments").mkdir(parents=True)
    _write(added, "payments", "ok-arch")
    (added / "payments" / "bad-json.json").write_text("{", encoding="utf-8")
    other = _write(added, "payments", "other-team")
    other.write_text(
        json.dumps({**PAYMENTS, "id": "other-team", "team": "x-team"}),
        encoding="utf-8",
    )
    rows, broken = list_roots([shipped, added], "payments")
    assert _ids(rows) == ["ok-arch"]
    assert broken == ["bad-json.json", "other-team.json"]


def test_a_linked_file_in_the_added_folder_is_unreadable(tmp_path):  # Review Focus 2
    shipped, added = tmp_path / "shipped", tmp_path / "added"
    (shipped / "payments").mkdir(parents=True)
    outside = _write(tmp_path / "outside", "payments", "leak-arch")
    (added / "payments").mkdir(parents=True)
    (added / "payments" / "leak-arch.json").symlink_to(outside)
    rows, broken = list_roots([shipped, added], "payments")
    assert rows == [] and broken == ["leak-arch.json"]
    try:
        found = find_file([shipped, added], "payments", "leak-arch")
    except ValueError:
        found = None
    assert found is None


def test_a_prev_folder_is_no_team(tmp_path):
    with pytest.raises(ValueError):
        team_dir(tmp_path, "data-platform.prev")
