"""Gate a set of remote tools: the core of the MCP proxy, with no MCP in it.

`GateProxy` stands between a caller and tools that live somewhere else. It is
given the tools' names, a label for each, and one coroutine that forwards a
call upstream. For every call it answers with either the upstream result or a
message saying why the call did not run.

A held call cannot be finished later behind the caller's back, because the
caller has already been told it did not run. So an approval here is a grant for
one exact call (same tool, same arguments): a human approves it out of band,
the caller sends it again, and that second attempt goes through. This is why
the queue has to be persistent and shared (`store.SqliteApprovalQueue`): the
approver is a different process from the proxy.

`mcp_proxy.py` wires this to the MCP SDK; everything decided here is testable
without it.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, get_args

import yaml

from .audit import AuditLog, Decision, SystemClock
from .consequence import (
    AbsorbedBy,
    BlastRadius,
    Consequence,
    DetectionLatency,
    Reversibility,
)
from .gate import Gate
from .policy import Policy
from .store import Held, SqliteApprovalQueue

# A tool the config does not mention gets the worst label there is, so it is
# held for a human. Being listed by the upstream server is not a declaration.
UNLABELLED = Consequence(
    "irreversible", "external", "customer", "unbounded",
    notes="no label for this tool in the gate config",
)

Forward = Callable[[str, dict], Awaitable[Any]]


@dataclass(frozen=True)
class ProxyConfig:
    """Everything the proxy needs, loaded from one YAML file:

        upstream:                       # the MCP server to stand in front of
          command: npx
          args: ["-y", "some-mcp-server"]
        state_dir: .consequence-gate    # approvals.db and audit.jsonl live here
        tools:                          # one consequence label per tool
          read_note: {reversibility: reversible, blast_radius: task,
                      absorbed_by: agent, detection_latency: immediate}
        unlabelled: {...}               # optional label for tools not listed
        linkage: auto                   # optional: auto (default), values or off
        confidence_threshold: 0.85      # optional; same keys as a policy file
        floors: {...}

    `linkage` decides which other calls a rejection re-examines. An MCP call
    carries no linkage keys, so the proxy works them out from the data
    (`linkage.py`): `auto` links calls that share a value or draw on the same
    earlier result, `values` only those that share a value, `off` none.
    """

    upstream: dict
    state_dir: Path
    labels: dict[str, Consequence]
    unlabelled: Consequence
    policy: Policy
    linkage: str | None = "auto"

    @staticmethod
    def from_dict(data: dict, *, base: Path | None = None) -> "ProxyConfig":
        state_dir = Path(data.get("state_dir", ".consequence-gate"))
        if base is not None and not state_dir.is_absolute():
            state_dir = base / state_dir
        labels = {
            name: _label(spec, f"tools.{name}")
            for name, spec in (data.get("tools") or {}).items()
        }
        unlabelled = (
            _label(data["unlabelled"], "unlabelled") if data.get("unlabelled") else UNLABELLED
        )
        linkage = data.get("linkage", "auto")
        if linkage in ("off", "none", False, None):
            linkage = None
        elif linkage not in ("auto", "values"):
            raise ValueError(f"linkage: expected auto, values or off, got {linkage!r}")
        upstream = dict(data.get("upstream") or {})
        if base is not None:
            # Relative paths in the upstream command resolve next to the config
            # file, not wherever the MCP client happened to be started.
            upstream.setdefault("cwd", str(base))
        return ProxyConfig(
            upstream=upstream,
            state_dir=state_dir,
            labels=labels,
            unlabelled=unlabelled,
            policy=Policy.from_dict(data),
            linkage=linkage,
        )

    @staticmethod
    def load(path: str | Path) -> "ProxyConfig":
        path = Path(path).resolve()
        with open(path) as fh:
            return ProxyConfig.from_dict(yaml.safe_load(fh) or {}, base=path.parent)

    @property
    def queue_path(self) -> Path:
        return self.state_dir / "approvals.db"

    @property
    def audit_path(self) -> Path:
        return self.state_dir / "audit.jsonl"


def _label(spec: dict, where: str) -> Consequence:
    try:
        label = Consequence(
            spec["reversibility"],
            spec["blast_radius"],
            spec["absorbed_by"],
            spec["detection_latency"],
            notes=spec.get("notes", ""),
        )
    except (KeyError, TypeError) as exc:
        raise ValueError(
            f"{where}: a label needs reversibility, blast_radius, absorbed_by "
            f"and detection_latency ({exc!r})"
        ) from None
    if not label.is_valid():
        raise ValueError(f"{where}: not a valid consequence label: {spec}")
    return label


@dataclass(frozen=True)
class Reply:
    """The proxy's answer to one call. If `ran`, `result` is whatever the
    upstream returned. Otherwise `message` says why it did not run."""

    ran: bool
    decision: Decision | None = None
    result: Any = None
    message: str = ""


class UpstreamToolError(Exception):
    """The upstream answered, but its answer reports a failure. The answer is
    kept so the caller still receives it; the audit records the call as failed."""

    def __init__(self, result: Any) -> None:
        super().__init__("the upstream tool reported an error")
        self.result = result


@dataclass
class GateProxy:
    config: ProxyConfig
    forward: Forward
    tool_names: list[str]
    trace_id: str = field(default_factory=lambda: f"mcp-{uuid.uuid4().hex[:8]}")
    # Says whether an upstream result reports a failure (MCP: `is_error`).
    # Such a result is still passed back, but audited as `success=False`.
    failed: Callable[[Any], bool] | None = None

    def __post_init__(self) -> None:
        self.config.state_dir.mkdir(parents=True, exist_ok=True)
        self.queue = SqliteApprovalQueue(self.config.queue_path)
        self.gate = Gate(
            policy=self.config.policy,
            audit=AuditLog(self.config.audit_path, resume=True),
            clock=SystemClock(),
            queue=self.queue,
            linkage=self.config.linkage,
        )
        for name in self.tool_names:
            self.gate.register(
                self._forwarder(name),
                name=name,
                consequence=self.config.labels.get(name, self.config.unlabelled),
            )

    def _forwarder(self, name: str):
        async def call_upstream(**arguments):
            result = await self.forward(name, arguments)
            if self.failed is not None and self.failed(result):
                raise UpstreamToolError(result)
            return result

        return call_upstream

    @property
    def unlabelled_tools(self) -> list[str]:
        return [n for n in self.tool_names if n not in self.config.labels]

    async def handle(self, tool: str, arguments: dict) -> Reply:
        if tool not in self.gate.registry:
            return Reply(ran=False, message=f"Unknown tool {tool!r}.")

        self._apply_rejections()

        earlier = self.queue.latest(tool, arguments)
        if earlier is not None:
            if earlier.status == "decided" and earlier.verdict == "approved":
                return self._ran(await self.gate.acommit(earlier.call_id))
            if earlier.status == "pending":
                return Reply(False, earlier.decision, message=_held_message(earlier.decision))
            if (
                earlier.verdict == "rejected"
                and earlier.decision.trace_id == self.trace_id
            ):
                return Reply(False, earlier.decision, message=_rejected_message(earlier))

        outcome = await self.gate.acall(self.trace_id, tool, arguments)
        decision = outcome.decision
        if outcome.executed:
            return self._ran(outcome)
        if decision.outcome == "queued":
            message = _held_message(decision)
            if tool not in self.config.labels:
                message += (
                    " (This tool has no label in the gate config, so it is "
                    "treated as the worst case.)"
                )
            return Reply(False, decision, message=message)
        return Reply(
            False,
            decision,
            message=f"REFUSED by the consequence gate. This call is out of scope "
            f"and will not run. {decision.reason}",
        )

    def _apply_rejections(self) -> None:
        """Pick up rejections a human recorded from another process and run
        them through the gate, so the audit trail and the override loop see
        them. Approvals are acted on when the caller sends the call again."""
        for held in self.queue.decided():
            if held.verdict == "rejected":
                self.gate.reject(held.call_id, held.reason_code or "other", held.note)

    @staticmethod
    def _ran(outcome) -> Reply:
        if isinstance(outcome.error, UpstreamToolError):
            return Reply(True, outcome.decision, result=outcome.error.result)
        if outcome.error is not None:
            return Reply(
                False,
                outcome.decision,
                message=f"The gate allowed this call, but the upstream tool "
                f"failed: {outcome.error}",
            )
        return Reply(True, outcome.decision, result=outcome.value)


def _held_message(decision: Decision) -> str:
    return (
        f"HELD for human approval (id: {decision.call_id}). This call has NOT "
        f"run. {decision.reason} Tell the user it is waiting for approval. "
        f"Once a human has approved it, send exactly the same call again and "
        f"it will run; do not retry before then, and do not try to reach the "
        f"same result another way."
    )


def _rejected_message(held: Held) -> str:
    why = f" ({held.note})" if held.note else ""
    return (
        f"REJECTED by a human as '{held.reason_code or 'other'}'{why} "
        f"(id: {held.call_id}). This call will not run. Do not retry it."
    )


@dataclass(frozen=True)
class ToolInfo:
    """What a server says about one of its tools. `hints` are the server's own
    claims (MCP annotations); they are shown to the person writing labels and
    never used to decide anything."""

    name: str
    description: str = ""
    hints: tuple[str, ...] = ()


def label_stub(tools: list[ToolInfo], config: ProxyConfig, *, every: bool = False) -> str:
    """YAML to paste under `tools:` in the gate config: one entry per tool that
    has no label yet (or per tool, with `every`). Each entry starts at the
    label an unlabelled tool already gets, so pasting it changes nothing until
    a person edits it. The gate never fills labels in by itself."""
    wanted = [t for t in tools if every or t.name not in config.labels]
    missing = sum(1 for t in tools if t.name not in config.labels)
    lines = [f"# {missing} of {len(tools)} tools have no label."]
    if not wanted:
        return lines[0] + "\n"
    lines += [
        "# Paste the entries below under `tools:` in the gate config, then edit each one.",
        "# A new entry starts at the worst case, which is how an unlabelled tool is",
        "# already treated: held for approval on every call.",
        "#",
        "#   reversibility:     " + " | ".join(get_args(Reversibility)),
        "#   blast_radius:      " + " | ".join(get_args(BlastRadius)),
        "#   absorbed_by:       " + " | ".join(get_args(AbsorbedBy)),
        "#   detection_latency: " + " | ".join(get_args(DetectionLatency)),
        "",
    ]
    for tool in wanted:
        label = config.labels.get(tool.name, config.unlabelled)
        about = " ".join(tool.description.split())
        if lines[-1]:
            lines.append("")
        if about:
            lines.append("  # " + (about if len(about) <= 100 else about[:97] + "..."))
        if tool.hints:
            lines.append(
                "  # The server describes it as: " + ", ".join(tool.hints) + ". Check; the gate ignores this."
            )
        lines.append(
            f"  {tool.name}:\n"
            f"    {{reversibility: {label.reversibility}, blast_radius: {label.blast_radius}, "
            f"absorbed_by: {label.absorbed_by}, detection_latency: {label.detection_latency}}}"
        )
    return "\n".join(lines) + "\n"
