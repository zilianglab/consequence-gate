"""A persistent approval queue.

The in-memory `ApprovalQueue` loses every held call when the process exits,
which is fine for a script and wrong for anything long-lived: a call may wait
hours for a human, and the human usually decides from a different process than
the one that queued it.

`SqliteApprovalQueue` keeps held calls in a SQLite file. It has the same four
methods the gate uses (`enqueue`, `pending`, `pop`, `__contains__`), so it can
be passed as `Gate(queue=...)`, plus the methods a separate approver needs:
`decide` records a human's verdict, and the process that owns the gate picks
verdicts up with `decided` and acts on them.

A row moves through three states:

    pending  --decide-->  decided  --pop-->  done

`pop` does not delete. The verdict stays on the row, so the trail of what was
asked and what was answered outlives the call.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .audit import Decision, decision_from_dict, decision_to_dict

_SCHEMA = """
CREATE TABLE IF NOT EXISTS held (
    call_id     TEXT PRIMARY KEY,
    call_key    TEXT NOT NULL,
    decision    TEXT NOT NULL,
    status      TEXT NOT NULL,
    verdict     TEXT,
    reason_code TEXT,
    note        TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    decided_at  TEXT
);
CREATE INDEX IF NOT EXISTS held_by_key ON held (call_key);
"""


def call_key(tool: str, arguments: dict) -> str:
    """A stable fingerprint of (tool, arguments). An approval is a grant for
    exactly this call: change one argument and it is a different call."""
    canonical = json.dumps([tool, arguments], sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


@dataclass(frozen=True)
class Held:
    """One row: a held decision and where it stands."""

    decision: Decision
    status: str  # "pending" | "decided" | "done"
    verdict: str | None  # "approved" | "rejected", once a human has decided
    reason_code: str | None
    note: str

    @property
    def call_id(self) -> str:
        return self.decision.call_id


class SqliteApprovalQueue:
    def __init__(self, path: str | Path):
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        # A connection per operation: the queue is shared between processes,
        # and every operation is one short transaction.
        db = sqlite3.connect(self._path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    # --- the four methods the gate uses -----------------------------------

    def enqueue(self, decision: Decision) -> None:
        with self._connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO held "
                "(call_id, call_key, decision, status, created_at) "
                "VALUES (?, ?, ?, 'pending', ?)",
                (
                    decision.call_id,
                    call_key(decision.tool, decision.arguments),
                    json.dumps(decision_to_dict(decision)),
                    _now(),
                ),
            )

    def pending(self) -> list[Decision]:
        """Calls still waiting for a human."""
        return [h.decision for h in self._select("status = 'pending'")]

    def pop(self, call_id: str) -> Decision:
        """Close a held call and return it. Raises KeyError if it is not open."""
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM held WHERE call_id = ? AND status != 'done'", (call_id,)
            ).fetchone()
            if row is None:
                raise KeyError(call_id)
            db.execute("UPDATE held SET status = 'done' WHERE call_id = ?", (call_id,))
        return _held(row).decision

    def __contains__(self, call_id: str) -> bool:
        return bool(self._select("call_id = ? AND status != 'done'", (call_id,)))

    # --- what a separate approver, and the process serving it, need -------

    def decide(
        self, call_id: str, verdict: str, *, reason_code: str | None = None, note: str = ""
    ) -> Held:
        """Record a human's verdict on a pending call. The gate's owner acts on
        it later; nothing executes here."""
        if verdict not in ("approved", "rejected"):
            raise ValueError(f"verdict must be 'approved' or 'rejected', got {verdict!r}")
        with self._connect() as db:
            cur = db.execute(
                "UPDATE held SET status = 'decided', verdict = ?, reason_code = ?, "
                "note = ?, decided_at = ? WHERE call_id = ? AND status = 'pending'",
                (verdict, reason_code, note, _now(), call_id),
            )
            if cur.rowcount == 0:
                raise KeyError(f"{call_id!r} is not waiting for a decision")
        return self.get(call_id)

    def decided(self) -> list[Held]:
        """Calls a human has decided that have not been acted on yet."""
        return self._select("status = 'decided'")

    def get(self, call_id: str) -> Held:
        rows = self._select("call_id = ?", (call_id,))
        if not rows:
            raise KeyError(call_id)
        return rows[0]

    def latest(self, tool: str, arguments: dict) -> Held | None:
        """The most recent row for exactly this call, in any state."""
        rows = self._select("call_key = ?", (call_key(tool, arguments),))
        return rows[-1] if rows else None

    def all(self) -> list[Held]:
        return self._select("1 = 1")

    def _select(self, where: str, params: tuple = ()) -> list[Held]:
        with self._connect() as db:
            rows = db.execute(
                f"SELECT * FROM held WHERE {where} ORDER BY created_at, rowid", params
            ).fetchall()
        return [_held(row) for row in rows]


def _held(row: sqlite3.Row) -> Held:
    return Held(
        decision=decision_from_dict(json.loads(row["decision"])),
        status=row["status"],
        verdict=row["verdict"],
        reason_code=row["reason_code"],
        note=row["note"],
    )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()
