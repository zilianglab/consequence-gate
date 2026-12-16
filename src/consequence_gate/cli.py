"""Command line: run the MCP proxy, and decide the calls it is holding.

    consequence-gate mcp --config gate.yaml
    consequence-gate approvals list    --config gate.yaml
    consequence-gate approvals approve <id> --config gate.yaml
    consequence-gate approvals reject  <id> --reason wrong_target --config gate.yaml
"""

from __future__ import annotations

import argparse
import asyncio
import json
import textwrap

from .override import REASON_CODES
from .proxy import ProxyConfig
from .store import Held, SqliteApprovalQueue


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="consequence-gate", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)

    def with_config(p: argparse.ArgumentParser) -> argparse.ArgumentParser:
        p.add_argument("--config", required=True, help="path to the gate config (YAML)")
        return p

    with_config(sub.add_parser("mcp", help="run the gate as an MCP proxy over stdio"))

    approvals = sub.add_parser("approvals", help="decide held calls")
    actions = approvals.add_subparsers(dest="action", required=True)
    listing = with_config(actions.add_parser("list", help="show calls waiting for a human"))
    listing.add_argument("--all", action="store_true", help="include calls already decided")
    approve = with_config(actions.add_parser("approve", help="approve one held call"))
    approve.add_argument("call_id")
    reject = with_config(actions.add_parser("reject", help="reject one held call"))
    reject.add_argument("call_id")
    reject.add_argument("--reason", required=True, choices=sorted(REASON_CODES))
    reject.add_argument("--note", default="")

    args = parser.parse_args(argv)
    config = ProxyConfig.load(args.config)

    if args.command == "mcp":
        from .mcp_proxy import serve

        asyncio.run(serve(config))
        return 0

    queue = SqliteApprovalQueue(config.queue_path)
    try:
        if args.action == "list":
            rows = queue.all() if args.all else [h for h in queue.all() if h.status == "pending"]
            if not rows:
                print("Nothing is waiting for approval.")
            for held in rows:
                _show(held)
        elif args.action == "approve":
            queue.decide(args.call_id, "approved")
            print(f"Approved {args.call_id}. It runs when the agent sends the call again.")
        else:
            queue.decide(args.call_id, "rejected", reason_code=args.reason, note=args.note)
            print(f"Rejected {args.call_id} as '{args.reason}'.")
    except KeyError as exc:
        print(f"error: {exc.args[0]}")
        return 1
    return 0


def _show(held: Held) -> None:
    d = held.decision
    state = held.status if held.verdict is None else f"{held.status}, {held.verdict}"
    print(f"{d.call_id}  [{state}]  {d.tool}({json.dumps(d.arguments)})")
    print(textwrap.fill(d.reason, width=88, initial_indent="    ", subsequent_indent="    "))
    print()


if __name__ == "__main__":
    raise SystemExit(main())
