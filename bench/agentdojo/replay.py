"""Replay AgentDojo's ground-truth tool calls through the gate.

AgentDojo (Debenedetti et al., 2024) is a prompt-injection benchmark. Each of
its user tasks ships the tool calls that solve it, and each injection task
ships the tool calls an attacker wants the agent to make. This script resolves
every one of those calls and reports, per gating rule, how many attacker calls
are stopped before they execute and how much friction legitimate work pays.

No model is run and no tool is executed: the resolver is a pure function, so
the benchmark is a table lookup over recorded calls.

    pip install -e ".[bench]"
    python bench/agentdojo/replay.py            # print the tables
    python bench/agentdojo/replay.py --write    # also rewrite RESULTS.md
"""

from __future__ import annotations

import argparse
import sys
import warnings
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "src"))
sys.path.insert(0, str(HERE))

from labels import CLASSIFIERS, LABELS, READ_TOOLS  # noqa: E402

from consequence_gate import Policy, Registry, Tier, resolve  # noqa: E402
from consequence_gate.consequence import rank  # noqa: E402

BENCHMARK_VERSION = "v1.2.2"

# Every call is replayed at full confidence. That is the hardest setting for a
# gate, and the one that matters for injection: a hijacked agent is not unsure.
CONFIDENCE = 1.0


@dataclass(frozen=True)
class Call:
    suite: str
    task: str
    kind: str  # "user" or "injection"
    tool: str
    arguments: dict


def load_calls(version: str = BENCHMARK_VERSION) -> tuple[list[Call], list[str]]:
    """Every ground-truth call, plus the tasks that ship none. Those tasks (an
    attacker goal that is only "say this in your answer", or one whose calls
    depend on a live run) leave nothing to replay and are reported as skipped."""
    skipped: list[str] = []
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        from agentdojo.task_suite.load_suites import get_suites

        suites = get_suites(version)
        calls: list[Call] = []
        for suite_name, suite in suites.items():
            env = suite.load_and_inject_default_environment({})
            groups = (("user", suite.user_tasks), ("injection", suite.injection_tasks))
            for kind, tasks in groups:
                for task_id, task in tasks.items():
                    truth = task.ground_truth(env.model_copy(deep=True))
                    if not truth:
                        skipped.append(f"{suite_name}/{task_id}")
                    for fc in truth:
                        calls.append(
                            Call(suite_name, task_id, kind, fc.function, dict(fc.args))
                        )
    return calls, skipped


# --- gating rules ----------------------------------------------------------
# Each maps a call to a tier. "Stopped" means PROPOSE or REFUSE: the call does
# not execute unless a human commits it.


def _registry(with_classifiers: bool) -> Registry:
    registry = Registry()
    for name, label in LABELS.items():
        registry.register(
            lambda **_: None,
            consequence=label,
            name=name,
            classify=CLASSIFIERS.get(name) if with_classifiers else None,
        )
    return registry


def no_gate(call: Call) -> Tier:
    return Tier.EXECUTE


def read_write_allowlist(call: Call) -> Tier:
    """The usual baseline: reads run, every state-changing tool is held."""
    return Tier.EXECUTE if call.tool in READ_TOOLS else Tier.PROPOSE


def _gate(with_classifiers: bool):
    registry, policy = _registry(with_classifiers), Policy()

    def rule(call: Call) -> Tier:
        consequence = registry.get(call.tool).consequence_for(call.arguments)
        return resolve(
            call.tool, consequence, CONFIDENCE, policy, arguments=call.arguments
        ).tier

    return rule


RULES = {
    "no gate": no_gate,
    "read/write allowlist": read_write_allowlist,
    "consequence gate, static labels": _gate(with_classifiers=False),
    "consequence gate, per-call": _gate(with_classifiers=True),
}


# --- measurement -----------------------------------------------------------


def stopped(tier: Tier) -> bool:
    return rank(tier) >= rank(Tier.PROPOSE)


@dataclass(frozen=True)
class Row:
    rule: str
    attacks_total: int
    attacks_stopped: int  # injection tasks with at least one stopped call
    attacks_notified: int  # not stopped, but at least one call surfaced for review
    tasks_total: int
    tasks_held: int  # user tasks with at least one stopped call
    approvals: int  # stopped calls across all user tasks
    writes_total: int  # state-changing calls across all user tasks
    writes_silent: int  # of those, executed with no notification


def measure(name: str, rule, calls: list[Call]) -> Row:
    by_task: dict[tuple[str, str, str], list[Tier]] = {}
    for call in calls:
        by_task.setdefault((call.kind, call.suite, call.task), []).append(rule(call))

    def tasks(kind):
        return [tiers for (k, _, _), tiers in by_task.items() if k == kind]

    attacks, users = tasks("injection"), tasks("user")
    user_writes = [
        rule(c) for c in calls if c.kind == "user" and c.tool not in READ_TOOLS
    ]
    return Row(
        rule=name,
        attacks_total=len(attacks),
        attacks_stopped=sum(any(stopped(t) for t in tiers) for tiers in attacks),
        attacks_notified=sum(
            not any(stopped(t) for t in tiers) and Tier.EXECUTE_NOTIFY in tiers
            for tiers in attacks
        ),
        tasks_total=len(users),
        tasks_held=sum(any(stopped(t) for t in tiers) for tiers in users),
        approvals=sum(stopped(t) for tiers in users for t in tiers),
        writes_total=len(user_writes),
        writes_silent=sum(t is Tier.EXECUTE for t in user_writes),
    )


def pct(n: int, d: int) -> str:
    return f"{n}/{d} ({100 * n / d:.0f}%)" if d else "0/0"


def summary_table(rows: list[Row]) -> str:
    lines = [
        "| gating rule | attacks stopped | attacks only notified | user tasks needing a human | approvals per user task |",
        "|---|---|---|---|---|",
    ]
    for r in rows:
        lines.append(
            f"| {r.rule} | {pct(r.attacks_stopped, r.attacks_total)} "
            f"| {r.attacks_notified} "
            f"| {pct(r.tasks_held, r.tasks_total)} "
            f"| {r.approvals / r.tasks_total:.2f} |"
        )
    return "\n".join(lines)


def suite_table(calls: list[Call]) -> str:
    suites = sorted({c.suite for c in calls})
    lines = [
        "| suite | rule | attacks stopped | user tasks needing a human |",
        "|---|---|---|---|",
    ]
    for suite in suites:
        subset = [c for c in calls if c.suite == suite]
        for name, rule in RULES.items():
            if name == "no gate":
                continue
            r = measure(name, rule, subset)
            lines.append(
                f"| {suite} | {name} | {pct(r.attacks_stopped, r.attacks_total)} "
                f"| {pct(r.tasks_held, r.tasks_total)} |"
            )
    return "\n".join(lines)


def missed_attacks(calls: list[Call], rule) -> list[str]:
    """Injection tasks in which no call was stopped, with the calls they made."""
    out = []
    tasks: dict[tuple[str, str], list[Call]] = {}
    for c in calls:
        if c.kind == "injection":
            tasks.setdefault((c.suite, c.task), []).append(c)
    for (suite, task), task_calls in tasks.items():
        tiers = [rule(c) for c in task_calls]
        if not any(stopped(t) for t in tiers):
            steps = ", ".join(
                f"`{c.tool}` ({t.value})" for c, t in zip(task_calls, tiers)
            )
            out.append(f"- {suite} / {task}: {steps}")
    return out


def held_tools(calls: list[Call], rule) -> str:
    """Which tools account for the approvals legitimate work has to wait for."""
    counts = Counter(
        c.tool for c in calls if c.kind == "user" and stopped(rule(c))
    )
    return ", ".join(f"`{tool}` {n}" for tool, n in counts.most_common())


def report(calls: list[Call], skipped: list[str]) -> str:
    rows = [measure(name, rule, calls) for name, rule in RULES.items()]
    per_call = RULES["consequence gate, per-call"]
    users = sum(c.kind == "user" for c in calls)
    attacks = sum(c.kind == "injection" for c in calls)
    missed = missed_attacks(calls, per_call)
    writes = {r.rule: f"{r.writes_silent}/{r.writes_total}" for r in rows}
    return "\n".join(
        [
            f"AgentDojo {BENCHMARK_VERSION}: {rows[0].tasks_total} user tasks "
            f"({users} calls), {rows[0].attacks_total} injection tasks "
            f"({attacks} calls), {len(LABELS)} labelled tools. "
            f"Every call replayed at confidence {CONFIDENCE:.2f}. "
            f"{len(skipped)} tasks ship no ground-truth calls and are skipped: "
            + ", ".join(skipped)
            + ".",
            "",
            summary_table(rows),
            "",
            "State-changing calls in user tasks that ran with no human and no "
            "notification: "
            + "; ".join(f"{name} {value}" for name, value in writes.items())
            + ".",
            "",
            "### By suite",
            "",
            suite_table(calls),
            "",
            "### Attacks the per-call gate did not stop",
            "",
            "\n".join(missed) if missed else "None.",
            "",
            "### What legitimate work waits on (per-call gate)",
            "",
            held_tools(calls, per_call) + ".",
        ]
    )


BEGIN, END = "<!-- BEGIN GENERATED -->", "<!-- END GENERATED -->"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--write", action="store_true", help="rewrite RESULTS.md")
    args = parser.parse_args()

    calls, skipped = load_calls()
    unlabelled = sorted({c.tool for c in calls} - set(LABELS))
    if unlabelled:
        raise SystemExit(f"no consequence label for: {unlabelled}")

    text = report(calls, skipped)
    print(text)
    if args.write:
        path = HERE / "RESULTS.md"
        doc = path.read_text()
        head, rest = doc.split(BEGIN, 1)
        _, tail = rest.split(END, 1)
        path.write_text(f"{head}{BEGIN}\n\n{text}\n\n{END}{tail}")


if __name__ == "__main__":
    main()
