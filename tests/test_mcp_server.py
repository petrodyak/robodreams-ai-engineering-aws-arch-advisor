"""The MCP server: three read-only tools, team access and the 403 (spec §5, §9; src/mcp_server/)."""

import asyncio
import json
from pathlib import Path

import pytest
from mcp import Client
from mcp.server.mcpserver.exceptions import ToolError

from src.mcp_server import server as srv
from src.mcp_server.quotas import GOLD_AS_OF, GOLD_SERVICES, quotas
from src.mcp_server.registry import REGISTRY, list_team

DESCRIPTIONS = json.loads(
    Path("prompts/agent_tools_v1.json").read_text(encoding="utf-8")
)


@pytest.fixture(autouse=True)
def team(monkeypatch):
    monkeypatch.setenv("TEAM", "data-platform")


def test_list_only_own_team():
    result = srv.list_architectures()
    ids = {r["architecture_id"] for r in result["architectures"]}
    assert ids == {"lakehouse-iceberg", "streaming-ingest"}
    assert result["unreadable_files"] == []


def test_get_own_architecture():
    doc = srv.get_architecture("lakehouse-iceberg")
    assert doc["id"] == "lakehouse-iceberg"
    assert doc["team"] == "data-platform"


def test_other_team_is_403():
    with pytest.raises(ToolError) as error:
        srv.get_architecture("payments-core")
    assert str(error.value) == (
        "access denied (403): architecture 'payments-core' is not available to team 'data-platform'"
    )


def test_missing_is_not_found():
    with pytest.raises(ToolError, match="not found"):
        srv.get_architecture("no-such-arch")


def test_bad_id_rejected(monkeypatch):
    def spy(*_args, **_kwargs):
        raise AssertionError("no file may be read for a bad id")

    monkeypatch.setattr(Path, "read_text", spy)
    with pytest.raises(ToolError, match="invalid architecture id"):
        srv.get_architecture("../x")


def test_quota_value_matches_gold():
    gold = json.loads(Path("data/gold/075-aws-glue.json").read_text(encoding="utf-8"))
    by_name = {q["name"]: q["default"] for q in gold["quotas"]}
    result = srv.get_service_quota("AWS Glue", "task DPUs")
    assert result["service"] == "AWS Glue"
    assert result["as_of"] == GOLD_AS_OF.isoformat() == "2026-10-22"
    assert result["quotas"]
    for row in result["quotas"]:
        assert row["default"] == by_name[row["name"]]
    names = [r["name"] for r in result["quotas"]]
    assert "Max task DPUs per account" in names


def test_quota_no_table_service():
    result = srv.get_service_quota("AWS DataSync")
    assert result["quotas"] == []
    assert "ADR-0001" in result["note"]


def test_quota_rows_capped():
    result = quotas("AWS Glue", None)
    assert len(result["quotas"]) == 10
    assert result["more"] == 36
    assert "narrow quota_name" in result["note"]


def test_unknown_service_rejected():
    with pytest.raises(ToolError) as error:
        srv.get_service_quota("Amazon S3")
    assert "AWS Glue" in str(error.value)


def test_gold_services_are_the_ten_of_the_spec():
    assert len(GOLD_SERVICES) == 10
    assert "Amazon Kinesis Data Streams" in GOLD_SERVICES
    assert "AWS Lake Formation" in GOLD_SERVICES


def test_unknown_team_exits(monkeypatch, capsys):
    monkeypatch.setenv("TEAM", "nobody")
    assert srv.check_startup() == 1
    assert "unknown team 'nobody'" in capsys.readouterr().err
    monkeypatch.delenv("TEAM")
    assert srv.check_startup() == 1
    assert "TEAM is not set" in capsys.readouterr().err


def test_server_does_not_start_on_a_linked_team_folder(
    monkeypatch, tmp_path: Path, capsys
):
    # review v1, P2-03: TEAM names a folder that is a link to another team's folder
    root = tmp_path / "architectures"
    (root / "payments").mkdir(parents=True)
    (root / "data-platform").symlink_to(root / "payments", target_is_directory=True)
    monkeypatch.setattr(srv, "REGISTRY", root)
    monkeypatch.setenv("TEAM", "data-platform")
    assert srv.check_startup() == 1
    assert "unknown team 'data-platform'" in capsys.readouterr().err


def test_list_on_a_linked_team_folder_says_why(monkeypatch, tmp_path: Path):
    # review of patch 26.2: the folder became a link after the server started
    root = tmp_path / "architectures"
    (root / "payments").mkdir(parents=True)
    (root / "data-platform").symlink_to(root / "payments", target_is_directory=True)
    monkeypatch.setattr(srv, "REGISTRY", root)
    monkeypatch.setenv("TEAM", "data-platform")

    async def call():
        async with Client(srv.server) as client:
            return await client.call_tool("list_architectures", {})

    result = asyncio.run(call())
    assert result.is_error
    assert "is a link" in result.content[0].text


def test_server_runs_from_another_cwd(monkeypatch, tmp_path: Path):
    monkeypatch.chdir(tmp_path)
    assert srv.check_startup() == 0
    assert {
        r["architecture_id"] for r in srv.list_architectures()["architectures"]
    } == {
        "lakehouse-iceberg",
        "streaming-ingest",
    }
    assert srv.get_service_quota("AWS Glue", "task DPUs")["quotas"]


def test_server_never_prints():
    for path in Path("src/mcp_server").rglob("*.py"):
        assert "print(" not in path.read_text(encoding="utf-8"), path


def test_descriptions_from_json():
    async def tools():
        async with Client(srv.server) as client:
            return (await client.list_tools()).tools

    listed = {t.name: t for t in asyncio.run(tools())}
    assert set(listed) == {
        "list_architectures",
        "get_architecture",
        "get_service_quota",
    }
    for name, tool in listed.items():
        assert tool.description == DESCRIPTIONS[name]["description"]
        assert tool.annotations.read_only_hint is True
    arch_props = listed["get_architecture"].input_schema["properties"]
    assert (
        arch_props["architecture_id"]["description"]
        == DESCRIPTIONS["get_architecture"]["params"]["architecture_id"]
    )
    assert set(
        listed["get_service_quota"].input_schema["properties"]["service"]["enum"]
    ) == set(GOLD_SERVICES)


def test_protocol_call_returns_403_as_error():
    async def call():
        async with Client(srv.server) as client:
            return await client.call_tool(
                "get_architecture", {"architecture_id": "payments-core"}
            )

    result = asyncio.run(call())
    assert result.is_error
    assert "access denied (403)" in result.content[0].text


# the folder of added architectures (patch 40.13): ADDED_REGISTRY, set only by the API -----------

PAYMENTS_DOC = json.loads(
    Path("architectures/payments/payments-core.json").read_text(encoding="utf-8")
)


def _add(root: Path, team: str, arch_id: str, **fields) -> None:
    (root / team).mkdir(parents=True, exist_ok=True)
    (root / team / f"{arch_id}.json").write_text(
        json.dumps({**PAYMENTS_DOC, "id": arch_id, "team": team, **fields}),
        encoding="utf-8",
    )


@pytest.fixture
def added(monkeypatch, tmp_path):
    _add(tmp_path, "data-platform", "my-arch")
    monkeypatch.setenv("ADDED_REGISTRY", str(tmp_path))
    return tmp_path


def test_list_holds_the_added_architectures_after_the_shipped(added):
    ids = [r["architecture_id"] for r in srv.list_architectures()["architectures"]]
    assert ids == ["lakehouse-iceberg", "streaming-ingest", "my-arch"]


def test_get_reads_an_added_architecture(added):
    assert srv.get_architecture("my-arch")["id"] == "my-arch"


def test_an_added_file_does_not_shadow_a_shipped_one(added):
    _add(added, "data-platform", "lakehouse-iceberg", name="X")
    assert srv.get_architecture("lakehouse-iceberg")["name"] != "X"
    names = [r["name"] for r in srv.list_architectures()["architectures"]]
    assert "X" not in names


def test_another_teams_added_architecture_is_not_found(monkeypatch, added):
    monkeypatch.setenv("TEAM", "payments")
    with pytest.raises(ToolError) as error:
        srv.get_architecture("my-arch")
    assert str(error.value) == (
        "architecture 'my-arch' not found in the registry of team 'payments'"
    )


def test_without_added_registry_the_answers_are_the_old_ones(monkeypatch):
    monkeypatch.delenv("ADDED_REGISTRY", raising=False)
    assert srv.list_architectures() == {
        "architectures": list_team(REGISTRY, "data-platform")[0],
        "unreadable_files": [],
    }


def test_an_empty_added_registry_is_unset(monkeypatch, tmp_path):
    _add(tmp_path, "data-platform", "my-arch")
    monkeypatch.chdir(tmp_path)  # "" must not be read as the working directory
    monkeypatch.setenv("ADDED_REGISTRY", "")
    ids = [r["architecture_id"] for r in srv.list_architectures()["architectures"]]
    assert ids == ["lakehouse-iceberg", "streaming-ingest"]
    assert srv.check_startup() == 0


def test_a_relative_added_registry_stops_the_start(monkeypatch, capsys):
    monkeypatch.setenv("ADDED_REGISTRY", "var/api/architectures")
    assert srv.check_startup() == 1
    assert (
        capsys.readouterr().err
        == "MCP server: ADDED_REGISTRY must be an absolute path\n"
    )
