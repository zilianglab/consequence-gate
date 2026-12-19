# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Consequence Gate is a governance layer between an agent loop and its tools. It decides whether a proposed tool call may execute, based on the call's declared **consequences** (not the model's confidence). The README is treated as the primary deliverable and states the argument in full; read it before making design changes.

## Commands

Requires Python 3.11+ (`StrEnum`, PEP 604 unions).

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"        # editable install + pytest

pytest                          # full suite (116 tests; 8 more need the bench/mcp extras)
pytest tests/test_resolver.py   # the resolver is the core; run this after any resolver change
pytest -k override              # a single area
pytest tests/test_resolver.py::test_high_confidence_never_loosens_across_the_matrix  # one test

python examples/itsm/demo.py    # all three scenarios + computed metrics
python examples/itsm/run_clean.py | run_blocked.py | run_override.py  # individual runs
python examples/per_call/demo.py  # argument-dependent consequences (classifiers + call floors)
python examples/linkage/demo.py   # the override loop with automatic linkage (no declared keys)

pip install -e ".[bench]"                       # optional: AgentDojo, for the replay only
python bench/agentdojo/replay.py [--write]     # replay benchmark calls; --write regenerates RESULTS.md

pip install -e ".[mcp]"                         # optional: MCP SDK, for the proxy only
consequence-gate mcp --config examples/mcp/gate.yaml         # run the MCP proxy over stdio
consequence-gate labels --config examples/mcp/gate.yaml           # label entries for unlabelled tools
consequence-gate approvals list --config examples/mcp/gate.yaml
```

There is no build step or linter config. CI (`.github/workflows/tests.yml`) runs pytest on 3.11-3.13. `pyproject.toml` sets `pythonpath = ["src"]` for pytest, so tests run against `src/` without an install; the example scripts additionally insert `src/` onto `sys.path` so they run without installing.

## Architecture

Data flows: **registry → policy → resolver → decision → (execute | queue | refuse) → audit**, with the **override handler** feeding rejections back into a re-examination of the trace. Five ideas carry the whole design:

1. **The resolver is a pure function** (`resolver.py`): `resolve(tool, consequence, confidence, policy, context) -> Resolution(tier, reason, policy_applied)`. No I/O, no clock, no agent. This is what makes every decision testable and replayable. Keep it pure — anything stateful belongs in `gate.py` or `audit.py`.

2. **Resolution order is fixed and load-bearing** (`resolver.py`): (1) base severity from the `SEVERITY` table, (2) auto-modifiers each tighten one tier, (3) taint from a sibling rejection floors to `PROPOSE`, (4) policy floor takes the strictest. The severity table lives in exactly one place (`resolver.SEVERITY`) — change the table, not scattered conditionals.

3. **The central invariant: confidence tightens, never loosens.** Confidence appears in the resolver only as a below-threshold *tightening* bump. There is no branch that loosens a tier as confidence rises. `tests/test_resolver.py::test_high_confidence_never_loosens_across_the_matrix` guards this across the full matrix; don't add a path that violates it.

4. **`REFUSE` comes only from policy floors, never from the severity heuristic.** The base table and all auto-modifiers cap at `PROPOSE` (see `AUTO_CEILING` / `bump_capped` in `consequence.py`). This is a deliberate deviation from the naive table (external/irreversible is `propose`, not `refuse`) and is defended in the README. Preserve it: the heuristic proposes, policy refuses.

5. **The override loop treats a rejection as evidence about context** (`override.py`). On `gate.reject(call_id, reason_code)`, it re-examines *downstream* calls in the same trace that shared a linkage key (`target_entity`, `source_record`, `retrieved_context` in a call's `context` dict), re-resolves them as tainted, and re-queues any whose tier tightened — logging each re-examination as its own decision.

### Linkage: which calls share a context

The override loop needs to know which calls shared the rejected call's context. Two sources, both routed through `OverrideHandler.link`:

- **Declared keys** in a call's `context` (above). Always honoured, checked first.
- **Automatic** (`Gate(linkage="auto" | "values")`, `linkage.py`, off by default in the library and on by default in the proxy). The gate reduces each executed call's result to its distinctive values (`linkage.atoms`), records what a new call's arguments draw on under `context["derived_from"]`, and links two calls that share an argument value or (in `auto`) a source result. `linkage.py` is pure; the per-trace state lives in `Gate`.

Rules to keep:

- A link may only ever feed taint, which only tightens. Never use linkage to loosen or skip a check.
- Automatic links are not drawn to self-contained calls (reversible, task, agent); declared keys still are. Without this a rejection stops the agent re-reading what it got wrong.
- A rejection also taints *later* calls in the trace (`Gate._rejections`, applied in `_resolve`), with declared or automatic links.
- `reexamine` skips follow-up records (`:re`, `:source`, `:approved`) and calls already re-examined, so a second rejection does not duplicate ids.
- Matching is on values, not meaning. Do not replace it with a model call or anything non-deterministic: the audit must be replayable.

### Per-call consequences

A tool's consequence can depend on its arguments, through two declared mechanisms. Both must **fail closed**; keep it that way.

- **Classifier** (`registry.py`, `ToolSpec.consequence_for`): `@consequence(..., classify=fn)` where `fn(arguments, declared) -> Consequence | None` is pure. It runs in `gate.submit` *before* the resolver, so the resolver still receives one `Consequence` and stays pure. `None`, an exception, or an invalid result all mean the declared (worst-case) label is used; `Consequence.basis` (`static` / `arguments` / `fallback`) records which, and the resolver's reason string reports it. The effective consequence is what gets stored on the `Decision`, and the override loop re-resolves against that stored value rather than re-running the classifier.
- **Call floors** (`policy.py`, `CallFloor`, YAML `floors.calls`): floors matching on one tool's arguments. A condition that cannot be evaluated (missing argument, incomparable type) counts as satisfied. `resolve(..., arguments=None)` therefore applies every call floor on that tool.

`basis` is separate from `source`: a classifier is human-written, so its output is still `source="declared"`. The note below about not building inference into `source` still stands.

### Integration surface: results, async, persistence, MCP

- `Gate.submit` returns a `Decision` only. `Gate.call` / `await Gate.acall` return a `CallResult(decision, value, error)`; a tool's exception is recorded (`success=False`) and returned, never raised. `commit` / `acommit` are the same for `approve`. An async tool through the sync API raises `TypeError`.
- **Confidence is optional** (`None`). `None` means "no signal", not "low": no bump, and the reason says so. Never treat `None` as below threshold.
- `Gate(queue=...)` accepts anything with `enqueue` / `pending` / `pop` / `__contains__`. `store.SqliteApprovalQueue` is the persistent one; `pop` marks a row done rather than deleting it. `AuditLog(path, resume=True)` appends to an existing file; without `resume` it truncates (the demos rely on that).
- `proxy.GateProxy` (no MCP imports) gates remote tools given a `forward(name, arguments)` coroutine. An approval is a **one-time grant for the exact (tool, arguments)**: a human records a verdict in the SQLite queue from another process (`consequence-gate approvals ...`), and the caller's identical retry is what executes. Unlabelled tools get `proxy.UNLABELLED` (worst case, held). Keep both fail-closed. `GateProxy(failed=...)` says when an upstream result is itself a failure (MCP `is_error`); that result is still returned, via `UpstreamToolError`, but audited as `success=False`.
- `consequence-gate labels` prints `proxy.label_stub`: YAML entries for unlabelled tools, each at the worst case. It shows the server's description and annotations as comments only. Do not make it guess a label; that would be inference (see the conventions below).
- The PyPI distribution is `agent-consequence-gate` (`consequence-gate` is taken by an unrelated project); the import package and the command keep the original name.
- Releases: publishing a GitHub release tagged `v<version>` runs `.github/workflows/release.yml`, which tests, builds and uploads to PyPI by trusted publishing. The tag must match `version` in `pyproject.toml`.
- `mcp_proxy.py` is the only module that imports the MCP SDK (lazily; it is the optional `mcp` extra, written against SDK 2.x: `Server(on_list_tools=, on_call_tool=)`, `Client(StdioServerParameters)`). `tests/test_mcp_proxy.py` runs the proxy end to end over stdio against `examples/mcp/notes_server.py` and is skipped without the extra.

### The AgentDojo replay (`bench/agentdojo/`)

`replay.py` resolves AgentDojo's ground-truth calls under several gating rules; `labels.py` holds one consequence label per benchmark tool. **The labels were fixed before the first replay and must not be tuned to improve the numbers** — `RESULTS.md` and the README say so. If a label is genuinely wrong, change it, re-run with `--write`, and record the change and its effect in `RESULTS.md`. The generated block in `RESULTS.md` and the table in the README are copied from an actual run; re-capture both together. `tests/test_bench_agentdojo.py` is skipped when `agentdojo` is not installed (as in CI).

### Tier ordering

`Tier` is a `StrEnum` (`EXECUTE < EXECUTE_NOTIFY < PROPOSE < REFUSE`) with no intrinsic order. All "one tier stricter" / "strictest wins" logic routes through the helpers in `consequence.py` (`rank`, `stricter`, `strictest`, `bump_capped`). Never compare tiers by string or enum identity — use those helpers.

### The audit log is append-only

`audit.py` never mutates a record. Human follow-ups are appended with suffixed call ids: `:approved` (commit), `:re` (re-examination), `:source` (origin-of-bad-context note), and the override record reuses the original call id with `outcome="overridden"`. `metrics.py` relies on these suffixes to separate original proposed calls from follow-ups (`_is_original`, `_root`) — if you add a new follow-up kind, update that filtering or the metrics denominators will be wrong.

### Determinism

Demos use `StepClock` (deterministic timestamps) and fixed per-tool costs so transcripts and metrics are paste-stable for the README. Production would use `SystemClock`. When editing demo output that the README quotes, re-capture the README snippets from an actual run.

## Gotchas

- **Don't use `x or Default()` when `x` may be a falsy-but-valid object.** `AuditLog` defines `__len__`, so an *empty* passed-in log is falsy; `Gate.__init__` uses `x if x is not None else ...` for exactly this reason. This bit once already.
- The demo's `email_customer` resolves to `PROPOSE` (queued), not `REFUSE` — that's required for the override scenario to have something to reject, and follows from point 4 above. `deprovision_account` is the one that hits the `refuse` floor.

## Repo-specific conventions

- `src/` layout; the package is `consequence_gate`. Public surface is re-exported from `__init__.py` — prefer importing from the package root (`from consequence_gate import gate, consequence, resolve, ...`).
- Consequence metadata is **declared** via the `@consequence` decorator, never inferred. The `Consequence.source` field (`declared`/`inferred`/`policy`) is a documented hook for a future inference path, deliberately unused today — don't build inference into it without revisiting the README's non-goals.
