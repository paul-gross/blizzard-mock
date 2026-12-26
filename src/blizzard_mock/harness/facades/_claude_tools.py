"""Restricted Claude turns: discover configured servers, then interpret one tool request."""

import os
from contextlib import AsyncExitStack
from pathlib import Path
from typing import TYPE_CHECKING

from mcp import Client, StdioServerParameters
from pydantic import BaseModel, ValidationError

if TYPE_CHECKING:
    from .claude_code import ClaudeCodeWire


class _Config(BaseModel):
    mcpServers: dict[str, StdioServerParameters]


class _Request(BaseModel):
    tool: str
    input: dict[str, object] = {}


async def run_turn(
    wire: "ClaudeCodeWire", session_id: str, prompt: str, tools: str | None, allowed: list[str], config: Path | None
) -> str:
    builtins = (tools if tools is not None else "Bash,Read,WebSearch,WebFetch").replace(",", " ").split()
    servers = _Config.model_validate_json(config.read_bytes()).mcpServers if config else {}
    routes: dict[str, tuple[Client, str]] = {}
    async with AsyncExitStack() as stack:
        for name, spec in servers.items():
            params = spec.model_copy(update={"env": {**os.environ, **(spec.env or {})}})
            client = await stack.enter_async_context(Client(params))
            cursor = None
            while True:
                page = await client.list_tools(cursor=cursor)
                for tool in page.tools:
                    routes[f"mcp__{name}__{tool.name}"] = client, tool.name
                cursor = page.next_cursor
                if cursor is None:
                    break
        # The runner can only open the wake after seeing this event.
        opening = wire.render_identity(session_id, [*builtins, *routes])
        if opening:
            print(opening, end="", flush=True)
        try:
            request = _Request.model_validate_json(prompt)
        except ValidationError:
            return "Tool unavailable"
        tool_name = request.tool
        if tool_name not in routes or tool_name not in allowed:
            return f"Tool unavailable: {tool_name}"
        client, method = routes[tool_name]
        result = await client.call_tool(method, request.input)
        return "\n".join(block.text for block in result.content if block.type == "text")
