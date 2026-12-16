"""Run the gate as an MCP server in front of another MCP server.

    consequence-gate mcp --config gate.yaml

The proxy launches the upstream server named in the config, lists its tools,
and serves the same tools over stdio. Every `tools/call` goes through
`proxy.GateProxy` first. An MCP client is pointed at this command instead of at
the upstream one, and nothing else about the client changes.

Only tools are proxied. Resources and prompts are not passed through.

Requires the `mcp` extra: pip install "consequence-gate[mcp]".
"""

from __future__ import annotations

import sys

from .proxy import GateProxy, ProxyConfig


async def serve(config: ProxyConfig) -> None:
    try:
        from mcp import Client, StdioServerParameters, types
        from mcp.server.lowlevel import Server
        from mcp.server.stdio import stdio_server
    except ImportError as exc:  # pragma: no cover - exercised only without the extra
        raise SystemExit(
            'The MCP proxy needs the MCP SDK: pip install "consequence-gate[mcp]"'
        ) from exc

    upstream_cfg = config.upstream
    if not upstream_cfg.get("command"):
        raise SystemExit("config: `upstream.command` is required")
    params = StdioServerParameters(
        command=upstream_cfg["command"],
        args=[str(a) for a in upstream_cfg.get("args", [])],
        env=upstream_cfg.get("env"),
        cwd=upstream_cfg.get("cwd"),
    )

    async with Client(params) as upstream:
        tools = []
        cursor = None
        while True:
            page = await upstream.list_tools(cursor=cursor)
            tools.extend(page.tools)
            cursor = page.next_cursor
            if not cursor:
                break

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
