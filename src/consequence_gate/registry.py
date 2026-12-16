"""Tool registration and the `@consequence` decorator.

The registry is the gate's inventory: for every tool the agent might call, it
holds the callable and the consequence metadata that describes what calling it
risks. The metadata is *declared* here (see the `source` field on Consequence);
deriving it from observed behavior instead is a deliberate non-goal.

A tool whose consequences depend on its arguments -- an email to a colleague
versus one to a customer, a SELECT versus a DROP -- can also declare a
*classifier*: a pure function from the call's arguments to a Consequence. That
is still a declaration, written by a human; nothing is inferred. The static
label stays as the worst case, and it is what the gate uses whenever the
classifier declines, raises, or returns something invalid. A classifier that
does not recognise a call therefore fails closed.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Callable

from .consequence import (
    AbsorbedBy,
    BlastRadius,
    Consequence,
    DetectionLatency,
    Reversibility,
    Source,
)

CONSEQUENCE_ATTR = "__consequence__"
CLASSIFIER_ATTR = "__consequence_classifier__"

# (arguments, declared) -> the consequence of *this* call, or None to keep the
# declared one. Must be pure: no I/O, no clock, same answer for the same input.
Classifier = Callable[[dict, Consequence], "Consequence | None"]


def consequence(
    *,
    reversibility: Reversibility,
    blast_radius: BlastRadius,
    absorbed_by: AbsorbedBy,
    detection_latency: DetectionLatency,
    notes: str = "",
    source: Source = "declared",
    classify: Classifier | None = None,
) -> Callable:
    """Decorator that annotates a tool function with its consequence metadata.

    The function is left otherwise untouched — the gate reads the annotation off
    it at registration time. This is half of the two-line public surface:

        @consequence(reversibility="irreversible", blast_radius="external",
                     absorbed_by="customer", detection_latency="immediate")
        def email_customer(to: str, body: str) -> None: ...

    Declare the worst case here. If some calls are milder, pass `classify`, a
    pure function `(arguments, declared) -> Consequence | None` that names the
    consequence of one specific call (see `ToolSpec.consequence_for`).
    """

    meta = Consequence(
        reversibility=reversibility,
        blast_radius=blast_radius,
        absorbed_by=absorbed_by,
        detection_latency=detection_latency,
        notes=notes,
        source=source,
    )

    def decorate(fn: Callable) -> Callable:
        setattr(fn, CONSEQUENCE_ATTR, meta)
        if classify is not None:
            setattr(fn, CLASSIFIER_ATTR, classify)
        return fn

    return decorate


@dataclass(frozen=True)
class ToolSpec:
    name: str
    fn: Callable
    consequence: Consequence
    cost: float = 0.0  # nominal cost per call, used by metrics
    classify: Classifier | None = None

    def consequence_for(self, arguments: dict) -> Consequence:
        """The consequence of one specific call.

        Without a classifier this is the declared label. With one, it is what
        the classifier returns for these arguments, marked `basis="arguments"`.
        If the classifier returns None the declared label stands; if it raises
        or returns something that is not a valid Consequence, the declared label
        is used and marked `basis="fallback"` so the audit trail shows the gate
        could not tell and assumed the worst case.
        """
        declared = self.consequence
        if self.classify is None:
            return declared
        try:
            result = self.classify(dict(arguments), declared)
        except Exception as exc:  # user code; any failure means "cannot tell"
            return replace(
                declared,
                basis="fallback",
                notes=f"the argument classifier raised {type(exc).__name__}",
            )
        if result is None:
            return declared
        if not isinstance(result, Consequence) or not result.is_valid():
            return replace(
                declared,
                basis="fallback",
                notes="the argument classifier returned an invalid classification",
            )
        return replace(result, basis="arguments")


class Registry:
    """Name -> (callable, consequence) for every tool the gate governs."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def register(
        self,
        fn: Callable,
        *,
        consequence: Consequence | None = None,
        name: str | None = None,
        cost: float = 0.0,
        classify: Classifier | None = None,
    ) -> ToolSpec:
        meta = consequence or getattr(fn, CONSEQUENCE_ATTR, None)
        if meta is None:
            raise ValueError(
                f"{getattr(fn, '__name__', fn)!r} has no consequence metadata: "
                f"decorate it with @consequence or pass one to register()."
            )
        spec = ToolSpec(
            name=name or fn.__name__,
            fn=fn,
            consequence=meta,
            cost=cost,
            classify=classify or getattr(fn, CLASSIFIER_ATTR, None),
        )
        self._tools[spec.name] = spec
        return spec

    def get(self, name: str) -> ToolSpec:
        if name not in self._tools:
            raise KeyError(f"tool {name!r} is not registered")
        return self._tools[name]

    def consequence_of(self, name: str) -> Consequence:
        return self.get(name).consequence

    def __contains__(self, name: str) -> bool:
        return name in self._tools

    def names(self) -> list[str]:
        return list(self._tools)
