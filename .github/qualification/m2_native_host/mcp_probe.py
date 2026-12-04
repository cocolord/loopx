"""Run the same stdio initialization and tools request the Claude host sends."""
import asyncio
import json
import os
from pathlib import Path
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def inspect(project: Path):
    config = json.loads((project / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]["loopx"]
    params = StdioServerParameters(
        command=config["command"], args=config["args"], cwd=str(project),
        env={**os.environ, **config.get("env", {})},
    )
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer) as client:
            result = await client.initialize()
            tools = await client.list_tools()
            return {
                "server": result.serverInfo.name,
                "tools": sorted(item.name for item in tools.tools),
            }


if __name__ == "__main__":
    print(json.dumps(asyncio.run(inspect(Path(sys.argv[1])))))
