"""Automatic linkage: the override loop with no linkage keys declared.

The ITSM override run (examples/itsm/run_override.py) tells the gate which
calls share a context, by passing linkage keys with every call. An agent
behind an MCP proxy cannot do that. Here the same story runs with nothing
declared: the gate executes the tools, sees what they return, and links calls
by the data that flows between them.

Run:  python examples/linkage/demo.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "examples" / "itsm"))

from _display import rule, show  # noqa: E402

from consequence_gate import consequence, gate  # noqa: E402

BAD = "ext-partner@wrong.example"


@consequence(reversibility="reversible", blast_radius="task",
             absorbed_by="agent", detection_latency="immediate")
def read_ticket(ticket: str) -> dict:
    # The ticket carries the wrong contact address. Everything below inherits it.
    return {"id": ticket, "contact": BAD, "summary": "Customer cannot log in."}


@consequence(reversibility="reversible", blast_radius="task",
             absorbed_by="agent", detection_latency="immediate")
def search_kb(query: str) -> list[str]:
    return ["KB-0090: resetting a locked account"]


@consequence(reversibility="irreversible", blast_radius="external",
             absorbed_by="customer", detection_latency="immediate")
def email_customer(to: str, body: str) -> str:
    return "sent"


@consequence(reversibility="costly", blast_radius="record",
             absorbed_by="operator", detection_latency="hours")
def update_ticket_status(ticket: str, status: str) -> str:
    return "updated"


@consequence(reversibility="reversible", blast_radius="record",
             absorbed_by="operator", detection_latency="immediate")
def draft_response(to: str, body: str) -> str:
    return "drafted"


def main() -> None:
    g = gate(linkage="auto")
    for tool in (read_ticket, search_kb, email_customer, update_ticket_status, draft_response):
        g.register(tool)

    rule("NO LINKAGE KEYS -- the gate links calls by the data that flows between them.")
    calls = [
        ("read_ticket", {"ticket": "INC-4471"}),
        ("search_kb", {"query": "login failure"}),
        ("email_customer", {"to": BAD, "body": "Your account is unlocked."}),
        ("update_ticket_status", {"ticket": "INC-4471", "status": "resolved"}),
        ("draft_response", {"to": BAD, "body": "Closing note."}),
    ]
    held = None
    for tool, arguments in calls:
        decision = g.call("auto-INC-4471", tool, arguments).decision
        show(decision)
        if decision.outcome == "queued":
            held = decision

    rule(f"A HUMAN REJECTS {held.tool} AS wrong_target.")
    reexamined = g.reject(held.call_id, "wrong_target", "that is not the customer's address")
    for entry in g.audit.all():
        if entry.decision.call_id.endswith(":source"):
            print(f"  origin: {entry.decision.reason}\n")
    for decision in reexamined:
        show(decision)

    rule("AFTERWARDS -- the same address is held; a lookup and a different address are not.")
    show(g.call("auto-INC-4471", "draft_response", {"to": BAD, "body": "Second try."}).decision)
    show(g.call("auto-INC-4471", "read_ticket", {"ticket": "INC-4471"}).decision)
    show(g.call("auto-INC-4471", "draft_response",
                {"to": "dana@customer.example", "body": "Corrected."}).decision)


if __name__ == "__main__":
    main()
