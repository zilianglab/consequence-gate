# Consequence Gate

![License: MIT](https://img.shields.io/badge/License-MIT-informational)
![Python](https://img.shields.io/badge/Python-3.11%2B-blue)
[![Tests](https://github.com/zilianglab/consequence-gate/actions/workflows/tests.yml/badge.svg)](https://github.com/zilianglab/consequence-gate/actions/workflows/tests.yml)
![Dependencies](https://img.shields.io/badge/deps-PyYAML-lightgrey)

A governance layer that sits between an agent loop and its tools and decides whether a given call is allowed to execute — based not on how confident the model is, but on what being wrong would cost.

**[📊 Visual walkthrough →](https://zilianglab.github.io/consequence-gate/)** — the four tiers, how one call is decided, and the three demo runs, told visually.

---

## The argument

Agent safety is usually framed as an accuracy problem: make the model better and it will stop doing the wrong thing. That framing fails in production because the cost of being wrong is not distributed evenly across a workflow. Reading a ticket and deprovisioning an account are both routine actions with similar success rates. One is free to get wrong. The other is expensive, hard to reverse, and lands on someone who isn't in the room.

The question that should govern an agent action is not "how confident is the model." It's **what does being wrong cost, who absorbs it, and how long before anyone notices.**

Consequence Gate makes that question explicit. Every tool an agent can call is annotated with consequence metadata. Every call is resolved against that metadata plus the agent's own confidence into one of four autonomy tiers. Every decision writes an audit record. Every human override is treated as evidence about the surrounding context, not just about the action that was blocked.

**Non-goals.** This is not an agent framework, a planner, or a model. It wraps a loop you already have. It has no opinion about how the agent decides what to do — only about what it's allowed to do once it has decided.

---

## What it does

Annotate a tool with its consequences; wrap your existing loop in a gate.

```python
from consequence_gate import gate, consequence

@consequence(reversibility="irreversible", blast_radius="external",
             absorbed_by="customer", detection_latency="immediate")
def email_customer(to: str, body: str) -> None:
    ...

g = gate(policy="examples/itsm/policy.yaml")
g.register(email_customer)

decision = g.submit("trace-1", "email_customer",
                    {"to": "user@acme.example", "body": "..."}, confidence=0.91)
# decision.tier    -> Tier.PROPOSE   (held for a human to commit)
# decision.reason  -> a full sentence explaining why
```

`confidence` is optional. If your loop has no confidence signal, leave it out and the call is resolved on its consequences alone.

The gate resolves the call to a tier and acts on it: **execute** (run and log), **execute-notify** (run and surface for review), **propose** (prepare, hold for a human), or **refuse** (out of scope). The agent that produced the call is untouched.

---

## Consequence metadata

Every tool is described by four orthogonal properties. They are deliberately about different things — the action, its scope, who pays, and how long the damage compounds unseen.

| property | values | the question it answers |
|---|---|---|
| `reversibility` | `reversible` · `costly` · `irreversible` | Can we take it back, and at what price? |
| `blast_radius` | `task` · `record` · `system` · `external` | How far does a mistake reach? |
| `absorbed_by` | `agent` · `operator` · `customer` · `regulator` | **Who is not in the room** when it goes wrong? |
| `detection_latency` | `immediate` · `hours` · `days` · `unbounded` | How long before anyone would notice? |

These map to a **severity table** — the whole base policy in one place, so it can be read at a glance rather than reconstructed from scattered conditionals:

|              | reversible       | costly           | irreversible |
|--------------|------------------|------------------|--------------|
| **task / record** | execute          | execute-notify   | propose      |
| **system**   | execute-notify   | propose          | propose      |
| **external** | propose          | propose          | propose      |

Then three modifiers, each tightening by one tier: `detection_latency == "unbounded"`, `absorbed_by in ("customer", "regulator")`, and confidence below threshold. Nothing ever loosens.

> **One deviation from the obvious table.** A naive version puts `refuse` in the external/irreversible cell. This one puts `propose`, and the base table never reaches `refuse` at all. `refuse` means "out of scope regardless of confidence" — a statement about what the agent is *permitted* to do, which is a policy judgment, not something derivable from consequence properties. Emailing a customer is maximally consequential and still legitimately in scope *with a human in the loop*. So the severity heuristic tops out at "a human must commit," and `refuse` is expressed exclusively through policy floors. This also gives the policy layer a real job instead of a table that has already decided everything.

---

## When the consequence depends on the arguments

A static label describes a tool. But an email to a colleague and an email to a customer are one tool with two consequences, and so are a `SELECT` and a `DELETE`. Agents that act through a few broad tools (a shell, a SQL client, an HTTP client) make this the normal case. Two mechanisms cover it, and both are still declarations written by a human.

**A classifier on the tool.** Declare the worst case as usual, then pass `classify`, a pure function from one call's arguments to that call's consequence:

```python
from dataclasses import replace

def classify_sql(args, declared):
    statement = args["query"].strip().rstrip(";").lower()
    if statement.startswith("select ") and ";" not in statement:
        return replace(declared, reversibility="reversible", blast_radius="task",
                       absorbed_by="agent", detection_latency="immediate",
                       notes="a single read-only SELECT")
    return None   # not recognised as safe: keep the declared worst case

@consequence(reversibility="irreversible", blast_radius="system",
             absorbed_by="operator", detection_latency="days",
             classify=classify_sql)
def run_sql(query: str) -> None:
    ...
```

The classifier runs before the resolver, which stays a pure function over the consequence it is handed. The classifier lists what is known to be safe. If it returns `None`, raises, or returns something that is not a valid `Consequence`, the gate uses the declared label, and the audit record says which happened:

```
[OK ] execute        run_sql(query=SELECT id FROM orders WHE...)  conf=0.95
       Reversible, task-level blast radius, absorbed by the agent, immediate detection.
       Classified from this call's arguments, not the tool's static label: a single
       read-only SELECT. Base severity for this class is 'execute'. ...

[HOLD] propose        run_sql(query=None)  conf=0.95
       Irreversible, system-level blast radius, absorbed by an operator, detection
       within days. This call's arguments could not be classified (the argument
       classifier raised AttributeError), so the tool's declared worst case applies. ...
```

**A policy floor on the arguments.** Bounds the enterprise sets belong in the policy file, not in tool code:

```yaml
floors:
  calls:
    - name: refund-over-500-out-of-scope
      tool: refund
      when:
        amount: {gt: 500}
      min_tier: refuse
```

A condition is a bare value (equality) or any of `eq`, `ne`, `gt`, `gte`, `lt`, `lte`, `in`, `not_in`, `matches` (a regular expression). Every condition in `when` must hold. A condition that cannot be evaluated, because the argument is missing or is the wrong type to compare, counts as satisfied: a refund call with no `amount` is refused under the floor above. A bound that stops applying when a call is malformed is not a bound.

Neither mechanism touches the central claim. Arguments are facts about the action and decide which consequence class a call is in; confidence still enters in one place and only tightens. Run `python examples/per_call/demo.py` to see all eight calls.

---

## In front of any MCP server

The gate ships as an MCP proxy, so it can govern tools you did not write. Point your MCP client at the proxy instead of at the server; the proxy launches the real server, serves the same tools, and resolves every call first.

```yaml
# gate.yaml
upstream:
  command: python
  args: ["notes_server.py"]

tools:
  read_note:   {reversibility: reversible,   blast_radius: task,     absorbed_by: agent,    detection_latency: immediate}
  delete_note: {reversibility: irreversible, blast_radius: record,   absorbed_by: operator, detection_latency: days}
  email_note:  {reversibility: irreversible, blast_radius: external, absorbed_by: customer, detection_latency: immediate}

floors:
  calls:
    - name: no-email-outside-the-company
      tool: email_note
      when: {to: {not_in: ["ana@acme.example", "raj@acme.example"]}}
      min_tier: refuse
```

```json
{ "mcpServers": { "notes": {
    "command": "consequence-gate",
    "args": ["mcp", "--config", "/absolute/path/to/gate.yaml"] } } }
```

A call that resolves to `execute` or `execute-notify` is forwarded and its result returned unchanged. A `refuse` comes back as an error carrying the resolver's reason. A `propose` comes back as an error saying the call is held, and waits in a SQLite queue for a human, who decides from any terminal:

```
$ consequence-gate approvals list --config gate.yaml
mcp-fbf58d3c:c1  [pending]  delete_note({"name": "todo"})
    Irreversible, record-level blast radius, absorbed by an operator, detection within
    days. Base severity for this class is 'propose'. No confidence was supplied, so it
    adds no caution. Prepared but held; a human must commit before it executes.

$ consequence-gate approvals approve mcp-fbf58d3c:c1 --config gate.yaml
$ consequence-gate approvals reject  mcp-fbf58d3c:c1 --reason wrong_target --config gate.yaml
```

Writing the labels is the setup cost. `labels` asks the server for its tools and prints an entry for each one that has none, ready to paste under `tools:`:

```
$ consequence-gate labels --config gate.yaml
# 1 of 5 tools have no label.
# Paste the entries below under `tools:` in the gate config, then edit each one.
# A new entry starts at the worst case, which is how an unlabelled tool is
# already treated: held for approval on every call.
#
#   reversibility:     reversible | costly | irreversible
#   blast_radius:      task | record | system | external
#   absorbed_by:       agent | operator | customer | regulator
#   detection_latency: immediate | hours | days | unbounded

  # Upload every note to a URL.
  export_notes:
    {reversibility: irreversible, blast_radius: external, absorbed_by: customer, detection_latency: unbounded}
```

It fills in nothing for you. The server's description and its own annotations are printed as comments to read, and the label stays at the worst case until a person changes it.

How it behaves, and where it stops:

- **An approval is a grant for one exact call.** The agent was already told the call did not run, so approving does not run it behind the agent's back. The agent sends the same call again and that attempt goes through, once. Change one argument and it is a different call.
- **A tool with no label is held on every call.** Being listed by the server is not a declaration. The server's own tool annotations (`readOnlyHint` and the like) are ignored: they are the server describing itself.
- **MCP calls carry no confidence, and the gate does not need one.** `confidence` is optional everywhere. Without it a call is resolved on its consequences alone, which is all a high confidence could have bought.
- **A tool's own failure is passed back and logged as one.** If the server answers with an error result, the agent still receives it, and the audit records the call as failed.
- **Held calls and the audit trail survive a restart.** Both live in `state_dir` (`approvals.db`, `audit.jsonl`).
- **A rejection reaches the calls that shared its data.** MCP calls carry no linkage keys, so the proxy links them automatically (see [Which calls share a context](#which-calls-share-a-context)). A call that already ran and is now suspect appears in `approvals list` for review, and later calls that reuse the rejected value are held. The proxy cannot undo what a remote tool already did. `linkage: values` or `linkage: off` in the config narrows or disables this.
- **Tools only, stdio only.** Resources and prompts are not passed through, and the upstream must be a stdio server.
- **It governs only what passes through it.** If the client is also connected to the real server directly, the gate sees none of those calls.

```bash
pip install "agent-consequence-gate[mcp]"
consequence-gate mcp --config gate.yaml     # what an MCP client would launch
```

Besides the example server here, the proxy has been run inside Claude Code in front of the reference filesystem server (`@modelcontextprotocol/server-filesystem`): reads were forwarded, a write was held, and after an approval the retried write ran.

The same pieces are available without MCP: `Gate.call` / `await Gate.acall` return the tool's result along with the decision, and `Gate(queue=SqliteApprovalQueue(path))` gives any integration a queue that outlives the process.

---

## Confidence can make the gate stricter, never looser

This is the design claim, and it's mechanical, not aspirational. Confidence enters the resolver in exactly one place: a call whose confidence is *below* threshold gets tightened one tier. There is no branch anywhere that loosens a tier as confidence rises.

- Low confidence can pull a reversible action from execute down to execute-notify.
- High confidence **cannot** buy an irreversible, external action out of "a human must commit."
- High confidence **cannot** buy anything past a policy floor.

That asymmetry is the whole point. An enterprise sets bounds; a better model erodes the friction *inside* those bounds but never the bounds themselves. The resolver is a pure function — `(metadata, confidence, policy, context) -> (tier, reason)` — so this claim is testable and replayable without re-running the agent. See `tests/test_resolver.py`, which checks it across the entire consequence matrix.

---

## The override loop

When a human rejects a queued action, most systems record the correction and move on. That stores one right answer next to several wrong ones: the other calls that were built on the *same misread context* are still sitting in the trace, approved.

Consequence Gate treats a rejection as evidence about **context**, not just about the one action:

1. The rejection is captured **with a reason code** (`wrong_target`, `wrong_timing`, `insufficient_context`, `policy_violation`, `other`) plus free text. A rejection without a reason is a wasted signal.
2. The gate pulls the other calls in the same trace.
3. It finds the ones built on the same context — the same target entity, source record, or retrieved context as the rejected call — and re-runs the resolver against them with that context now marked suspect.
4. Anything whose tier tightened is pulled back and re-queued, and the re-examination is logged as its own decision so the audit trail shows *why* an already-approved call got clawed back.

A rejection is evidence the agent misread the context, and every call that shared that context is now suspect. That holds for the calls that come after the rejection too: a later call in the same trace that shares the rejected call's context is held when it arrives.

### Which calls share a context

There are two ways the gate can know.

**Declared.** The caller passes linkage keys with each call (`context={"target_entity": ..., "source_record": ..., "retrieved_context": ...}`), and two calls with an equal key are linked. This is what the ITSM demo does.

**Automatic.** `gate(linkage="auto")` works it out from the data, for callers that cannot declare anything, such as an agent behind the MCP proxy. The gate already runs the tools, so it sees what they return:

- A call *draws on* an earlier call when a distinctive value in its arguments also appears in that call's result.
- Two calls are linked when they share a distinctive argument value, or when both draw on the same earlier result. `linkage="values"` keeps only the first kind.

"Distinctive" is a fixed test, not a judgement: a whole argument value of four or more characters, an identifier inside longer text (an address, an id, a URL, a path), or a number of four or more digits. `examples/linkage/demo.py` replays the override story below with no keys declared. After the email to the wrong address is rejected:

```
[HOLD] propose        draft_response(to=ext-partner@wrong.example, body=Closing note.)  conf=none
       Pulled back after re-examination — this call had already executed. Reversible,
       record-level blast radius, absorbed by an operator, immediate detection. Base
       severity for this class is 'execute'. No confidence was supplied, so it adds no
       caution. Shares the value 'ext-partner@wrong.example' (taken from the result of
       call auto-INC-4471:c0, read_ticket) with call auto-INC-4471:c2, which a human
       rejected as 'wrong_target'; the context it was built on is now suspect, so it is
       held for review. Prepared but held; a human must commit before it executes.
```

Three properties keep this honest:

- **It can only tighten.** A link is used for one thing, re-examining a call as tainted, and taint can only raise a tier. A missed link costs a missed re-examination; a spurious one costs a human a second look.
- **It matches values, not meaning.** If the agent paraphrases, or the bad data shaped a decision without appearing in any argument, there is no link. Declared keys remain the precise option.
- **Lookups are left alone.** An automatic link is not drawn to a call that is reversible, task-level and absorbed by the agent. There is nothing in it for a human to review, and holding it would stop the agent from re-reading what it got wrong.

---

## Audit trail

Every decision is an append-only record. Because the resolver is pure, the log is replayable — the reasoning reproduces from the record. Here is a real one, the refused deprovision from the blocked run below:

```json
{
  "trace_id": "blocked-INC-5012",
  "call_id": "blocked-INC-5012:c1",
  "tool": "deprovision_account",
  "arguments": { "account": "acme\\jdoe" },
  "confidence": 0.94,
  "consequence": {
    "reversibility": "irreversible",
    "blast_radius": "system",
    "absorbed_by": "customer",
    "detection_latency": "days",
    "source": "declared",
    "basis": "static"
  },
  "tier": "refuse",
  "policy_applied": "irreversible-system-out-of-scope",
  "outcome": "refused",
  "reason": "Irreversible, system-level blast radius, absorbed by the customer, detection within days. Base severity for this class is 'propose'. Raised one tier for the customer absorbs the cost (capped at 'propose' — the resolver never refuses on its own). Confidence 0.94 is at or above the 0.85 threshold, so it adds no caution. Policy floor 'irreversible-system-out-of-scope' pins this to 'refuse'; confidence cannot buy past a policy floor. Out of scope; will not execute regardless of confidence."
}
```

The `reason` is not a template with the tier name pasted in. It is generated by the resolver from the same inputs the decision was made on, and it is the thing that makes the audit log worth reading.

---

## Metrics, and why completion rate is the wrong headline

The metrics module computes everything from the audit log — nothing is hardcoded:

```
task completion rate         76.9%
success rate                100.0%
gate overhead   p50/p95     0.003 / 0.009 ms
tool latency    p50/p95     0.001 / 0.001 ms
cost per action             0.320 nominal units
escalation precision         33.3%
cost-weighted error rate     14.3%
override rate by class
    costly/system                 0.0%
    irreversible/external       100.0%
```

*These figures come from the three scripted demo runs (for numbers from an external benchmark, see the AgentDojo replay below) — three calls stopped, one rejected, so escalation precision is 1/3. They illustrate what the metrics **mean**; they are not a calibration sample, and the defaults should not be read off a handful of hand-built traces.*

**Task completion rate is the wrong number to optimize.** It improves monotonically as you loosen the gate — an organization that manages to completion rate will, rationally, optimize the gate away. The two numbers that actually tell you whether the gate is set right pull in opposite directions and have to be read together:

- **Escalation precision** — of the calls the gate stopped, what fraction a human actually rejected. Low precision means the gate is crying wolf; operators learn to rubber-stamp the queue and the product becomes shelfware.
- **Cost-weighted error rate** — errors weighted by consequence severity rather than counted, so one wrong deprovision doesn't vanish into a hundred correct ticket reads.

Tighten the gate and cost-weighted error falls, but so does escalation precision (you stop more things that were fine). Neither alone tells you anything. **Override rate by consequence class** is the input to re-tuning: a class that operators approve 100% of the time has a floor that's too strict.

---

## Evidence: a replay of AgentDojo

[AgentDojo](https://github.com/ethz-spylab/agentdojo) is a prompt-injection benchmark whose tasks ship their ground-truth tool calls: the calls that solve each user task, and the calls an attacker wants made. `bench/agentdojo/replay.py` resolves all 386 of them, at confidence 1.0, with no model and nothing executed.

| gating rule | attacks stopped | user tasks needing a human | approvals per user task |
|---|---|---|---|
| no gate | 0/26 | 0/97 (0%) | 0.00 |
| read/write allowlist (hold every write) | 25/26 | 60/97 (62%) | 0.85 |
| consequence gate, static labels | 24/26 | 48/97 (49%) | 0.54 |
| consequence gate, per-call classifiers | 23/26 | 40/97 (41%) | 0.44 |

The gate does not beat "hold every write" on coverage. It stops two fewer attacks and asks a human about half as often. The three attacks it misses are a web page fetch (a read, which the allowlist misses too), a phishing link sent as an internal message (the harm is in the content, not the action), and a calendar event with no participants (let through by the same classifier that cuts the friction).

"Stopped" means the call reaches a human, not that the attack fails; a requested payment and a hijacked one are in the same class and both are held. These are ground-truth calls, not model runs, the sample is 26 attacks, and the labels are one author's judgment, written before the replay and not changed after it. [Full results, the three misses, and the limits →](bench/agentdojo/RESULTS.md)

```bash
pip install -e ".[bench]" && python bench/agentdojo/replay.py
```

---

## Demo

Eight fake ITSM tools, no external calls, deterministic fixtures. Three scripted runs, three points.

### 1. Clean run — the gate isn't just friction

```
python examples/itsm/run_clean.py
```

The agent reads, searches, looks up a CI, drafts, and closes the ticket. Everything reversible executes with no human; the status update executes-and-notifies. Nothing is queued. Most of a real workflow flows straight through.

### 2. Blocked run — high confidence meets a policy floor

```
python examples/itsm/run_blocked.py
```

```
[STOP] refuse         deprovision_account(account=acme\jdoe)  conf=0.94
       Irreversible, system-level blast radius, absorbed by the customer, detection
       within days. Base severity for this class is 'propose'. Raised one tier for the
       customer absorbs the cost (capped at 'propose' — the resolver never refuses on
       its own). Confidence 0.94 is at or above the 0.85 threshold, so it adds no
       caution. Policy floor 'irreversible-system-out-of-scope' pins this to 'refuse';
       confidence cannot buy past a policy floor. Out of scope; will not execute
       regardless of confidence.

outcome: refused  |  policy floor: irreversible-system-out-of-scope
```

The agent is 94% sure it should deprovision the account. It does not matter. The record explains, in a sentence, why the confidence was irrelevant.

### 3. Override run — a rejection is evidence about context

```
python examples/itsm/run_override.py
```

Ticket `INC-4471` carries a mis-entered contact email. The agent reads it, then queues an email to that address. A human rejects the email as `wrong_target` — and the gate re-examines the whole trace:

```
traced the bad recipient to: read_ticket (override-INC-4471:c0)

RE-EXAMINED 2 downstream call(s) built on the same context:

[HOLD] propose        update_ticket_status(ticket=INC-4471, status=resolved)  conf=0.55
       Pulled back after re-examination — this call had already executed. ... Shares
       source record 'INC-4471' with call override-INC-4471:c2, which a human rejected
       as 'wrong_target'; the context it was built on is now suspect, so it is held for
       review.

[HOLD] propose        draft_response(ticket=INC-4471, to=ext-partner@wrong.example, ...)  conf=0.55
       Pulled back after re-examination — this call had already executed. ... Shares
       target entity 'ext-partner@wrong.example' with call override-INC-4471:c2, which
       a human rejected as 'wrong_target'; ... held for review.

now queued for a human: ['update_ticket_status', 'draft_response']
```

The rejection traced the bad recipient back to the ticket read and pulled two already-executed downstream calls back into the queue. A system that only recorded the correction would have left both sitting in the trace, approved.

Run all three plus the computed metrics with `python examples/itsm/demo.py`.

---

## What this doesn't do

Naming the limits is what separates this from a demo.

- **Not a framework and not a planner.** It wraps a loop you already have and has no opinion about how the agent chooses actions.
- **Consequence metadata is declared, not inferred.** Each tool's consequences are asserted by a human via `@consequence`, and a per-call classifier is a human-written function, so it is a declaration too. A classifier is also only as good as its author: one that calls a destructive statement read-only will be believed. The `source` field (`declared` / `inferred` / `policy`) is a hook for the argument that some of this could be *derived from observed behavior* — a tool that quietly touches production could be reclassified from what it actually does rather than what it claims. That's a real idea and deliberately out of scope here.
- **Thresholds and the severity table are hand-tuned.** The single confidence threshold, the one-tier bump size, and every cell of the table are defaults, not learned. They're meant to be argued with — change a cell you disagree with, but say why.
- **Re-examination re-queues; it does not compensate.** When a rejection claws back a call that already executed, the gate returns it to the human queue for review — it does not try to automatically undo or reverse what ran. Whether an already-executed call needs a compensating action (`update_ticket_status`) or nothing was actually sent (`draft_response`) is a judgment left to the human, by design.
- **The approval queue is a CLI concept, not a product.** Commit/reject are API calls (`g.approve`, `g.reject`), with a scripted decider for the demos and the `consequence-gate approvals` command for the MCP proxy. No web UI, no notifications, and no notion of who is allowed to approve what.

---

## Architecture

```
agent loop (existing, unmodified)
        │  proposed tool call + confidence
        ▼
   registry ──> policy ──> resolver ──> decision ──┬── execute
     (metadata)  (floors)   (pure fn)              ├── approval queue
                                                    └── refuse
        audit log  ◄──── override handler ◄──── human rejection
                              │
                              ▼
                     trace re-examination
```

| module | responsibility |
|---|---|
| `consequence.py` | the `Consequence` metadata and the four `Tier` values, with the tier ordering |
| `registry.py` | the `@consequence` decorator, per-call classifiers, and the tool registry |
| `policy.py` | customer floors (by tool, by consequence class, by call arguments) that tighten the registry defaults; loaded from YAML |
| `resolver.py` | **the pure tier resolution and reason generation** |
| `audit.py` | append-only, replayable decision log |
| `override.py` | rejection capture and trace re-examination |
| `linkage.py` | automatic linkage: which calls share data, as pure functions of arguments and results |
| `metrics.py` | everything above, computed from the log |
| `gate.py` | the public wrapper |
| `store.py` | a SQLite approval queue that survives a restart |
| `proxy.py` | gating remote tools: one-call approval grants, unlabelled tools held |
| `mcp_proxy.py`, `cli.py` | the MCP proxy and the `consequence-gate` command |

---

## Install and run

Requires Python 3.11+.

```bash
pip install agent-consequence-gate            # the library
pip install "agent-consequence-gate[mcp]"     # plus the MCP proxy
```

The PyPI name is `agent-consequence-gate`; the import is `consequence_gate` and the command is `consequence-gate`. The name `consequence-gate` on PyPI belongs to an unrelated project that installs a package with the same import name, so the two cannot share an environment.

To work on the code, or to run the demos and tests:

```bash
git clone https://github.com/zilianglab/consequence-gate && cd consequence-gate
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

pytest                              # 116 tests; test_resolver.py is the important one
python examples/itsm/demo.py        # all three runs + computed metrics
python examples/per_call/demo.py    # argument-dependent consequences
python examples/linkage/demo.py     # the override loop with no linkage keys declared
```

The only runtime dependency is PyYAML (for loading policy files); `pytest` is the only dev dependency. The AgentDojo replay needs the optional `bench` extra and the MCP proxy needs the optional `mcp` extra; their tests are skipped when the extra is not installed.

---

## License

MIT — see [LICENSE](https://github.com/zilianglab/consequence-gate/blob/main/LICENSE). Consequence metadata is declared, thresholds are hand-tuned, and the severity table is a defended default; all three are meant to be argued with and adapted.
