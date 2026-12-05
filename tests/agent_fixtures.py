"""Shared fakes for the agent tests: no network, no model download (plan: Global Constraints)."""

from mcp_types import CallToolResult, TextContent, Tool, ToolAnnotations

from src.agent.llm import ToolUse, Turn
from src.agent.store import Store
from src.mcp_server.registry import REGISTRY, load_architecture, resolve_path


def turn(
    text: str = "",
    tool_uses: list[tuple[str, dict]] | None = None,
    *,
    stop: str | None = None,
    usd: float = 0.001,
    input_tokens: int = 1000,
    output_tokens: int = 100,
) -> Turn:
    """A scripted model turn; `tool_uses` are (name, input) pairs with ids toolu_1, toolu_2 …"""
    uses = [
        ToolUse(id=f"toolu_{i}", name=name, input=inp)
        for i, (name, inp) in enumerate(tool_uses or [], 1)
    ]
    content: list[dict] = [{"type": "thinking", "thinking": "", "signature": "sig"}]
    if text:
        content.append({"type": "text", "text": text})
    content += [
        {"type": "tool_use", "id": u.id, "name": u.name, "input": u.input} for u in uses
    ]
    stop_reason = stop or ("tool_use" if uses else "end_turn")
    return Turn(
        content=content,
        text=text,
        tool_uses=uses if stop_reason == "tool_use" else [],
        stop_reason=stop_reason,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=0,
        cache_write_tokens=0,
        cost_usd=usd,
        latency_ms=5,
        attempts=1,
    )


class FakeLLM:
    """Replays scripted turns (the last one repeats forever) and records every request.

    A scripted exception is raised in place of a turn: the model call that fails for good.
    A turn with text is passed to `on_token` in one piece before it is returned, as a stream
    of one piece would be (HW 4).
    """

    def __init__(self, *turns: Turn | BaseException):
        self.turns = list(turns)
        self.requests: list[dict] = []

    async def call(
        self,
        system,
        tools,
        messages,
        *,
        timeout_s=None,
        deadline_s=None,
        on_token=None,
        on_stream_reset=None,
    ) -> Turn:
        self.requests.append(
            {
                "system": system,
                "tools": tools,
                "messages": list(messages),
                "timeout_s": timeout_s,
                "deadline_s": deadline_s,
            }
        )
        item = self.turns.pop(0) if len(self.turns) > 1 else self.turns[0]
        if isinstance(item, BaseException):
            raise item
        if item.text and on_token is not None:
            on_token(item.text)
        return item


def memory_store() -> Store:
    return Store(":memory:")


# --- the MCP server, faked (moved from tests/test_agent_mcp_client.py in step 30) ---------------

LAKEHOUSE = load_architecture(
    resolve_path(REGISTRY, "data-platform", "lakehouse-iceberg")
).model_dump(mode="json")
QUOTA = {
    "service": "AWS Glue",
    "as_of": "2026-10-22",
    "quotas": [
        {
            "name": "Max task DPUs per account",
            "default": "Each of the other supported Regions: 500",
            "adjustable": True,
            "description": "The maximum compute capacity in DPUs.",
        }
    ],
    "more": 0,
    "source": "AWS General Reference",
}
TOOLS = [
    Tool(
        name="list_architectures",
        description="List.",
        input_schema={"type": "object", "properties": {}},
        annotations=ToolAnnotations(read_only_hint=True),
    ),
    Tool(
        name="get_architecture",
        description="Read one.",
        input_schema={
            "type": "object",
            "properties": {
                "architecture_id": {
                    "type": "string",
                    "pattern": "^[a-z0-9][a-z0-9-]{2,39}$",
                    "title": "Architecture Id",
                }
            },
            "required": ["architecture_id"],
        },
        annotations=ToolAnnotations(read_only_hint=True),
    ),
    Tool(
        name="get_service_quota",
        description="Quotas.",
        input_schema={
            "type": "object",
            "properties": {
                "service": {"type": "string", "enum": ["AWS Glue"]},
                "quota_name": {
                    "anyOf": [{"type": "string", "maxLength": 100}, {"type": "null"}],
                    "default": None,
                },
            },
            "required": ["service"],
        },
        annotations=ToolAnnotations(read_only_hint=True),
    ),
]


class FakeMcpClient:
    """Plays the mcp Client: list_tools and call_tool, recording calls; may die mid-session."""

    def __init__(self, *, die_after: int | None = None, fail_start: bool = False):
        self.calls: list[tuple[str, dict]] = []
        self.die_after = die_after
        self.fail_start = fail_start
        self.closed = False

    async def __aenter__(self):
        if self.fail_start:
            raise ConnectionError(
                "server process exited with code 1: MCP server: TEAM is not set"
            )
        return self

    async def __aexit__(self, *exc):
        self.closed = True
        return False

    async def list_tools(self):
        class Listed:
            tools = TOOLS

        return Listed()

    async def call_tool(self, name, arguments=None, read_timeout_seconds=None):
        self.calls.append((name, arguments))
        if self.die_after is not None and len(self.calls) > self.die_after:
            import anyio

            raise anyio.ClosedResourceError
        if (
            name == "get_architecture"
            and arguments["architecture_id"] == "payments-core"
        ):
            text = "Error executing tool get_architecture: access denied (403): architecture 'payments-core' is not available to team 'data-platform'"
            return CallToolResult(
                content=[TextContent(type="text", text=text)], is_error=True
            )
        data = {"get_architecture": LAKEHOUSE, "get_service_quota": QUOTA}.get(
            name, {"architectures": [], "unreadable_files": []}
        )
        return CallToolResult(
            content=[TextContent(type="text", text="{}")],
            structured_content=data,
            is_error=False,
        )


async def no_wait(_seconds: float) -> None:
    """An async sleep that does not wait (HW 4: the sleeps of the agent are awaited)."""
    return
