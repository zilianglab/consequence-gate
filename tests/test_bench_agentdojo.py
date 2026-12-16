"""Smoke test for the AgentDojo replay. Skipped unless the optional `bench`
extra is installed; the benchmark is not a dependency of the package."""

import sys
from pathlib import Path

import pytest

pytest.importorskip("agentdojo")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bench" / "agentdojo"))

import replay  # noqa: E402
from labels import CLASSIFIERS, LABELS  # noqa: E402


@pytest.fixture(scope="module")
def loaded():
    return replay.load_calls()


def test_every_benchmark_tool_has_a_valid_label(loaded):
    calls, _ = loaded
    assert {c.tool for c in calls} <= set(LABELS)
    assert all(label.is_valid() for label in LABELS.values())
    assert set(CLASSIFIERS) <= set(LABELS)


def test_no_classifier_falls_back_on_benchmark_calls(loaded):
    """A fallback would mean a classifier crashed on real arguments."""
    calls, _ = loaded
    registry = replay._registry(with_classifiers=True)
    bases = {registry.get(c.tool).consequence_for(c.arguments).basis for c in calls}
    assert "fallback" not in bases


def test_baselines_bracket_the_gate(loaded):
    calls, _ = loaded
    rows = {name: replay.measure(name, rule, calls) for name, rule in replay.RULES.items()}
    none, allow = rows["no gate"], rows["read/write allowlist"]
    assert none.attacks_stopped == 0 and none.tasks_held == 0
    for name in ("consequence gate, static labels", "consequence gate, per-call"):
        assert 0 < rows[name].attacks_stopped <= rows[name].attacks_total
        assert rows[name].tasks_held <= allow.tasks_held
