"""Tests for running the gate in front of remote tools: optional confidence,
return values and async calls on the gate, the persistent approval queue, and
the proxy core. None of this needs the MCP SDK."""

import asyncio

import pytest
import yaml

from consequence_gate import (
    AuditLog,
    Consequence,
    GateProxy,
    Policy,
    ProxyConfig,
    SqliteApprovalQueue,
    Tier,
    gate,
    resolve,
)

READ = Consequence("reversible", "task", "agent", "immediate")
NOTIFY = Consequence("costly", "record", "operator", "hours")
SEND = Consequence("irreversible", "external", "customer", "immediate")


# --- confidence is optional -------------------------------------------------


def test_no_confidence_is_not_low_confidence():
    without = resolve("t", READ, None, Policy())
    low = resolve("t", READ, 0.2, Policy())
    assert without.tier == Tier.EXECUTE
    assert low.tier == Tier.EXECUTE_NOTIFY
    assert "No confidence was supplied" in without.reason


def test_no_confidence_resolves_like_full_confidence_everywhere():
    for rev in ("reversible", "costly", "irreversible"):
        for blast in ("task", "record", "system", "external"):
            for who in ("agent", "operator", "customer", "regulator"):
                c = Consequence(rev, blast, who, "hours")
                assert resolve("t", c, None, Policy()).tier == resolve("t", c, 1.0, Policy()).tier


def test_override_reexamination_works_without_confidence():
    g = gate()
    g.register(lambda **_: None, name="send", consequence=SEND)
    g.register(lambda **_: None, name="note", consequence=NOTIFY)
    ctx = {"source_record": "R1"}
    g.submit("t", "send", {}, context=ctx)
    assert g.submit("t", "note", {}, context=ctx).outcome == "executed"

    revised = g.reject("t:c0", "wrong_target")
    assert [d.tier for d in revised] == [Tier.PROPOSE]
    assert revised[0].confidence is None


# --- return values and async tools ------------------------------------------


def test_call_returns_the_tools_value_and_its_error():
    g = gate()
    g.register(lambda x: x * 2, name="double", consequence=READ)

    def boom():
        raise RuntimeError("nope")

    g.register(boom, name="boom", consequence=READ)

    ok = g.call("t", "double", {"x": 21})
    bad = g.call("t", "boom", {})
    assert (ok.value, ok.error, ok.executed) == (42, None, True)
    assert isinstance(bad.error, RuntimeError) and bad.value is None
    assert [e.success for e in g.audit.all()] == [True, False]


def test_held_call_returns_no_value_until_committed():
    g = gate()
    g.register(lambda: "sent", name="send", consequence=SEND)
    held = g.call("t", "send", {})
    assert (held.value, held.executed) == (None, False)
    assert g.commit(held.decision.call_id).value == "sent"


def test_async_tools_run_through_acall_and_acommit():
    async def fetch(x):
        await asyncio.sleep(0)
        return x + 1

    async def send():
        return "sent"

    g = gate()
    g.register(fetch, name="fetch", consequence=READ)
    g.register(send, name="send", consequence=SEND)

    async def scenario():
        first = await g.acall("t", "fetch", {"x": 1})
        held = await g.acall("t", "send", {})
        done = await g.acommit(held.decision.call_id)
        return first, held, done

    first, held, done = asyncio.run(scenario())
    assert first.value == 2
    assert held.decision.outcome == "queued"
    assert done.value == "sent" and done.decision.call_id == "t:c1:approved"

    with pytest.raises(TypeError, match="acall"):
        g.call("t", "fetch", {"x": 1})


# --- the audit log can resume ------------------------------------------------


def test_audit_log_resumes_instead_of_truncating(tmp_path):
    path = tmp_path / "audit.jsonl"
    g = gate(audit=AuditLog(path))
    g.register(lambda: None, name="read", consequence=READ)
    g.submit("t", "read", {})
    g.submit("t", "read", {})

    resumed = AuditLog(path, resume=True)
    assert len(resumed) == 2
    g2 = gate(audit=resumed)
    g2.register(lambda: None, name="read", consequence=READ)
    g2.submit("u", "read", {})
    assert [e.seq for e in AuditLog.replay(path)] == [0, 1, 2]


# --- the persistent queue ----------------------------------------------------


def _held_decision(tmp_path, tool="send", arguments=None):
    queue = SqliteApprovalQueue(tmp_path / "q.db")
    g = gate(queue=queue)
    g.register(lambda **_: "sent", name=tool, consequence=SEND)
    return g, queue, g.submit("t", tool, arguments or {"to": "a"})


def test_queue_survives_a_new_process(tmp_path):
    _, _, decision = _held_decision(tmp_path)
    reopened = SqliteApprovalQueue(tmp_path / "q.db")
    assert [d.call_id for d in reopened.pending()] == [decision.call_id]
    assert reopened.pending()[0] == decision
    assert decision.call_id in reopened


def test_gate_approves_from_the_persistent_queue(tmp_path):
    g, queue, decision = _held_decision(tmp_path)
    assert g.approve(decision.call_id).outcome == "executed"
    assert queue.pending() == [] and decision.call_id not in queue
    with pytest.raises(KeyError):
        queue.pop(decision.call_id)


def test_decide_records_a_verdict_without_executing(tmp_path):
    g, queue, decision = _held_decision(tmp_path)
    held = queue.decide(decision.call_id, "rejected", reason_code="wrong_target", note="typo")
    assert (held.status, held.verdict, held.reason_code) == ("decided", "rejected", "wrong_target")
    assert queue.pending() == []
    assert [h.call_id for h in queue.decided()] == [decision.call_id]
    assert len(g.audit) == 1  # nothing ran, nothing was logged
    with pytest.raises(KeyError):
        queue.decide(decision.call_id, "approved")  # already decided
    with pytest.raises(ValueError):
        queue.decide(decision.call_id, "maybe")


def test_latest_matches_only_the_exact_call(tmp_path):
    _, queue, decision = _held_decision(tmp_path, arguments={"to": "a", "n": 1})
    assert queue.latest("send", {"n": 1, "to": "a"}).call_id == decision.call_id
    assert queue.latest("send", {"to": "b", "n": 1}) is None
    assert queue.latest("other", {"to": "a", "n": 1}) is None


# --- the proxy core ----------------------------------------------------------


LABEL = {"reversibility": "reversible", "blast_radius": "task",
         "absorbed_by": "agent", "detection_latency": "immediate"}


def _config(tmp_path, **extra) -> ProxyConfig:
    return ProxyConfig.from_dict(
        {
            "state_dir": str(tmp_path / "state"),
            "tools": {
                "read": LABEL,
                "send": {**LABEL, "reversibility": "irreversible",
                         "blast_radius": "external", "absorbed_by": "customer"},
            },
            **extra,
        }
    )


class Upstream:
    def __init__(self):
        self.calls = []

    async def __call__(self, name, arguments):
        self.calls.append((name, arguments))
        if arguments.get("fail"):
            raise RuntimeError("upstream is down")
        return f"{name} ok"


def _proxy(tmp_path, upstream=None, tools=("read", "send", "mystery"), **extra):
    upstream = upstream or Upstream()
    return GateProxy(_config(tmp_path, **extra), upstream, list(tools)), upstream


def run(coro):
    return asyncio.run(coro)


def test_safe_call_is_forwarded_and_its_result_returned(tmp_path):
    proxy, upstream = _proxy(tmp_path)
    reply = run(proxy.handle("read", {"id": 1}))
    assert reply.ran and reply.result == "read ok"
    assert upstream.calls == [("read", {"id": 1})]


def test_held_call_is_not_forwarded(tmp_path):
    proxy, upstream = _proxy(tmp_path)
    reply = run(proxy.handle("send", {"to": "a"}))
    assert not reply.ran and upstream.calls == []
    assert reply.message.startswith("HELD for human approval")
    assert reply.decision.call_id in reply.message


def test_repeating_a_held_call_does_not_queue_it_twice(tmp_path):
    proxy, upstream = _proxy(tmp_path)
    first = run(proxy.handle("send", {"to": "a"}))
    again = run(proxy.handle("send", {"to": "a"}))
    assert again.decision.call_id == first.decision.call_id
    assert len(proxy.queue.pending()) == 1 and upstream.calls == []


def test_approval_from_another_process_lets_the_retry_through_once(tmp_path):
    proxy, upstream = _proxy(tmp_path)
    held = run(proxy.handle("send", {"to": "a"}))

    # The approver is a different process: it only ever touches the queue file.
    SqliteApprovalQueue(proxy.config.queue_path).decide(held.decision.call_id, "approved")

    retry = run(proxy.handle("send", {"to": "a"}))
    assert retry.ran and retry.result == "send ok"
    assert upstream.calls == [("send", {"to": "a"})]
    assert retry.decision.call_id.endswith(":approved")

    # The grant is spent: the same call is held again.
    third = run(proxy.handle("send", {"to": "a"}))
    assert not third.ran and third.decision.call_id != held.decision.call_id
    assert len(upstream.calls) == 1


def test_approval_does_not_cover_different_arguments(tmp_path):
    proxy, upstream = _proxy(tmp_path)
    held = run(proxy.handle("send", {"to": "a"}))
    proxy.queue.decide(held.decision.call_id, "approved")
    other = run(proxy.handle("send", {"to": "attacker"}))
    assert not other.ran and upstream.calls == []


def test_rejection_from_another_process_is_reported_and_audited(tmp_path):
    proxy, upstream = _proxy(tmp_path)
    held = run(proxy.handle("send", {"to": "a"}))
    proxy.queue.decide(held.decision.call_id, "rejected", reason_code="wrong_target", note="typo")

    retry = run(proxy.handle("send", {"to": "a"}))
    assert not retry.ran and upstream.calls == []
    assert "REJECTED by a human as 'wrong_target' (typo)" in retry.message
    assert [e.decision.outcome for e in proxy.gate.audit.all()] == ["queued", "overridden"]

    # Still rejected on a third attempt, and not queued again.
    assert "REJECTED" in run(proxy.handle("send", {"to": "a"})).message
    assert proxy.queue.pending() == []


def test_unlabelled_tool_is_held(tmp_path):
    proxy, upstream = _proxy(tmp_path)
    assert proxy.unlabelled_tools == ["mystery"]
    reply = run(proxy.handle("mystery", {}))
    assert not reply.ran and upstream.calls == []
    assert reply.decision.tier == Tier.PROPOSE
    assert "no label in the gate config" in reply.message


def test_policy_floor_refuses_through_the_proxy(tmp_path):
    proxy, upstream = _proxy(
        tmp_path,
        floors={"calls": [{"name": "no-strangers", "tool": "send",
                           "when": {"to": {"not_in": ["a"]}}, "min_tier": "refuse"}]},
    )
    reply = run(proxy.handle("send", {"to": "stranger"}))
    assert not reply.ran and reply.message.startswith("REFUSED")
    assert "no-strangers" in reply.message and upstream.calls == []
    assert proxy.queue.pending() == []


def test_upstream_failure_is_reported_not_raised(tmp_path):
    proxy, _ = _proxy(tmp_path)
    reply = run(proxy.handle("read", {"fail": True}))
    assert not reply.ran and "upstream is down" in reply.message
    assert proxy.gate.audit.all()[-1].success is False


def test_an_error_result_is_passed_back_but_audited_as_a_failure(tmp_path):
    # The upstream answers, and the answer itself says the tool failed (MCP's
    # `is_error`). The caller still gets that answer; the audit says it failed.
    proxy, _ = _proxy(tmp_path)
    proxy.failed = lambda result: result == "read ok"
    reply = run(proxy.handle("read", {}))
    assert reply.ran and reply.result == "read ok"
    assert proxy.gate.audit.all()[-1].success is False

    proxy.failed = lambda result: False
    assert run(proxy.handle("read", {"again": 1})).ran
    assert proxy.gate.audit.all()[-1].success is True


def test_unknown_tool_is_not_forwarded(tmp_path):
    proxy, upstream = _proxy(tmp_path)
    reply = run(proxy.handle("nope", {}))
    assert not reply.ran and upstream.calls == []


def test_held_call_survives_a_proxy_restart(tmp_path):
    proxy, _ = _proxy(tmp_path)
    held = run(proxy.handle("send", {"to": "a"}))
    proxy.queue.decide(held.decision.call_id, "approved")

    restarted, upstream = _proxy(tmp_path)
    assert restarted.trace_id != proxy.trace_id
    retry = run(restarted.handle("send", {"to": "a"}))
    assert retry.ran and upstream.calls == [("send", {"to": "a"})]
    assert len(restarted.gate.audit) == 2  # the original hold, then the commit


def test_config_rejects_a_bad_label(tmp_path):
    with pytest.raises(ValueError, match="tools.read"):
        ProxyConfig.from_dict({"tools": {"read": {**LABEL, "blast_radius": "galaxy"}}})
    with pytest.raises(ValueError, match="needs reversibility"):
        ProxyConfig.from_dict({"tools": {"read": {"blast_radius": "task"}}})


# --- label stubs ----------------------------------------------------------------


def test_label_stub_lists_only_unlabelled_tools_at_the_worst_case(tmp_path):
    from consequence_gate.proxy import UNLABELLED, ToolInfo, label_stub

    config = _config(tmp_path)
    tools = [
        ToolInfo("read", "Read a thing."),
        ToolInfo("mystery", "Does\n  something.", hints=("read-only",)),
    ]
    stub = label_stub(tools, config)
    assert "1 of 2 tools have no label" in stub
    assert "# Does something." in stub and "read-only" in stub

    # What it prints is a valid `tools:` block, and pasting it unedited changes
    # nothing: the entry is the label an unlabelled tool already gets.
    pasted = ProxyConfig.from_dict({"tools": yaml.safe_load("tools:\n" + stub)["tools"]})
    assert list(pasted.labels) == ["mystery"]
    got, worst = pasted.labels["mystery"], UNLABELLED
    assert (got.reversibility, got.blast_radius, got.absorbed_by, got.detection_latency) == (
        worst.reversibility, worst.blast_radius, worst.absorbed_by, worst.detection_latency
    )


def test_label_stub_with_every_keeps_existing_labels(tmp_path):
    from consequence_gate.proxy import ToolInfo, label_stub

    config = _config(tmp_path)
    stub = label_stub([ToolInfo("read"), ToolInfo("mystery")], config, every=True)
    labels = yaml.safe_load("tools:\n" + stub)["tools"]
    assert set(labels) == {"read", "mystery"}
    assert labels["read"]["reversibility"] == config.labels["read"].reversibility


def test_label_stub_says_so_when_nothing_is_missing(tmp_path):
    from consequence_gate.proxy import ToolInfo, label_stub

    assert label_stub([ToolInfo("read")], _config(tmp_path)) == "# 0 of 1 tools have no label.\n"
