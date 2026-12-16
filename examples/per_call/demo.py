"""Per-call consequences: the same tool, resolved differently by its arguments.

A static label describes a tool. But an email to a colleague and an email to a
customer are the same tool with different consequences, and so are a SELECT and
a DELETE. Two mechanisms cover this, and both are still declarations written by
a human:

  * a classifier on the tool, a pure function from one call's arguments to its
    consequence. The static label is the worst case, and is what the gate uses
    whenever the classifier does not recognise the call.
  * a policy floor that matches on arguments, for bounds the enterprise sets.

Run:  python examples/per_call/demo.py
"""

from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "examples" / "itsm"))

from _display import rule, show  # noqa: E402

from consequence_gate import Consequence, consequence, gate  # noqa: E402

# --- classifiers -----------------------------------------------------------
# Each returns the consequence of one call, or None to keep the declared label.


def classify_email(args: dict, declared: Consequence) -> Consequence | None:
    if args["to"].endswith("@acme.example"):
        # A wrong internal note is corrected with a follow-up, and a colleague
        # absorbs it rather than a customer.
        return replace(
            declared,
            reversibility="costly",
            blast_radius="record",
            absorbed_by="operator",
            notes="the recipient is inside the company",
        )
    return None


def classify_sql(args: dict, declared: Consequence) -> Consequence | None:
    statement = args["query"].strip().rstrip(";").lower()
    if statement.startswith("select ") and ";" not in statement:
        return replace(
            declared,
            reversibility="reversible",
            blast_radius="task",
            absorbed_by="agent",
            detection_latency="immediate",
            notes="a single read-only SELECT",
        )
    # Anything not recognised as read-only keeps the declared worst case. The
    # classifier lists what is known to be safe, not what is known to be risky.
    return None


# --- tools -----------------------------------------------------------------


@consequence(reversibility="irreversible", blast_radius="external",
             absorbed_by="customer", detection_latency="immediate",
             classify=classify_email)
def send_email(to: str, body: str) -> None:
    pass


@consequence(reversibility="irreversible", blast_radius="system",
             absorbed_by="operator", detection_latency="days",
             classify=classify_sql)
def run_sql(query: str) -> None:
    pass


@consequence(reversibility="costly", blast_radius="external",
             absorbed_by="customer", detection_latency="hours")
def refund(order: str, amount: float) -> None:
    pass


def main() -> None:
    g = gate(policy=str(Path(__file__).with_name("policy.yaml")))
    for fn in (send_email, run_sql, refund):
        g.register(fn)
    t = "per-call"

    rule("ONE TOOL, TWO RECIPIENTS -- the classifier reads the arguments.")
    show(g.submit(t, "send_email", {"to": "ana@acme.example", "body": "FYI"}, 0.93))
    show(g.submit(t, "send_email", {"to": "cust@other.example", "body": "FYI"}, 0.99))

    rule("A GENERIC TOOL -- only what is recognised as safe is treated as safe.")
    show(g.submit(t, "run_sql", {"query": "SELECT id FROM orders WHERE open"}, 0.95))
    show(g.submit(t, "run_sql", {"query": "DELETE FROM orders WHERE open"}, 0.95))
    # Not a string: the classifier raises, and the gate assumes the worst case.
    show(g.submit(t, "run_sql", {"query": None}, 0.95))

    rule("A POLICY FLOOR ON AN ARGUMENT -- the amount decides, not the tool.")
    show(g.submit(t, "refund", {"order": "ORD-1", "amount": 40}, 0.97))
    show(g.submit(t, "refund", {"order": "ORD-2", "amount": 5000}, 0.97))
    # No amount at all: the floor cannot be evaluated, so it applies.
    show(g.submit(t, "refund", {"order": "ORD-3"}, 0.97))


if __name__ == "__main__":
    main()
