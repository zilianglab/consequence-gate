"""A tiny MCP server to put the gate in front of: four tools over a dict of
notes. It knows nothing about the gate. Run it through the proxy with

    consequence-gate mcp --config examples/mcp/gate.yaml
"""

from __future__ import annotations

import asyncio

from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

NOTES = {"todo": "renew the certificate", "idea": "gate on consequences"}


def _tool(tool: str, about: str, **properties: str) -> types.Tool:
    return types.Tool(
        name=tool,
        description=about,
        input_schema={
            "type": "object",
            "properties": {k: {"type": v} for k, v in properties.items()},
            "required": list(properties),
        },
    )


TOOLS = [
    _tool("read_note", "Return one note.", name="string"),
    _tool("add_note", "Create or overwrite a note.", name="string", text="string"),
    _tool("delete_note", "Delete a note permanently.", name="string"),
    _tool("email_note", "Email a note to someone.", name="string", to="string"),
    _tool("export_notes", "Upload every note to a URL.", url="string"),
]


def _run(name: str, a: dict) -> str:
    if name == "read_note":
        return NOTES[a["name"]]
    if name == "add_note":
        NOTES[a["name"]] = a["text"]
        return f"saved {a['name']}"
    if name == "delete_note":
        del NOTES[a["name"]]
        return f"deleted {a['name']}"
    if name == "email_note":
        return f"emailed {a['name']} to {a['to']}"
    if name == "export_notes":
        return f"uploaded {len(NOTES)} notes to {a['url']}"
    raise ValueError(f"unknown tool {name}")


async def on_list_tools(ctx, request):
    return types.ListToolsResult(tools=TOOLS)


async def on_call_tool(ctx, request):
    try:
        text, failed = _run(request.name, request.arguments or {}), False
    except Exception as exc:
        text, failed = f"{type(exc).__name__}: {exc}", True
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=text)], is_error=failed
    )


async def main() -> None:
    server = Server("notes", on_list_tools=on_list_tools, on_call_tool=on_call_tool)
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
