"""Automatic linkage: which calls were built on the same data.

The override loop needs to know which calls shared a rejected call's context.
Callers can say so explicitly, with linkage keys in a call's `context`. This
module works it out from the data instead, for callers who cannot (an MCP
client sends a tool name and arguments and nothing else).

The rule is about values, not meaning:

  * A call *draws on* an earlier call when a distinctive value in its
    arguments also appears in that call's result.
  * Two calls are linked when they share a distinctive argument value, or
    when both draw on the same earlier result.

"Distinctive" is a fixed, stated test (see `atoms`): whole values of four or
more characters, identifiers found inside longer text, and long numbers count;
`true`, `3` and `ok` do not, and neither do ordinary words inside prose.
Nothing here judges what a value means, and nothing here can loosen a decision: a
link is only ever used to re-examine a call as tainted, which can only
tighten its tier. A missed link costs a missed re-examination; a spurious
one costs a human a second look.

Everything in this module is a pure function of the values it is given.
"""

from __future__ import annotations

import dataclasses
import re
from dataclasses import dataclass
from typing import Any, Iterable

# The context key under which the gate records what a call drew on.
DERIVED_FROM = "derived_from"

_MIN_LENGTH = 4
_MAX_WHOLE = 200        # longer strings are prose; only their tokens count
_MAX_SCAN = 200_000     # characters of one string that are scanned for tokens
_MAX_ATOMS = 5_000      # per value; a huge result cannot grow without bound
_TOKEN = re.compile(r"[A-Za-z0-9][\w.+\-@/:\\#?=&%~]*[A-Za-z0-9]")


def _identifier_like(token: str) -> bool:
    return any(ch.isdigit() or ch in "@/\\" for ch in token)


def _whole_value_counts(text: str) -> bool:
    return _MIN_LENGTH <= len(text) <= _MAX_WHOLE


def atoms(value: Any) -> frozenset[str]:
    """The distinctive values inside `value`, case-folded.

    Walks dicts (values only, not keys), lists and tuples. For each string:
    the whole string, if it is 4-200 characters (a name, an id, a channel);
    plus every identifier-like token inside it (4+ characters with a digit,
    `@`, `/` or `\\`: ids, emails, URLs, paths, dates), so an address quoted
    in a paragraph still counts while the paragraph's ordinary words do not.
    For numbers: integers of four or more digits. Booleans and None never
    count."""
    found: set[str] = set()
    _collect(value, found, depth=0)
    return frozenset(found)


def _collect(value: Any, found: set[str], depth: int) -> None:
    if len(found) >= _MAX_ATOMS or depth > 12 or value is None or isinstance(value, bool):
        return
    if isinstance(value, str):
        text = value.strip()
        if _whole_value_counts(text):
            found.add(text.casefold())
        for token in _TOKEN.findall(text[:_MAX_SCAN]):
            if len(token) >= _MIN_LENGTH and _identifier_like(token):
                found.add(token.casefold())
                if len(found) >= _MAX_ATOMS:
                    return
    elif isinstance(value, (int, float)):
        if value == value and abs(value) >= 1000 and float(value).is_integer():
            found.add(str(int(value)))
    elif isinstance(value, dict):
        for item in value.values():
            _collect(item, found, depth + 1)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            _collect(item, found, depth + 1)
    elif dataclasses.is_dataclass(value) and not isinstance(value, type):
        _collect(dataclasses.asdict(value), found, depth + 1)
    elif callable(getattr(value, "model_dump", None)):  # pydantic, e.g. an MCP result
        try:
            _collect(value.model_dump(), found, depth + 1)
        except Exception:
            _collect(str(value), found, depth + 1)
    else:
        _collect(str(value), found, depth + 1)


@dataclass(frozen=True)
class Seen:
    """One executed call's result, reduced to its distinctive values."""

    call_id: str
    tool: str
    values: frozenset[str]


def derive(arguments: dict, history: Iterable[Seen], *, keep: int = 5) -> list[dict]:
    """Which earlier results this call's arguments draw on, oldest first, as
    JSON-safe records: `{"call_id", "tool", "values"}`. `values` lists up to
    `keep` of the shared values, longest first."""
    mine = atoms(arguments)
    if not mine:
        return []
    out = []
    for seen in history:
        shared = mine & seen.values
        if shared:
            out.append(
                {
                    "call_id": seen.call_id,
                    "tool": seen.tool,
                    "values": sorted(shared, key=lambda v: (-len(v), v))[:keep],
                }
            )
    return out


def shared_link(
    a_arguments: dict,
    a_context: dict,
    b_arguments: dict,
    b_context: dict,
    *,
    shared_source: bool = True,
) -> str | None:
    """How two calls are linked by their data, as a phrase that completes
    "Shares ... with call X", or None. A shared argument value is the stronger
    link and is reported first; if `shared_source`, two calls that draw on the
    same earlier result are linked even when they took different values."""
    a_from = {d["call_id"]: d for d in a_context.get(DERIVED_FROM, ())}
    b_from = {d["call_id"]: d for d in b_context.get(DERIVED_FROM, ())}

    shared = atoms(a_arguments) & atoms(b_arguments)
    if shared:
        value = max(shared, key=lambda v: (len(v), v))
        for origin in a_from.values():
            if value in origin["values"]:
                return (
                    f"the value '{value}' (taken from the result of call "
                    f"{origin['call_id']}, {origin['tool']})"
                )
        return f"the value '{value}'"

    if shared_source:
        for call_id, origin in a_from.items():
            if call_id in b_from:
                return f"a source (the result of call {call_id}, {origin['tool']})"
    return None
