"""Automatic linkage: the override loop finds related calls from the data they
share, without the caller declaring linkage keys."""

import asyncio

import pytest

from consequence_gate import Consequence, GateProxy, ProxyConfig, Tier, gate
from consequence_gate.linkage import DERIVED_FROM, Seen, atoms, derive, shared_link

READ = Consequence("reversible", "task", "agent", "immediate")
NOTE = Consequence("costly", "record", "operator", "hours")
SEND = Consequence("irreversible", "external", "customer", "immediate")
# Runs without review, but leaves something behind for an operator.
DRAFT = Consequence("reversible", "record", "operator", "immediate")

BAD = "ext-partner@wrong.example"


# --- what counts as a distinctive value ------------------------------------------


def test_atoms_keeps_whole_values_and_identifiers_and_drops_the_rest():
    found = atoms(
        {
            "to": BAD,
            "channel": "general",
            "flag": "yes",
            "priority": 3,
            "urgent": True,
            "order": 44710,
            "who": "Alice Smith",
            "body": "Ticket INC-4471, see https://kb.example/a?id=9. Thanks.",
        }
    )
    assert {BAD, "44710", "alice smith", "general", "inc-4471", "https://kb.example/a?id=9"} <= found
    # Short values, small numbers, booleans, and ordinary words inside prose.
    assert not {"yes", "3", "true", "thanks", "ticket"} & found


def test_atoms_ignores_keys_and_reads_objects():
    class Result:
        def model_dump(self):
            return {"content": [{"text": "sent to " + BAD}]}

    assert atoms({"INC-4471": "on"}) == frozenset()
    assert BAD in atoms(Result())
    assert atoms(None) == atoms(True) == atoms("ok") == frozenset()


def test_derive_names_the_results_a_call_draws_on():
    history = [
        Seen("t:c0", "read_ticket", atoms({"id": "INC-4471", "contact": BAD})),
        Seen("t:c1", "search_kb", atoms(["KB-0090 password resets"])),
    ]
    assert derive({"to": BAD, "body": "hello"}, history) == [
        {"call_id": "t:c0", "tool": "read_ticket", "values": [BAD]}
    ]
    assert derive({"n": 1, "mode": "fast"}, history) == []


def test_shared_link_prefers_a_shared_value_over_a_shared_source():
    from_ticket = {DERIVED_FROM: [{"call_id": "t:c0", "tool": "read_ticket", "values": [BAD]}]}
    other = {DERIVED_FROM: [{"call_id": "t:c0", "tool": "read_ticket", "values": ["inc-4471"]}]}

    same_value = shared_link({"to": BAD}, from_ticket, {"cc": BAD}, {})
    assert same_value == f"the value '{BAD}' (taken from the result of call t:c0, read_ticket)"

    same_source = shared_link({"to": BAD}, from_ticket, {"ticket": "INC-4471"}, other)
    assert same_source == "a source (the result of call t:c0, read_ticket)"
    assert shared_link({"to": BAD}, from_ticket, {"ticket": "INC-4471"}, other,
                       shared_source=False) is None
    assert shared_link({"to": BAD}, {}, {"to": "ana@acme.example"}, {}) is None


# --- the override loop, with no declared keys --------------------------------------


def _support_gate(linkage):
    g = gate(linkage=linkage)
    g.register(lambda ticket: {"id": ticket, "contact": BAD, "text": "cannot log in"},
               name="read_ticket", consequence=READ)
    g.register(lambda query: ["KB-0090 password resets"], name="search_kb", consequence=READ)
    g.register(lambda to, body: "sent", name="email_customer", consequence=SEND)
    g.register(lambda ticket, status: "ok", name="update_ticket_status", consequence=NOTE)
    g.register(lambda to, body: "drafted", name="draft_response", consequence=DRAFT)
    g.register(lambda address: {"address": address, "known": False},
               name="lookup_contact", consequence=READ)
    return g


def _run_trace(g):
    g.call("t", "read_ticket", {"ticket": "INC-4471"})
    g.call("t", "search_kb", {"query": "login failure"})
    held = g.call("t", "email_customer", {"to": BAD, "body": "fixed"})
    g.call("t", "update_ticket_status", {"ticket": "INC-4471", "status": "resolved"})
    g.call("t", "draft_response", {"to": BAD, "body": "closing note"})
    return held.decision


def test_rejection_pulls_back_calls_linked_only_by_their_data():
    g = _support_gate("auto")
    held = _run_trace(g)
    assert held.tier is Tier.PROPOSE

    revised = g.reject(held.call_id, "wrong_target")
    assert {d.tool: d.tier for d in revised} == {
        "update_ticket_status": Tier.PROPOSE,
        "draft_response": Tier.PROPOSE,
    }
    by_tool = {d.tool: d.reason for d in revised}
    assert f"Shares the value '{BAD}' (taken from the result of call t:c0, read_ticket)" in by_tool["draft_response"]
    assert "Shares a source (the result of call t:c0, read_ticket)" in by_tool["update_ticket_status"]
    assert all(r.startswith("Pulled back after re-examination") for r in by_tool.values())
    # The unrelated search is left alone, and the ticket read is named as the origin.
    ids = [e.decision.call_id for e in g.audit.all()]
    assert "t:c1:re" not in ids and "t:c0:source" in ids
    assert {d.call_id for d in g.pending()} == {"t:c3:re", "t:c4:re"}


def test_values_mode_needs_a_shared_value():
    g = _support_gate("values")
    held = _run_trace(g)
    assert [d.tool for d in g.reject(held.call_id, "wrong_target")] == ["draft_response"]


def test_without_linkage_undeclared_calls_are_not_linked():
    g = _support_gate(None)
    held = _run_trace(g)
    assert g.reject(held.call_id, "wrong_target") == []
    assert all(DERIVED_FROM not in e.context for e in g.audit.all())


def test_what_a_call_drew_on_is_recorded_in_the_audit_context():
    g = _support_gate("auto")
    _run_trace(g)
    email = next(e for e in g.audit.all() if e.decision.tool == "email_customer")
    assert email.context[DERIVED_FROM] == [
        {"call_id": "t:c0", "tool": "read_ticket", "values": [BAD]}
    ]


# --- a rejection also covers the calls that come after it --------------------------


def test_calls_after_a_rejection_that_reuse_its_value_are_held():
    g = _support_gate("auto")
    held = _run_trace(g)
    g.reject(held.call_id, "wrong_target")

    again = g.call("t", "draft_response", {"to": BAD, "body": "second try"})
    assert again.decision.tier is Tier.PROPOSE and not again.executed
    assert f"Shares the value '{BAD}'" in again.decision.reason
    assert "which a human rejected as 'wrong_target'" in again.decision.reason

    clean = g.call("t", "draft_response", {"to": "ana@acme.example", "body": "hi"})
    assert clean.executed
    other_trace = g.call("t2", "draft_response", {"to": BAD, "body": "hi"})
    assert other_trace.executed  # a rejection is evidence within its own trace


def test_automatic_links_leave_lookups_alone():
    # A self-contained call (reversible, task-level, absorbed by the agent) has
    # nothing for a human to review, and the agent needs to be able to look
    # again at what it got wrong.
    g = _support_gate("auto")
    g.call("t", "read_ticket", {"ticket": "INC-4471"})
    held = g.call("t", "email_customer", {"to": BAD, "body": "fixed"})
    before = g.call("t", "lookup_contact", {"address": BAD})
    assert g.reject(held.decision.call_id, "wrong_target") == []
    after = g.call("t", "lookup_contact", {"address": BAD})
    assert before.executed and after.executed


def test_declared_keys_also_taint_later_calls_without_automatic_linkage():
    g = _support_gate(None)
    held = g.call("t", "email_customer", {"to": BAD, "body": "x"},
                  context={"target_entity": BAD})
    g.reject(held.decision.call_id, "wrong_target")
    later = g.call("t", "draft_response", {"to": BAD, "body": "x"},
                   context={"target_entity": BAD})
    assert later.decision.tier is Tier.PROPOSE
    assert g.call("t", "draft_response", {"to": BAD, "body": "x"}).executed


def test_a_call_is_not_pulled_back_twice():
    g = _support_gate("auto")
    held = _run_trace(g)
    second = g.call("t", "email_customer", {"to": BAD, "body": "retry"})
    first = g.reject(held.call_id, "wrong_target")
    assert len(first) == 2
    # The second rejection finds the same two calls already re-examined, and
    # does not treat the follow-up records as calls.
    assert g.reject(second.decision.call_id, "wrong_target") == []
    ids = [e.decision.call_id for e in g.audit.all()]
    assert len(ids) == len(set(ids)) + 2  # only the two override records repeat an id


def test_linkage_never_loosens_a_decision():
    plain, linked = _support_gate(None), _support_gate("auto")
    for g in (plain, linked):
        _run_trace(g)
    tiers = lambda g: [(e.decision.tool, e.decision.tier) for e in g.audit.all()]
    assert tiers(plain) == tiers(linked)


def test_unknown_linkage_mode_is_rejected():
    with pytest.raises(ValueError):
        gate(linkage="guess")


# --- through the proxy ----------------------------------------------------------------


class Upstream:
    def __init__(self):
        self.calls = []

    async def __call__(self, name, arguments):
        self.calls.append((name, arguments))
        if name == "read_ticket":
            return {"content": [{"type": "text", "text": f"Contact: {BAD}. Cannot log in."}]}
        return f"{name} ok"


def _proxy(tmp_path, **extra):
    label = dict(zip(("reversibility", "blast_radius", "absorbed_by", "detection_latency"),
                     ("reversible", "task", "agent", "immediate")))
    config = ProxyConfig.from_dict(
        {
            "state_dir": str(tmp_path / "state"),
            "tools": {
                "read_ticket": label,
                "draft_response": {**label, "blast_radius": "record", "absorbed_by": "operator"},
                "email_customer": {**label, "reversibility": "irreversible",
                                   "blast_radius": "external", "absorbed_by": "customer"},
            },
            **extra,
        }
    )
    upstream = Upstream()
    return GateProxy(config, upstream, ["read_ticket", "draft_response", "email_customer"]), upstream


def run(coro):
    return asyncio.run(coro)


def test_proxy_rejection_reexamines_calls_that_share_its_data(tmp_path):
    proxy, upstream = _proxy(tmp_path)
    run(proxy.handle("read_ticket", {"ticket": "INC-4471"}))
    held = run(proxy.handle("email_customer", {"to": BAD, "body": "fixed"}))
    ran = run(proxy.handle("draft_response", {"to": BAD, "body": "closing"}))
    assert ran.ran

    proxy.queue.decide(held.decision.call_id, "rejected", reason_code="wrong_target")

    # The next call of any kind makes the proxy act on the rejection: the draft
    # that already ran is put in front of a human, and a new use of the bad
    # address is held.
    later = run(proxy.handle("draft_response", {"to": BAD, "body": "another"}))
    assert not later.ran and "HELD for human approval" in later.message
    assert "which a human rejected as 'wrong_target'" in later.message
    pending = {d.call_id: d for d in proxy.queue.pending()}
    assert ran.decision.call_id + ":re" in pending
    assert pending[ran.decision.call_id + ":re"].reason.startswith("Pulled back")
    assert len(upstream.calls) == 2  # the read and the first draft; nothing since


def test_proxy_linkage_can_be_turned_off(tmp_path):
    proxy, _ = _proxy(tmp_path, linkage="off")
    assert proxy.gate.linkage is None
    run(proxy.handle("read_ticket", {"ticket": "INC-4471"}))
    held = run(proxy.handle("email_customer", {"to": BAD, "body": "fixed"}))
    proxy.queue.decide(held.decision.call_id, "rejected", reason_code="wrong_target")
    assert run(proxy.handle("draft_response", {"to": BAD, "body": "x"})).ran

    with pytest.raises(ValueError, match="linkage"):
        ProxyConfig.from_dict({"linkage": "guess"})
