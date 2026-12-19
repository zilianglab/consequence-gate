"""Run the gate as an MCP server in front of another MCP server.

    consequence-gate mcp --config gate.yaml

The proxy launches the upstream server named in the config, lists its tools,
and serves the same tools over stdio. Every `tools/call` goes through
`proxy.GateProxy` first. An MCP client is pointed at this command instead of at
the upstream one, and nothing else about the client changes.

Only tools are proxied. Resources and prompts are not passed through.

Requires the `mcp` extra: pip install "agent-consequence-gate[mcp]".
"""

from __future__ import annotations

import sys

from .proxy import GateProxy, ProxyConfig, ToolInfo


def _sdk():
    try:
        import mcp
        import mcp.server.lowlevel
        import mcp.server.stdio
    except ImportError as exc:  # pragma: no cover - exercised only without the extra
        raise SystemExit(
            'The MCP proxy needs the MCP SDK: pip install "agent-consequence-gate[mcp]"'
        ) from exc
    return mcp


def _upstream(config: ProxyConfig):
    """A client for the upstream server named in the config (not yet connected)."""
    mcp = _sdk()
    upstream_cfg = config.upstream
    if not upstream_cfg.get("command"):
        raise SystemExit("config: `upstream.command` is required")
    return mcp.Client(
        mcp.StdioServerParameters(
            command=upstream_cfg["command"],
            args=[str(a) for a in upstream_cfg.get("args", [])],
            env=upstream_cfg.get("env"),
            cwd=upstream_cfg.get("cwd"),
        )
    )


async def _list_tools(upstream) -> list:
    tools = []
    cursor = None
    while True:
        page = await upstream.list_tools(cursor=cursor)
        tools.extend(page.tools)
        cursor = page.next_cursor
        if not cursor:
            return tools


_HINTS = (
    ("read_only_hint", "read-only", "not read-only"),
    ("destructive_hint", "destructive", "not destructive"),
    ("open_world_hint", "reaches outside systems", "closed-world"),
)


async def upstream_tools(config: ProxyConfig) -> list[ToolInfo]:
    """Launch the upstream server just long enough to list its tools."""
    async with _upstream(config) as upstream:
        tools = await _list_tools(upstream)
    infos = []
    for tool in tools:
        notes = tool.annotations
        hints = tuple(
            yes if getattr(notes, field) else no
            for field, yes, no in _HINTS
            if notes is not None and getattr(notes, field, None) is not None
        )
        infos.append(ToolInfo(tool.name, tool.description or "", hints))
    return infos


async def serve(config: ProxyConfig) -> None:
    mcp = _sdk()
    types = mcp.types
    Server = mcp.server.lowlevel.Server
    stdio_server = mcp.server.stdio.stdio_server

    async with _upstream(config) as upstream:
        tools = await _list_tools(upstream)

        async def forward(name: str, arguments: dict):
            return await upstream.call_tool(name, arguments)

        proxy = GateProxy(
            config,
            forward,
            [t.name for t in tools],
            failed=lambda result: bool(getattr(result, "is_error", False)),
        )
        if proxy.unlabelled_tools:
            print(
                "consequence-gate: no label for "
                + ", ".join(proxy.unlabelled_tools)
                + "; these will be held for approval on every call.",
                file=sys.stderr,
            )

        async def on_list_tools(ctx, request):
            return types.ListToolsResult(tools=tools)

        async def on_call_tool(ctx, request):
            reply = await proxy.handle(request.name, request.arguments or {})
            if reply.ran:
                return reply.result
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=reply.message)],
                is_error=True,
            )

        server = Server(
            "consequence-gate",
            on_list_tools=on_list_tools,
            on_call_tool=on_call_tool,
        )
        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())
