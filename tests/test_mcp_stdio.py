"""Integration: the real MCP server over stdio, as the agent starts it (spec §9). No network."""

import json
import sys
import time
from pathlib import Path

import pytest

from src.agent.mcp_client import McpTools
from src.agent.tools import execute

ROOT = Path(__file__).resolve().parents[1]


async def test_stdio_roundtrip():
    started = time.monotonic()
    async with McpTools("data-platform") as mcp:
        assert {s["name"] for s in mcp.specs()} == {
            "list_architectures",
            "get_architecture",
            "get_service_quota",
        }
        hashes: dict[str, str] = {}
        registry = mcp.entries([], arch_hashes=hashes)
        own = await execute(
            "get_architecture",
            {"architecture_id": "lakehouse-iceberg"},
            registry,
            timeout=10,
        )
        other = await execute(
            "get_architecture",
            {"architecture_id": "payments-core"},
            registry,
            timeout=10,
        )
        quota = await execute(
            "get_service_quota",
            {"service": "AWS Glue", "quota_name": "task DPUs"},
            registry,
            timeout=10,
        )
    closed = time.monotonic()
    assert not own.is_error and "lakehouse-iceberg" in hashes
    assert other.is_error
    assert "access denied (403)" in other.text
    assert "Each of the other supported Regions: 500" in quota.text
    assert closed - started < 30


async def test_server_process_has_no_secrets(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-test")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-test")
    names_file = tmp_path / "env.txt"
    probe = [
        sys.executable,
        str(ROOT / "tests" / "helpers" / "env_probe.py"),
        str(names_file),
    ]
    async with McpTools("data-platform", cmd=probe) as mcp:
        assert mcp.specs()
    names = names_file.read_text(encoding="utf-8").splitlines()
    assert "TEAM" in names
    assert not [n for n in names if n.startswith(("ANTHROPIC", "LANGFUSE"))]


async def test_server_without_team_fails_with_one_line():
    with pytest.raises(RuntimeError) as error:
        async with McpTools("nobody"):
            pass
    assert str(error.value).startswith("MCP server did not start:")


def test_mcp_inspect_bad_team_is_one_line(capsys):
    # step 23 review minor 4: a bad TEAM gives one line, not a traceback
    import asyncio

    from scripts.mcp_inspect import inspect

    assert asyncio.run(inspect("nobody", None, {})) == 1
    err = capsys.readouterr().err
    assert err.startswith("MCP server did not start:")
    assert "Traceback" not in err


def _server_pids() -> list[int]:
    import os
    import subprocess

    out = subprocess.run(
        ["pgrep", "-P", str(os.getpid())], capture_output=True, text=True, check=False
    ).stdout
    return [int(p) for p in out.split()]


async def test_a_client_whose_server_died_is_not_alive():
    import asyncio
    import os
    import signal

    async with McpTools("data-platform") as mcp:
        assert mcp.alive
        for pid in _server_pids():
            os.kill(pid, signal.SIGKILL)
        await asyncio.sleep(0.5)
        registry = mcp.entries([], arch_hashes={})
        out = await execute("list_architectures", {}, registry, timeout=5)
        assert out.is_error and out.text == "ERROR: MCP server unavailable"
        assert not mcp.alive


async def test_the_real_server_lists_an_added_architecture(tmp_path):  # patch 40.13
    doc = json.loads(
        (ROOT / "architectures" / "payments" / "payments-core.json").read_text(
            encoding="utf-8"
        )
    )
    (tmp_path / "data-platform").mkdir()
    (tmp_path / "data-platform" / "my-arch.json").write_text(
        json.dumps({**doc, "id": "my-arch", "team": "data-platform"}),
        encoding="utf-8",
    )
    async with McpTools("data-platform", added_registry=tmp_path) as mcp:
        registry = mcp.entries([], arch_hashes={})
        listed = await execute("list_architectures", {}, registry, timeout=10)
        read = await execute(
            "get_architecture", {"architecture_id": "my-arch"}, registry, timeout=10
        )
    ids = [r["architecture_id"] for r in json.loads(listed.text)["architectures"]]
    assert ids[-1] == "my-arch" and "lakehouse-iceberg" in ids
    assert not read.is_error and json.loads(read.text)["id"] == "my-arch"
