"""Exercise restricted Claude turns with a real stdio server."""

import json
import subprocess
import sys
from pathlib import Path

from blizzard_mock.harness.engine import FENCE_ENV_VALUE, FENCE_ENV_VAR, write_fence_marker


def test_restricted_turns(tmp_path: Path) -> None:
    write_fence_marker(tmp_path)
    server = tmp_path / "server.py"
    server.write_text("""from mcp.server import MCPServer
import os
server = MCPServer('fixture')
@server.tool()
def winter(args: list[str], stdin: str) -> str:
    return os.environ['PREFIX'] + args[0] + stdin
server.run()
""")
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "winter": {"command": sys.executable, "args": [str(server)], "env": {"PREFIX": "called: "}}
                }
            }
        )
    )
    name = "mcp__winter__winter"
    for index, tool in enumerate([name, name, "Bash", "Read"]):
        tools = "WebSearch,WebFetch" if index != 3 else "WebSearch,WebFetch,Bash"
        result = subprocess.run(
            [
                str(Path(sys.executable).with_name("mock-claude-code")),
                "-p",
                "--verbose",
                "--output-format",
                "stream-json",
                "--resume" if index else "--session-id",
                "abc",
                "--tools",
                tools,
                "--strict-mcp-config",
                "--mcp-config",
                str(config),
                "--allowedTools",
                "WebSearch",
                "WebFetch",
                name,
            ],
            cwd=tmp_path,
            env={FENCE_ENV_VAR: FENCE_ENV_VALUE},
            text=True,
            input=json.dumps(
                {
                    "tool": tool,
                    "input": {"args": ["ls"], "stdin": str(index), "command": "ls", "file_path": str(server)},
                }
            ),
            capture_output=True,
            timeout=20,
        )
        assert result.returncode == 0, result.stderr
        init, assistant, end = map(json.loads, result.stdout.splitlines())
        assert init["tools"] == [*tools.split(","), name]
        assert init["session_id"] == end["session_id"] == "abc"
        assert assistant["type"] == "assistant"
        assert end["result"] == (f"called: ls{index}" if tool == name else f"Tool unavailable: {tool}")
