"""The agent's MCP client: tool specs, response schemas, MCP faults (spec §7, §9; src/agent/mcp_client.py).

Unit tests use a fake MCP client (no subprocess); tests/test_mcp_stdio.py starts the real server.
"""

import asyncio
from pathlib import Path

import pytest
from mcp_types import CallToolResult, TextContent, Tool
from pydantic import BaseModel

from src.agent.faults import parse_faults
from src.agent.findings import canonical_hash
from src.agent.mcp_client import McpTools, server_params
from src.agent.tools import execute
from tests.agent_fixtures import LAKEHOUSE, TOOLS, FakeMcpClient


class NoArgs(BaseModel):
    pass


def tools(fake: FakeMcpClient, **kwargs) -> McpTools:
    return McpTools("data-platform", client_factory=lambda _params: fake, **kwargs)


async def test_mcp_spec_strict():
    async with tools(FakeMcpClient()) as mcp:
        specs = {s["name"]: s for s in mcp.specs()}
    assert set(specs) == {"list_architectures", "get_architecture", "get_service_quota"}
    arch = specs["get_architecture"]
    assert arch["description"] == "Read one."
    assert arch["strict"] is True
    schema = arch["input_schema"]
    assert schema["additionalProperties"] is False
    assert "pattern" not in schema["properties"]["architecture_id"]
    quota = specs["get_service_quota"]["input_schema"]
    assert set(quota["required"]) == {"service", "quota_name"}
    assert "default" not in quota["properties"]["quota_name"]


async def test_server_env_only_team_and_path(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-test")
    params = server_params("data-platform")
    assert set(params.env) == {"TEAM", "PATH"}
    assert params.env["TEAM"] == "data-platform"
    assert Path(params.cwd) == Path(__file__).resolve().parents[1]


async def test_get_architecture_fills_hash():
    hashes: dict[str, str] = {}
    async with tools(FakeMcpClient()) as mcp:
        registry = mcp.entries([], arch_hashes=hashes)
        outcome = await execute(
            "get_architecture",
            {"architecture_id": "lakehouse-iceberg"},
            registry,
            timeout=5,
        )
    assert not outcome.is_error
    assert '"id": "lakehouse-iceberg"' in outcome.text
    assert hashes == {"lakehouse-iceberg": canonical_hash(LAKEHOUSE)}


async def test_403_is_error_text_without_prefix():
    async with tools(FakeMcpClient()) as mcp:
        registry = mcp.entries([], arch_hashes={})
        outcome = await execute(
            "get_architecture",
            {"architecture_id": "payments-core"},
            registry,
            timeout=5,
        )
    assert outcome.is_error
    assert outcome.text == (
        "ERROR: access denied (403): architecture 'payments-core' is not available to team 'data-platform'"
    )


async def test_schema_fault_is_error():
    async with tools(FakeMcpClient()) as mcp:
        registry = mcp.entries(parse_faults("schema"), arch_hashes={})
        outcome = await execute(
            "get_service_quota",
            {"service": "AWS Glue", "quota_name": "task DPUs"},
            registry,
            timeout=5,
        )
    assert outcome.is_error
    assert "default" in outcome.text
    assert outcome.text.startswith(
        "ERROR: the quota service returned an unexpected format"
    )
    assert "500" not in outcome.text
    assert outcome.faults == ["schema"]


async def test_quota_response_validated_and_passed_through():
    async with tools(FakeMcpClient()) as mcp:
        registry = mcp.entries([], arch_hashes={})
        outcome = await execute(
            "get_service_quota",
            {"service": "AWS Glue", "quota_name": None},
            registry,
            timeout=5,
        )
    assert not outcome.is_error
    assert "Each of the other supported Regions: 500" in outcome.text


async def test_bad_arguments_never_reach_the_server():
    fake = FakeMcpClient()
    async with tools(fake) as mcp:
        registry = mcp.entries([], arch_hashes={})
        outcome = await execute(
            "get_architecture",
            {"architecture_id": "../payments/payments-core"},
            registry,
            timeout=5,
        )
    assert outcome.is_error
    assert fake.calls == []


async def test_server_dies_mid_session():
    from src.agent.tools import ToolEntry

    fake = FakeMcpClient(die_after=1)
    async with tools(fake) as mcp:
        registry = mcp.entries([], arch_hashes={})
        registry["echo"] = ToolEntry(
            fn=lambda _a: "local tool still works", args_model=NoArgs, read_only=True
        )
        first = await execute("list_architectures", {}, registry, timeout=5)
        dead = await execute("list_architectures", {}, registry, timeout=5)
        local = await execute("echo", {}, registry, timeout=5)
    assert not first.is_error
    assert dead.is_error
    assert dead.text == "ERROR: MCP server unavailable"
    assert local.text == "local tool still works"


async def test_startup_failure_message():
    with pytest.raises(RuntimeError) as error:
        async with tools(FakeMcpClient(fail_start=True)):
            pass
    assert str(error.value).startswith("MCP server did not start:")
    assert "TEAM is not set" in str(error.value)


async def test_session_closed_on_exit():
    fake = FakeMcpClient()
    async with tools(fake):
        pass
    assert fake.closed


async def test_args_models_match_the_server():
    # the agent validates arguments with its own models before a call; they must match the server's
    from src.mcp_server import server as srv

    async def listed():
        from mcp import Client

        async with Client(srv.server) as client:
            return {t.name: t.input_schema for t in (await client.list_tools()).tools}

    import os

    os.environ.setdefault("TEAM", "data-platform")
    server_schemas = await listed()
    async with tools(FakeMcpClient()) as mcp:
        registry = mcp.entries([], arch_hashes={})
    for name, schema in server_schemas.items():
        assert set(registry[name].args_model.model_fields) == set(
            schema.get("properties", {})
        ), name


class TextOnlyClient(FakeMcpClient):
    """mcp 2.3 returns a `-> dict` tool result as JSON text only, with no structured_content."""

    async def call_tool(self, name, arguments=None, read_timeout_seconds=None):
        import json

        result = await super().call_tool(name, arguments, read_timeout_seconds)
        if result.is_error:
            return result
        text = json.dumps(result.structured_content)
        return CallToolResult(
            content=[TextContent(type="text", text=text)], is_error=False
        )


async def test_json_text_result_is_parsed_and_validated():
    hashes: dict[str, str] = {}
    async with tools(TextOnlyClient()) as mcp:
        registry = mcp.entries(parse_faults("schema"), arch_hashes=hashes)
        arch = await execute(
            "get_architecture",
            {"architecture_id": "lakehouse-iceberg"},
            registry,
            timeout=5,
        )
        quota = await execute(
            "get_service_quota",
            {"service": "AWS Glue", "quota_name": None},
            registry,
            timeout=5,
        )
    assert not arch.is_error
    assert hashes["lakehouse-iceberg"] == canonical_hash(LAKEHOUSE)
    assert quota.is_error and "default" in quota.text


async def test_non_json_text_is_unexpected_format():
    class Garbage(FakeMcpClient):
        async def call_tool(self, name, arguments=None, read_timeout_seconds=None):
            return CallToolResult(
                content=[TextContent(type="text", text="<html>502</html>")],
                is_error=False,
            )

    async with tools(Garbage()) as mcp:
        registry = mcp.entries([], arch_hashes={})
        outcome = await execute("list_architectures", {}, registry, timeout=5)
    assert outcome.is_error
    assert outcome.text.startswith(
        "ERROR: the registry service returned an unexpected format"
    )


async def test_hash_only_for_the_id_that_was_asked():
    # review Important 2: a response for another id must not open the record_finding gate for it
    class WrongId(FakeMcpClient):
        async def call_tool(self, name, arguments=None, read_timeout_seconds=None):
            result = await super().call_tool(name, arguments, read_timeout_seconds)
            if name == "get_architecture":
                result.structured_content = {
                    **LAKEHOUSE,
                    "id": "payments-core",
                    "team": "payments",
                }
            return result

    hashes: dict[str, str] = {}
    async with tools(WrongId()) as mcp:
        registry = mcp.entries([], arch_hashes=hashes)
        outcome = await execute(
            "get_architecture",
            {"architecture_id": "lakehouse-iceberg"},
            registry,
            timeout=5,
        )
    assert outcome.is_error
    assert "unexpected" in outcome.text
    assert hashes == {}


async def test_specs_only_for_registered_tools():
    # review minor 3: a tool the agent does not register must not be offered to Claude
    extra = Tool(
        name="drop_all",
        description="x",
        input_schema={"type": "object", "properties": {}},
    )

    class More(FakeMcpClient):
        async def list_tools(self):
            listed = type("Listed", (), {})()
            listed.tools = [*TOOLS, extra]
            return listed

    async with tools(More()) as mcp:
        names = {s["name"] for s in mcp.specs()}
        registered = set(mcp.entries([], arch_hashes={}))
    assert (
        names
        == registered
        == {"list_architectures", "get_architecture", "get_service_quota"}
    )


# --- HW 4: the session is owned by one task (step 30) --------------------------------------------


class TaskBound(FakeMcpClient):
    """The mcp client refuses to be left by a task that did not enter it (anyio's cancel scopes)."""

    async def __aenter__(self):
        self.entered_by = asyncio.current_task()
        return await super().__aenter__()

    async def __aexit__(self, *exc):
        assert asyncio.current_task() is self.entered_by, "left by another task"
        return await super().__aexit__(*exc)


async def test_the_session_is_closed_by_the_task_that_opened_it():
    fake = TaskBound()
    mcp = tools(fake)
    await asyncio.create_task(mcp.start())  # opened from one task …
    await asyncio.create_task(mcp.close())  # … closed from another: no error
    assert fake.closed


async def test_call_after_close_reports_a_closed_session():
    mcp = tools(FakeMcpClient())
    await mcp.start()
    await mcp.close()
    with pytest.raises(ConnectionError):
        await mcp.call("list_architectures", {}, timeout=5)


async def test_close_twice_is_harmless():
    mcp = tools(FakeMcpClient())
    await mcp.start()
    await mcp.close()
    await mcp.close()


class SlowStart(FakeMcpClient):
    """A server that is still starting when the caller gives up."""

    def __init__(self):
        super().__init__()
        self.entering = asyncio.Event()

    async def __aenter__(self):
        self.entering.set()
        await asyncio.Event().wait()  # never ready


def _others() -> set[asyncio.Task]:
    return {t for t in asyncio.all_tasks() if t is not asyncio.current_task()}


async def test_a_start_that_is_cancelled_leaves_no_task_behind():
    # the service opens a team's server inside a request, which a client may cancel (review M1)
    fake = SlowStart()
    mcp = tools(fake)
    before = _others()
    starting = asyncio.create_task(mcp.start())
    await fake.entering.wait()
    starting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await starting
    await asyncio.sleep(0)
    assert _others() - before == set()  # the owning task is gone, not waiting forever


async def test_a_second_start_is_refused_and_the_first_session_stays():
    fake = FakeMcpClient()
    mcp = tools(fake)
    await mcp.start()
    with pytest.raises(RuntimeError, match="already started"):
        await mcp.start()
    # still the first session
    assert await mcp.call("list_architectures", {}, timeout=5)
    await mcp.close()
    assert fake.closed


def test_server_params_pass_the_added_registry_only_when_given(tmp_path):  # 40.13
    assert "ADDED_REGISTRY" not in server_params("payments").env
    params = server_params("payments", added_registry=tmp_path)
    assert params.env["ADDED_REGISTRY"] == str(tmp_path)
    assert set(params.env) == {"TEAM", "PATH", "ADDED_REGISTRY"}


def test_mcp_tools_hand_the_added_registry_to_the_server(tmp_path):  # 40.13
    assert McpTools("payments", added_registry=tmp_path).params.env[
        "ADDED_REGISTRY"
    ] == str(tmp_path)
    assert "ADDED_REGISTRY" not in McpTools("payments").params.env
