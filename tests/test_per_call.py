"""Tests for argument-dependent consequences: per-call classifiers on a tool,
and policy floors that match on a call's arguments.

Two properties matter most. A classifier that cannot classify a call falls back
to the declared worst case, and a call floor whose condition cannot be evaluated
still applies: both fail closed. And neither mechanism opens a path for
confidence to loosen a tier.
"""

import itertools
from dataclasses import replace

import pytest

from consequence_gate import (
    AuditLog,
    CallFloor,
    Consequence,
    Policy,
    Tier,
    consequence,
    gate,
    resolve,
)
from consequence_gate.consequence import rank

HIGH = 0.95
LOW = 0.50

RAN: list[str] = []


# --- fixtures: tools whose consequences depend on their arguments ----------


def classify_email(args: dict, declared: Consequence) -> Consequence | None:
    if args["to"].endswith("@acme.example"):
        return replace(
            declared,
            reversibility="costly",
            blast_radius="record",
            absorbed_by="operator",
            notes="the recipient is inside the company",
        )
    return None  # anything else keeps the declared worst case


@consequence(reversibility="irreversible", blast_radius="external",
             absorbed_by="customer", detection_latency="immediate",
             classify=classify_email)
def send_email(to: str, body: str) -> None:
    RAN.append(f"send_email:{to}")


@consequence(reversibility="costly", blast_radius="external",
             absorbed_by="customer", detection_latency="hours")
def refund(order: str, amount: float) -> None:
    RAN.append(f"refund:{amount}")


@consequence(reversibility="reversible", blast_radius="task",
             absorbed_by="agent", detection_latency="immediate")
def read_order(order: str) -> None:
    RAN.append("read_order")


REFUND_POLICY = Policy(
    call_floors=(
        CallFloor("large-refund", "refund", {"amount": {"gt": 500}}, Tier.REFUSE),
    )
)


def _gate(**kw):
    RAN.clear()
    g = gate(**kw)
    for fn in (send_email, refund, read_order):
        g.register(fn)
    return g


# --- 1. the classifier decides the consequence of one call -----------------


def test_same_tool_resolves_differently_by_argument():
    g = _gate()
    inside = g.submit("t", "send_email", {"to": "ana@acme.example", "body": "hi"}, HIGH)
    outside = g.submit("t", "send_email", {"to": "cust@other.example", "body": "hi"}, HIGH)

    assert inside.tier == Tier.EXECUTE_NOTIFY and inside.outcome == "executed"
    assert outside.tier == Tier.PROPOSE and outside.outcome == "queued"
    assert RAN == ["send_email:ana@acme.example"]


def test_decision_records_the_per_call_consequence_and_says_so():
    g = _gate()
    d = g.submit("t", "send_email", {"to": "ana@acme.example", "body": "hi"}, HIGH)

    assert d.consequence.basis == "arguments"
    assert d.consequence.blast_radius == "record"
    assert "Classified from this call's arguments" in d.reason
    assert "the recipient is inside the company" in d.reason


def test_classifier_returning_none_keeps_the_declared_label():
    g = _gate()
    d = g.submit("t", "send_email", {"to": "cust@other.example", "body": "hi"}, HIGH)

    assert d.consequence == g.registry.consequence_of("send_email")
    assert d.consequence.basis == "static"
    assert "arguments" not in d.reason


def test_tool_without_a_classifier_is_unchanged():
    g = _gate()
    d = g.submit("t", "read_order", {"order": "A1"}, HIGH)
    assert d.consequence.basis == "static"
    assert d.tier == Tier.EXECUTE


# --- 2. a classifier that cannot classify fails closed ---------------------


def test_classifier_that_raises_falls_back_to_the_declared_worst_case():
    g = _gate()
    # No "to" argument: classify_email raises KeyError.
    d = g.submit("t", "send_email", {"body": "hi"}, HIGH)

    assert d.tier == Tier.PROPOSE
    assert d.consequence.basis == "fallback"
    assert d.consequence.blast_radius == "external"
    assert "could not be classified" in d.reason
    assert "KeyError" in d.reason
    assert RAN == []


@pytest.mark.parametrize(
    "bad",
    [
        "reversible",  # not a Consequence at all
        Consequence("harmless", "task", "agent", "immediate"),  # invalid value
    ],
)
def test_invalid_classifier_output_falls_back(bad):
    g = gate()

    @consequence(reversibility="irreversible", blast_radius="system",
                 absorbed_by="operator", detection_latency="days",
                 classify=lambda args, declared: bad)
    def drop_table(name: str) -> None:
        RAN.append("drop_table")

    g.register(drop_table)
    d = g.submit("t", "drop_table", {"name": "users"}, HIGH)

    assert d.tier == Tier.PROPOSE
    assert d.consequence.basis == "fallback"
    assert d.consequence.reversibility == "irreversible"


def test_classifier_cannot_mutate_the_callers_arguments():
    def greedy(args, declared):
        args["to"] = "rewritten@acme.example"
        return None

    g = gate()
    g.register(send_email, classify=greedy)
    args = {"to": "cust@other.example", "body": "hi"}
    g.submit("t", "send_email", args, HIGH)
    assert args["to"] == "cust@other.example"


def test_classifier_can_be_passed_at_registration():
    g = gate()
    g.register(refund, classify=lambda args, declared: replace(
        declared, blast_radius="record", absorbed_by="operator"))
    d = g.submit("t", "refund", {"order": "A1", "amount": 5}, HIGH)
    assert d.consequence.basis == "arguments"
    assert d.tier == Tier.EXECUTE_NOTIFY


# --- 3. policy floors that match on arguments ------------------------------


def test_call_floor_applies_only_past_the_threshold():
    g = _gate(policy=REFUND_POLICY)
    small = g.submit("t", "refund", {"order": "A1", "amount": 40}, HIGH)
    large = g.submit("t", "refund", {"order": "A2", "amount": 5000}, HIGH)

    assert small.tier == Tier.PROPOSE and small.policy_applied is None
    assert large.tier == Tier.REFUSE and large.policy_applied == "large-refund"
    assert "Policy floor 'large-refund'" in large.reason


def test_call_floor_ignores_other_tools():
    floor = CallFloor("f", "refund", {"amount": {"gt": 500}}, Tier.REFUSE)
    assert not floor.matches("read_order", {"amount": 9999})


@pytest.mark.parametrize(
    "when,arguments,expected",
    [
        ({"env": "prod"}, {"env": "prod"}, True),
        ({"env": "prod"}, {"env": "staging"}, False),
        ({"amount": {"gte": 100, "lt": 200}}, {"amount": 100}, True),
        ({"amount": {"gte": 100, "lt": 200}}, {"amount": 200}, False),
        ({"db": {"in": ["billing", "auth"]}}, {"db": "auth"}, True),
        ({"db": {"not_in": ["scratch"]}}, {"db": "scratch"}, False),
        ({"query": {"matches": r"(?i)\bdrop\b"}}, {"query": "DROP TABLE x"}, True),
        ({"query": {"matches": r"(?i)\bdrop\b"}}, {"query": "select 1"}, False),
        # every named argument must satisfy its condition
        ({"env": "prod", "amount": {"gt": 10}}, {"env": "prod", "amount": 5}, False),
        ({"env": "prod", "amount": {"gt": 10}}, {"env": "prod", "amount": 50}, True),
        # no conditions: the floor covers every call to the tool
        ({}, {"anything": 1}, True),
    ],
)
def test_call_floor_conditions(when, arguments, expected):
    floor = CallFloor("f", "tool", when, Tier.PROPOSE)
    assert floor.matches("tool", arguments) is expected


@pytest.mark.parametrize(
    "when,arguments",
    [
        ({"amount": {"gt": 500}}, {}),  # argument absent
        ({"amount": {"gt": 500}}, {"amount": "lots"}),  # wrong type to compare
        ({"amount": {"gt": 500}}, {"amount": None}),
        ({"query": {"matches": "drop"}}, {"query": 42}),  # not a string
    ],
)
def test_call_floor_that_cannot_be_evaluated_fails_closed(when, arguments):
    floor = CallFloor("f", "tool", when, Tier.REFUSE)
    assert floor.matches("tool", arguments) is True


def test_resolve_without_arguments_applies_call_floors():
    c = Consequence("costly", "external", "customer", "hours")
    r = resolve("refund", c, HIGH, REFUND_POLICY)
    assert r.tier == Tier.REFUSE


def test_unknown_operator_is_rejected_when_the_policy_is_built():
    with pytest.raises(ValueError, match="unknown operator"):
        CallFloor("f", "refund", {"amount": {"bigger_than": 5}}, Tier.REFUSE)


def test_strictest_of_tool_class_and_call_floors_wins():
    c = Consequence("reversible", "task", "agent", "immediate")
    policy = Policy(
        tool_floors={"t": Tier.EXECUTE_NOTIFY},
        call_floors=(
            CallFloor("mild", "t", {"n": {"gt": 1}}, Tier.PROPOSE),
            CallFloor("hard", "t", {"n": {"gt": 10}}, Tier.REFUSE),
        ),
    )
    assert resolve("t", c, HIGH, policy, arguments={"n": 0}).tier == Tier.EXECUTE_NOTIFY
    mild = resolve("t", c, HIGH, policy, arguments={"n": 5})
    hard = resolve("t", c, HIGH, policy, arguments={"n": 50})
    assert (mild.tier, mild.policy_applied) == (Tier.PROPOSE, "mild")
    assert (hard.tier, hard.policy_applied) == (Tier.REFUSE, "hard")


def test_call_floors_load_from_yaml(tmp_path):
    path = tmp_path / "policy.yaml"
    path.write_text(
        """
floors:
  calls:
    - name: large-refund
      tool: refund
      when:
        amount: {gt: 500}
      min_tier: refuse
    - name: prod-sql
      tool: run_sql
      when:
        database: prod
      min_tier: propose
"""
    )
    policy = Policy.load(path)
    assert [f.name for f in policy.call_floors] == ["large-refund", "prod-sql"]
    c = Consequence("reversible", "task", "agent", "immediate")
    assert policy.floor_for("refund", c, {"amount": 501}) == (Tier.REFUSE, "large-refund")
    assert policy.floor_for("refund", c, {"amount": 500}) == (None, None)
    assert policy.floor_for("run_sql", c, {"database": "prod"}) == (Tier.PROPOSE, "prod-sql")


# --- 4. the central invariant still holds ----------------------------------


def test_confidence_never_loosens_with_call_floors_across_the_matrix():
    policy = Policy(
        call_floors=(CallFloor("f", "t", {"n": {"gt": 10}}, Tier.EXECUTE_NOTIFY),)
    )
    matrix = itertools.product(
        ["reversible", "costly", "irreversible"],
        ["task", "record", "system", "external"],
        ["agent", "operator", "customer", "regulator"],
        ["immediate", "hours", "days", "unbounded"],
        ["static", "arguments", "fallback"],
        [{"n": 0}, {"n": 50}, {}],
    )
    for rev, blast, absorbed, latency, basis, arguments in matrix:
        c = Consequence(rev, blast, absorbed, latency, basis=basis)
        low = resolve("t", c, LOW, policy, arguments=arguments)
        high = resolve("t", c, HIGH, policy, arguments=arguments)
        sure = resolve("t", c, 1.0, policy, arguments=arguments)
        assert rank(low.tier) >= rank(high.tier) == rank(sure.tier)


def test_high_confidence_cannot_buy_past_a_classifier_or_a_call_floor():
    g = _gate(policy=REFUND_POLICY)
    email = g.submit("t", "send_email", {"to": "cust@other.example", "body": "x"}, 1.0)
    big = g.submit("t", "refund", {"order": "A1", "amount": 5000}, 1.0)
    assert email.tier == Tier.PROPOSE
    assert big.tier == Tier.REFUSE
    assert RAN == []


# --- 5. the rest of the system sees the per-call consequence ---------------


def test_audit_round_trip_keeps_the_basis(tmp_path):
    path = tmp_path / "audit.jsonl"
    g = _gate(audit=AuditLog(path))
    g.submit("t", "send_email", {"to": "ana@acme.example", "body": "hi"}, HIGH)
    g.submit("t", "send_email", {"body": "hi"}, HIGH)

    replayed = AuditLog.replay(path)
    assert [e.decision.consequence.basis for e in replayed] == ["arguments", "fallback"]
    assert replayed[0].decision.consequence == g.audit.all()[0].decision.consequence


def test_reexamination_judges_a_call_on_its_recorded_classification():
    g = _gate(policy=REFUND_POLICY)
    ctx = {"source_record": "ORD-9"}
    g.submit("t", "refund", {"order": "ORD-9", "amount": 40}, HIGH, context=ctx)
    note = g.submit(
        "t", "send_email", {"to": "ana@acme.example", "body": "refunded"}, HIGH,
        context=ctx,
    )
    assert note.outcome == "executed"  # internal note went straight through

    revised = g.reject("t:c0", "wrong_target")

    assert len(revised) == 1
    pulled = revised[0]
    assert pulled.call_id == "t:c1:re"
    assert pulled.tier == Tier.PROPOSE
    # Still judged as the internal email it was, not as the declared worst case.
    assert pulled.consequence.basis == "arguments"
    assert pulled.consequence.blast_radius == "record"
