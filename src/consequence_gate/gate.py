"""The public wrapper. A Gate sits between an agent loop and its tools.

The agent proposes a call (tool name, arguments, its own confidence). The gate
resolves it to a tier and then acts: execute and log, execute and notify, hold
for a human to commit, or refuse. Nothing about how the agent *chose* the call
is the gate's concern -- only what happens once it has chosen.
"""

from __future__ import annotations

import inspect
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .audit import AuditLog, Decision, StepClock
from .consequence import Tier
from .linkage import DERIVED_FROM, Seen, atoms, derive
from .override import OverrideHandler, REASON_CODES
from .policy import Policy, as_policy
from .registry import Registry, ToolSpec
from .resolver import Resolution, resolve


@dataclass(frozen=True)
class ProposedCall:
    """What the agent hands the gate. `context` carries linkage keys -- the
    target entity, the source record, the retrieved context this call was built
    from -- so the override loop can find calls that shared a rejected call's
    context. Populating it is optional but it is what makes re-examination work."""

    tool: str
    arguments: dict
    confidence: float | None
    trace_id: str
    call_id: str
    context: dict = field(default_factory=dict)


@dataclass(frozen=True)
class CallResult:
    """What `Gate.call` hands back: the decision, plus what the tool returned
    if it ran. `error` is the exception the tool raised, if any; the gate
    records the failure and returns it here rather than raising it."""

    decision: Decision
    value: Any = None
    error: Exception | None = None

    @property
    def executed(self) -> bool:
        return self.decision.outcome == "executed"


@dataclass(frozen=True)
class _Resolved:
    spec: ToolSpec
    call_id: str
    context: dict
    consequence: Any
    res: Resolution
    gate_overhead_ms: float

    @property
    def runs(self) -> bool:
        return self.res.tier in (Tier.EXECUTE, Tier.EXECUTE_NOTIFY)


class ApprovalQueue:
    """Holds calls resolved to PROPOSE until a human commits or rejects them.

    This one lives in memory. `store.SqliteApprovalQueue` has the same four
    methods and survives a restart; pass either to `Gate(queue=...)`.

    A CLI prompt is one decider; a scripted dict of decisions is another (used
    by the demos so they run end-to-end and print a stable transcript). No web
    UI -- that is deliberately out of scope."""

    def __init__(self) -> None:
        self._pending: dict[str, Decision] = {}

    def enqueue(self, decision: Decision) -> None:
        self._pending[decision.call_id] = decision

    def pending(self) -> list[Decision]:
        return list(self._pending.values())

    def pop(self, call_id: str) -> Decision:
        return self._pending.pop(call_id)

    def __contains__(self, call_id: str) -> bool:
        return call_id in self._pending


class Gate:
    def __init__(
        self,
        *,
        registry: Registry | None = None,
        policy: Policy | str | None = None,
        audit: AuditLog | None = None,
        clock=None,
        confidence_penalty: float = 0.35,
        queue=None,
        linkage: str | None = None,
    ) -> None:
        self.registry = registry if registry is not None else Registry()
        self.policy = as_policy(policy)
        self.audit = audit if audit is not None else AuditLog()
        self.clock = clock if clock is not None else StepClock()
        self.queue = queue if queue is not None else ApprovalQueue()
        self.override = OverrideHandler(
            audit=self.audit,
            policy=self.policy,
            registry=self.registry,
            clock=self.clock,
            requeue=self._requeue,
            confidence_penalty=confidence_penalty,
            linkage=linkage,
        )
        self.linkage = linkage
        self._counters: dict[str, int] = {}
        # Per trace: the results of executed calls (reduced to their
        # distinctive values, kept only with automatic linkage), and the calls
        # a human has rejected, so later calls can be checked against both.
        self._history: dict[str, list[Seen]] = {}
        self._rejections: dict[str, list[tuple[str, str, dict, dict]]] = {}

    # --- registration ------------------------------------------------------

    def register(self, fn: Callable, *, cost: float = 0.0, **kw):
        return self.registry.register(fn, cost=cost, **kw)

    # --- the main entry point ---------------------------------------------

    def submit(
        self,
        trace_id: str,
        tool: str,
        arguments: dict,
        confidence: float | None = None,
        *,
        context: dict | None = None,
        call_id: str | None = None,
    ) -> Decision:
        """Resolve a proposed call and act on it. Returns the decision only; use
        `call` when the caller also needs what the tool returned."""
        return self.call(
            trace_id, tool, arguments, confidence, context=context, call_id=call_id
        ).decision

    def call(
        self,
        trace_id: str,
        tool: str,
        arguments: dict,
        confidence: float | None = None,
        *,
        context: dict | None = None,
        call_id: str | None = None,
    ) -> CallResult:
        """Like `submit`, and also returns the tool's return value (or the
        exception it raised) when the call was allowed to execute."""
        r = self._resolve(trace_id, tool, arguments, confidence, context, call_id)
        if inspect.iscoroutinefunction(r.spec.fn):
            raise TypeError(f"tool {tool!r} is async; use `await gate.acall(...)`")
        value, error, tool_ms = None, None, None
        if r.runs:
            t1 = time.perf_counter()
            try:
                value = r.spec.fn(**arguments)
            except Exception as exc:
                error = exc
            tool_ms = (time.perf_counter() - t1) * 1000.0
        return self._finish(r, trace_id, tool, arguments, confidence, value, error, tool_ms)

    async def acall(
        self,
        trace_id: str,
        tool: str,
        arguments: dict,
        confidence: float | None = None,
        *,
        context: dict | None = None,
        call_id: str | None = None,
    ) -> CallResult:
        """`call` for an event loop: the tool may be a coroutine function. The
        resolution itself is still synchronous and pure."""
        r = self._resolve(trace_id, tool, arguments, confidence, context, call_id)
        value, error, tool_ms = None, None, None
        if r.runs:
            t1 = time.perf_counter()
            try:
                value = r.spec.fn(**arguments)
                if inspect.isawaitable(value):
                    value = await value
            except Exception as exc:
                error = exc
            tool_ms = (time.perf_counter() - t1) * 1000.0
        return self._finish(r, trace_id, tool, arguments, confidence, value, error, tool_ms)

    def _resolve(self, trace_id, tool, arguments, confidence, context, call_id) -> _Resolved:
        spec = self.registry.get(tool)
        call_id = call_id or self._next_call_id(trace_id)
        context = dict(context or {})

        t0 = time.perf_counter()
        consequence = spec.consequence_for(arguments)
        if self.linkage is not None and DERIVED_FROM not in context:
            derived = derive(arguments, self._history.get(trace_id, ()))
            if derived:
                context[DERIVED_FROM] = derived
        if "tainted_by" not in context:
            # A rejection is evidence about context for the calls that come
            # after it too, not only for those already in the trace.
            for rej_id, code, rej_args, rej_ctx in reversed(self._rejections.get(trace_id, [])):
                link = self.override.link(rej_args, rej_ctx, arguments, context, consequence)
                if link is not None:
                    context["tainted_by"] = {
                        "call_id": rej_id,
                        "reason_code": code,
                        "shared": link,
                    }
                    break
        res = resolve(
            tool, consequence, confidence, self.policy, context, arguments=arguments
        )
        gate_overhead_ms = (time.perf_counter() - t0) * 1000.0
        return _Resolved(spec, call_id, context, consequence, res, gate_overhead_ms)

    def _finish(
        self, r: _Resolved, trace_id, tool, arguments, confidence, value, error, tool_ms
    ) -> CallResult:
        if r.runs:
            outcome, success = "executed", error is None
        elif r.res.tier is Tier.PROPOSE:
            outcome, success = "queued", None
        else:  # REFUSE
            outcome, success = "refused", None

        decision = Decision(
            trace_id=trace_id,
            call_id=r.call_id,
            tool=tool,
            arguments=arguments,
            confidence=confidence,
            consequence=r.consequence,
            tier=r.res.tier,
            reason=r.res.reason,
            policy_applied=r.res.policy_applied,
            timestamp=self.clock.now(),
            outcome=outcome,
        )
        self.audit.record(
            decision,
            context=r.context,
            cost=r.spec.cost,
            gate_overhead_ms=r.gate_overhead_ms,
            tool_ms=tool_ms,
            success=success,
        )
        if outcome == "queued":
            self.queue.enqueue(decision)
        elif outcome == "executed" and error is None:
            self._remember(trace_id, r.call_id, tool, value)
        return CallResult(decision=decision, value=value, error=error)

    def _remember(self, trace_id: str, call_id: str, tool: str, value) -> None:
        if self.linkage is None:
            return
        values = atoms(value)
        if values:
            history = self._history.setdefault(trace_id, [])
            history.append(Seen(call_id, tool, values))
            del history[:-_HISTORY]

    def run(self, calls) -> list[Decision]:
        """Drive an iterable of ProposedCall through the gate in order."""
        out = []
        for call in calls:
            out.append(
                self.submit(
                    call.trace_id,
                    call.tool,
                    call.arguments,
                    call.confidence,
                    context=call.context,
                    call_id=call.call_id,
                )
            )
        return out

    # --- human decisions on the queue -------------------------------------

    def pending(self) -> list[Decision]:
        return self.queue.pending()

    def approve(self, call_id: str) -> Decision:
        """A human commits a queued call: execute it and log the commit."""
        return self.commit(call_id).decision

    def commit(self, call_id: str) -> CallResult:
        """`approve`, also returning what the tool returned or raised."""
        queued = self.queue.pop(call_id)
        spec = self.registry.get(queued.tool)
        if inspect.iscoroutinefunction(spec.fn):
            self.queue.enqueue(queued)
            raise TypeError(f"tool {queued.tool!r} is async; use `await gate.acommit(...)`")
        value, error = None, None
        t1 = time.perf_counter()
        try:
            value = spec.fn(**queued.arguments)
        except Exception as exc:
            error = exc
        tool_ms = (time.perf_counter() - t1) * 1000.0
        return self._committed(queued, spec, value, error, tool_ms)

    async def acommit(self, call_id: str) -> CallResult:
        """`commit` for an event loop: the tool may be a coroutine function."""
        queued = self.queue.pop(call_id)
        spec = self.registry.get(queued.tool)
        value, error = None, None
        t1 = time.perf_counter()
        try:
            value = spec.fn(**queued.arguments)
            if inspect.isawaitable(value):
                value = await value
        except Exception as exc:
            error = exc
        tool_ms = (time.perf_counter() - t1) * 1000.0
        return self._committed(queued, spec, value, error, tool_ms)

    def _committed(self, queued: Decision, spec: ToolSpec, value, error, tool_ms) -> CallResult:
        committed = _replace(
            queued,
            call_id=f"{queued.call_id}:approved",
            reason="Human committed the queued call. " + queued.reason,
            timestamp=self.clock.now(),
            outcome="executed",
        )
        self.audit.record(
            committed, cost=spec.cost, tool_ms=tool_ms, success=error is None
        )
        if error is None:
            self._remember(queued.trace_id, queued.call_id, queued.tool, value)
        return CallResult(decision=committed, value=value, error=error)

    def reject(self, call_id: str, reason_code: str, note: str = "") -> list[Decision]:
        """A human rejects a queued call. Records the rejection, then re-examines
        every downstream call that shared the rejected call's context."""
        if reason_code not in REASON_CODES:
            raise ValueError(
                f"reason_code must be one of {sorted(REASON_CODES)}, got {reason_code!r}"
            )
        queued = self.queue.pop(call_id)
        rejected = _replace(
            queued,
            reason=f"Human rejected as '{reason_code}'"
            + (f": {note}" if note else "")
            + ". " + queued.reason,
            timestamp=self.clock.now(),
            outcome="overridden",
        )
        entry = self.audit.record(rejected, context=_ctx_of(self.audit, call_id))
        self._rejections.setdefault(queued.trace_id, []).append(
            (queued.call_id, reason_code, queued.arguments, entry.context)
        )
        return self.override.reexamine(entry, reason_code=reason_code, note=note)

    # --- internals ---------------------------------------------------------

    def _requeue(self, decision: Decision) -> None:
        if decision.outcome == "queued":
            self.queue.enqueue(decision)

    def _next_call_id(self, trace_id: str) -> str:
        n = self._counters.get(trace_id, 0)
        self._counters[trace_id] = n + 1
        return f"{trace_id}:c{n}"


# Results remembered per trace for automatic linkage; older ones are dropped.
_HISTORY = 500


def _replace(decision: Decision, **changes) -> Decision:
    from dataclasses import replace

    return replace(decision, **changes)


def _ctx_of(audit: AuditLog, call_id: str) -> dict:
    for entry in reversed(audit.all()):
        if entry.decision.call_id == call_id:
            return entry.context
    return {}


def gate(
    agent=None,
    *,
    policy: Policy | str | None = None,
    registry: Registry | None = None,
    audit: AuditLog | None = None,
    clock=None,
    confidence_penalty: float = 0.35,
    queue=None,
    linkage: str | None = None,
) -> Gate:
    """Wrap an existing agent loop in a gate.

        g = gate(policy="policy.yaml")
        g.register(email_customer)
        g.submit("trace-1", "email_customer", {...}, confidence=0.91)

    If `agent` is an iterable of ProposedCall it is driven immediately; the Gate
    is still returned so you can inspect the audit log and the queue.
    """
    g = Gate(
        registry=registry,
        policy=policy,
        audit=audit,
        clock=clock,
        confidence_penalty=confidence_penalty,
        queue=queue,
        linkage=linkage,
    )
    if agent is not None:
        g.run(agent)
    return g
