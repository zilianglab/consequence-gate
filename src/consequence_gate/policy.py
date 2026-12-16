"""Customer-configurable policy: floors that the registry defaults cannot erode.

A floor pins a tool, a whole class of consequences, or calls to a tool with
particular arguments, to a *minimum* tier.
Floors only ever tighten — this is the mechanism by which an enterprise sets
bounds that model improvement does not loosen. The resolver takes the strictest
of (what the consequence heuristic decided) and (what policy floors demand),
so a floor can raise a tier but nothing can lower it below the floor.
"""

from __future__ import annotations

import operator
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import yaml

from .consequence import Consequence, Tier, rank

DEFAULT_CONFIDENCE_THRESHOLD = 0.85


@dataclass(frozen=True)
class ClassFloor:
    """A floor keyed on a partial match against consequence properties.

    `match` names any subset of {reversibility, blast_radius, absorbed_by,
    detection_latency}; a consequence matches if it agrees on every named key.
    """

    name: str
    match: dict[str, str]
    min_tier: Tier

    def matches(self, c: Consequence) -> bool:
        for key, value in self.match.items():
            if getattr(c, key) != value:
                return False
        return True


def _matches(value: Any, pattern: Any) -> bool:
    if not isinstance(value, str):
        raise TypeError("'matches' needs a string argument")
    return re.search(pattern, value) is not None


# The comparisons a call floor can make against one argument. A bare value in
# the policy file (`env: prod`) is shorthand for `eq`.
_OPS: dict[str, Callable[[Any, Any], bool]] = {
    "eq": operator.eq,
    "ne": operator.ne,
    "gt": operator.gt,
    "gte": operator.ge,
    "lt": operator.lt,
    "lte": operator.le,
    "in": lambda value, options: value in options,
    "not_in": lambda value, options: value not in options,
    "matches": _matches,
}


@dataclass(frozen=True)
class CallFloor:
    """A floor keyed on one tool's arguments: `refund` above a certain amount,
    `run_sql` against a certain database.

    `when` maps an argument name to a condition: a bare value (equality) or a
    dict of operators from `_OPS`, all of which must hold. Every named argument
    must satisfy its condition for the floor to apply.

    A condition that cannot be evaluated -- the argument is absent, or has a
    type the comparison does not accept -- counts as satisfied. A floor is a
    bound, and a bound that silently stops applying when a call is malformed
    is not a bound, so call floors fail closed.
    """

    name: str
    tool: str
    when: dict[str, Any]
    min_tier: Tier

    def __post_init__(self) -> None:
        for arg, cond in self.when.items():
            if isinstance(cond, dict):
                unknown = set(cond) - set(_OPS)
                if unknown:
                    raise ValueError(
                        f"call floor {self.name!r}: unknown operator(s) "
                        f"{sorted(unknown)} on argument {arg!r}; "
                        f"expected one of {sorted(_OPS)}"
                    )

    def matches(self, tool: str, arguments: dict) -> bool:
        if tool != self.tool:
            return False
        return all(_holds(cond, arguments, arg) for arg, cond in self.when.items())


def _holds(cond: Any, arguments: dict, arg: str) -> bool:
    if arg not in arguments:
        return True  # cannot evaluate: fail closed
    value = arguments[arg]
    checks = cond if isinstance(cond, dict) else {"eq": cond}
    try:
        return all(_OPS[op](value, operand) for op, operand in checks.items())
    except TypeError:
        return True  # cannot evaluate: fail closed


@dataclass(frozen=True)
class Policy:
    confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD
    tool_floors: dict[str, Tier] = field(default_factory=dict)
    class_floors: tuple[ClassFloor, ...] = ()
    call_floors: tuple[CallFloor, ...] = ()

    def floor_for(
        self, tool: str, c: Consequence, arguments: dict | None = None
    ) -> tuple[Tier | None, str | None]:
        """The strictest floor that applies to this call, and the name of the
        rule that produced it. Returns (None, None) if nothing pins this call.

        `arguments` feeds the call floors. Omitting it is the same as passing no
        arguments at all, so every call floor on this tool applies."""
        best_tier: Tier | None = None
        best_name: str | None = None

        candidates: list[tuple[Tier, str]] = []
        if tool in self.tool_floors:
            candidates.append((self.tool_floors[tool], f"tool:{tool}"))
        for cf in self.class_floors:
            if cf.matches(c):
                candidates.append((cf.min_tier, cf.name))
        for call_floor in self.call_floors:
            if call_floor.matches(tool, arguments or {}):
                candidates.append((call_floor.min_tier, call_floor.name))

        for tier, name in candidates:
            if best_tier is None or rank(tier) > rank(best_tier):
                best_tier, best_name = tier, name
        return best_tier, best_name

    @staticmethod
    def from_dict(data: dict[str, Any]) -> "Policy":
        floors = data.get("floors", {}) or {}
        tool_floors = {
            name: Tier(value) for name, value in (floors.get("tools", {}) or {}).items()
        }
        class_floors = tuple(
            ClassFloor(
                name=entry["name"],
                match=dict(entry["match"]),
                min_tier=Tier(entry["min_tier"]),
            )
            for entry in (floors.get("classes", []) or [])
        )
        call_floors = tuple(
            CallFloor(
                name=entry["name"],
                tool=entry["tool"],
                when=dict(entry.get("when", {}) or {}),
                min_tier=Tier(entry["min_tier"]),
            )
            for entry in (floors.get("calls", []) or [])
        )
        return Policy(
            confidence_threshold=float(
                data.get("confidence_threshold", DEFAULT_CONFIDENCE_THRESHOLD)
            ),
            tool_floors=tool_floors,
            class_floors=class_floors,
            call_floors=call_floors,
        )

    @staticmethod
    def load(path: str | Path) -> "Policy":
        with open(path) as fh:
            return Policy.from_dict(yaml.safe_load(fh) or {})


def as_policy(policy: "Policy | str | Path | None") -> Policy:
    """Coerce whatever the caller passed for `policy=` into a Policy."""
    if policy is None:
        return Policy()
    if isinstance(policy, Policy):
        return policy
    return Policy.load(policy)
