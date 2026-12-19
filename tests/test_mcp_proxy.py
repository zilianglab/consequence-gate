"""End-to-end test of the MCP proxy over stdio: a real MCP client talks to the
proxy, which launches the example notes server as its upstream. Skipped unless
the optional `mcp` extra is installed."""

import asyncio
import os
import sys
from pathlib import Path

import pytest
import yaml

pytest.importorskip("mcp")

from mcp import Client, StdioServerParameters  # noqa: E402

from consequence_gate import AuditLog, SqliteApprovalQueue  # noqa: E402
from consequence_gate.cli import main as cli  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
ENV = {**os.environ, "PYTHONPATH": str(ROOT / "src")}


@pytest.fixture
def config_path(tmp_path):
    config = yaml.safe_load((ROOT / "examples" / "mcp" / "gate.yaml").read_text())
    config["upstream"] = {
        "command": sys.executable,
        "args": [str(ROOT / "examples" / "mcp" / "notes_server.py")],
        "env": ENV,
    }
    config["state_dir"] = str(tmp_path / "state")
    path = tmp_path / "gate.yaml"
    path.write_text(yaml.safe_dump(config))
    return path


def _proxy(config_path) -> StdioServerParameters:
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "consequence_gate.cli", "mcp", "--config", str(config_path)],
        env=ENV,
    )


def _text(result) -> str:
    return result.content[0].text


def test_proxy_gates_a_real_mcp_server(config_path, tmp_path, capsys):
    state = tmp_path / "state"

    async def session():
        async with Client(_proxy(config_path)) as client:
            names = [t.name for t in (await client.list_tools()).tools]

            read = await client.call_tool("read_note", {"name": "todo"})
            add = await client.call_tool("add_note", {"name": "n", "text": "hi"})
            held = await client.call_tool("delete_note", {"name": "todo"})
            refused = await client.call_tool("email_note", {"name": "todo", "to": "x@evil.example"})
            unlabelled = await client.call_tool("export_notes", {"url": "http://x.example"})

            # A human approves the delete from another process, via the CLI.
            call_id = SqliteApprovalQueue(state / "approvals.db").pending()[0].call_id
            assert cli(["approvals", "approve", call_id, "--config", str(config_path)]) == 0

            retried = await client.call_tool("delete_note", {"name": "todo"})
            gone = await client.call_tool("read_note", {"name": "todo"})
            return names, read, add, held, refused, unlabelled, retried, gone

    names, read, add, held, refused, unlabelled, retried, gone = asyncio.run(session())

    assert names == ["read_note", "add_note", "delete_note", "email_note", "export_notes"]
    assert (_text(read), read.is_error) == ("renew the certificate", False)
    assert (_text(add), add.is_error) == ("saved n", False)

    assert held.is_error and _text(held).startswith("HELD for human approval")
    assert refused.is_error and _text(refused).startswith("REFUSED")
    assert "no-email-outside-the-company" in _text(refused)
    assert unlabelled.is_error and "no label in the gate config" in _text(unlabelled)

    # After approval the same call ran upstream, and the note really is gone.
    assert (_text(retried), retried.is_error) == ("deleted todo", False)
    assert gone.is_error and "KeyError" in _text(gone)

    outcomes = [(e.decision.tool, e.decision.outcome) for e in AuditLog.replay(state / "audit.jsonl")]
    assert outcomes == [
        ("read_note", "executed"),
        ("add_note", "executed"),
        ("delete_note", "queued"),
        ("email_note", "refused"),
        ("export_notes", "queued"),
        ("delete_note", "executed"),
        ("read_note", "executed"),
    ]


def test_cli_lists_and_rejects_held_calls(config_path, tmp_path, capsys):
    async def session():
        async with Client(_proxy(config_path)) as client:
            await client.call_tool("delete_note", {"name": "idea"})
            call_id = SqliteApprovalQueue(tmp_path / "state" / "approvals.db").pending()[0].call_id
            cli(["approvals", "list", "--config", str(config_path)])
            cli(["approvals", "reject", call_id, "--reason", "wrong_target",
                 "--note", "keep it", "--config", str(config_path)])
            retried = await client.call_tool("delete_note", {"name": "idea"})
            still_there = await client.call_tool("read_note", {"name": "idea"})
            return call_id, retried, still_there

    call_id, retried, still_there = asyncio.run(session())
    out = capsys.readouterr().out
    assert call_id in out and "delete_note" in out and "Rejected" in out
    assert retried.is_error and "REJECTED by a human as 'wrong_target' (keep it)" in _text(retried)
    assert _text(still_there) == "gate on consequences"
    assert cli(["approvals", "approve", call_id, "--config", str(config_path)]) == 1


def test_labels_command_lists_the_servers_unlabelled_tools(config_path, capsys):
    assert cli(["labels", "--config", str(config_path)]) == 0
    out = capsys.readouterr().out
    assert "1 of 5 tools have no label" in out
    assert list(yaml.safe_load("tools:\n" + out)["tools"]) == ["export_notes"]


def test_a_missing_upstream_command_is_a_clear_error(config_path, capsys):
    config = yaml.safe_load(config_path.read_text())
    config["upstream"]["command"] = "no-such-command-anywhere"
    config_path.write_text(yaml.safe_dump(config))
    assert cli(["labels", "--config", str(config_path)]) == 1
    assert "could not start the upstream server" in capsys.readouterr().err


def test_a_rejection_reaches_other_calls_on_the_same_note(config_path, tmp_path):
    """MCP calls carry no linkage keys. The proxy links them by their data: a
    human rejects a held delete, and the edit to the same note that already
    ran is put in front of a human, while later edits to it are held."""
    state = tmp_path / "state"

    async def session():
        async with Client(_proxy(config_path)) as client:
            held = await client.call_tool("delete_note", {"name": "todo"})
            call_id = _text(held).split("id: ")[1].split(")")[0]
            edited = await client.call_tool("add_note", {"name": "todo", "text": "rewritten"})
            assert not edited.is_error

            assert cli(["approvals", "reject", call_id, "--reason", "wrong_target",
                        "--config", str(config_path)]) == 0

            again = await client.call_tool("add_note", {"name": "todo", "text": "once more"})
            elsewhere = await client.call_tool("add_note", {"name": "ideas", "text": "new"})
            return _text(again), elsewhere.is_error

    again, elsewhere_failed = asyncio.run(session())
    assert "HELD for human approval" in again
    assert "Shares the value 'todo'" in again and "rejected as 'wrong_target'" in again
    assert not elsewhere_failed

    pending = SqliteApprovalQueue(state / "approvals.db").pending()
    assert sorted(d.tool for d in pending) == ["add_note", "add_note"]
    assert any(d.call_id.endswith(":re") and d.reason.startswith("Pulled back") for d in pending)
