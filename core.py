"""Proposal state machine. This module has no Binary Ninja or Qt dependencies."""
from dataclasses import dataclass, field
from datetime import datetime, timezone
from threading import RLock
from typing import Any, Callable, Optional
from uuid import uuid4


class ReviewError(ValueError):
    pass


@dataclass
class Edit:
    kind: str
    target: tuple
    title: str
    before: str
    after: str
    expected: Any
    read: Optional[Callable[[], Any]]
    write: Optional[Callable[[], None]]
    address: Optional[int] = None


@dataclass(frozen=True)
class EditPreview:
    kind: str
    target: tuple
    title: str
    before: str
    after: str
    address: Optional[int]


@dataclass(frozen=True)
class ProposalPreview:
    id: str
    edits: tuple
    status: str
    error: str


@dataclass
class Proposal:
    id: str
    edits: list
    source: str
    reason: str
    status: str = "pending"
    error: str = ""
    created: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    @property
    def title(self):
        return self.edits[0].title if len(self.edits) == 1 else f"{len(self.edits)} edits (atomic batch)"

    def summary(self):
        return {"proposal_id": self.id, "status": self.status,
                "title": self.title, "error": self.error,
                "applied": self.status == "accepted"}

    def release(self):
        for edit in self.edits:
            edit.read = edit.write = None


class ReviewQueue:
    """A queue belongs to one open view, not to the currently selected tab.

    Calls that touch the backend must run on Binary Ninja's main thread.
    The lock also protects pure queue reads performed by MCP worker threads.
    """
    def __init__(self, transaction, max_pending=1000):
        self.transaction = transaction
        self.max_pending = max_pending
        self._items = {}
        self._lock = RLock()
        self.closed = False
        self.revision = 0

    def stage(self, edits, source="MCP", reason=""):
        with self._lock:
            if self.closed:
                raise ReviewError("This binary view has closed.")
            if not edits:
                raise ReviewError("No edits in request.")
            if len({e.target for e in edits}) != len(edits):
                raise ReviewError("A batch must not edit the same target twice.")
            # Retries do not create duplicate pending cards.
            key = [(e.kind, e.target, e.before, e.after, e.expected) for e in edits]
            for item in self._items.values():
                if item.status == "pending" and key == [
                        (e.kind, e.target, e.before, e.after, e.expected) for e in item.edits]:
                    return item
            if sum(p.status == "pending" for p in self._items.values()) >= self.max_pending:
                raise ReviewError("Review queue is full; accept or reject pending changes first.")
            item = Proposal(uuid4().hex, list(edits), source, reason)
            self._items[item.id] = item
            self.revision += 1
            return item

    def items(self):
        with self._lock:
            return list(self._items.values())

    def previews(self):
        """Immutable text/identity snapshots for render workers; no backend calls."""
        with self._lock:
            return tuple(ProposalPreview(p.id, tuple(
                EditPreview(e.kind, e.target, e.title, e.before, e.after, e.address)
                for e in p.edits), p.status, p.error)
                for p in self._items.values() if p.status in ("pending", "conflict", "failed"))

    def get(self, proposal_id):
        with self._lock:
            try:
                return self._items[proposal_id]
            except KeyError:
                raise ReviewError("Unknown proposal ID.") from None

    def reject(self, proposal_id):
        with self._lock:
            item = self.get(proposal_id)
            if item.status in ("pending", "conflict", "failed"):
                item.status = "rejected"
                item.release()
                self.revision += 1
            return item

    def accept(self, proposal_id):
        with self._lock:
            item = self.get(proposal_id)
            if self.closed or item.status != "pending":
                return item
            try:
                # Check every precondition before entering the undo transaction.
                # A stale proposal can never overwrite a user's newer edit.
                stale = next((edit for edit in item.edits if edit.read() != edit.expected), None)
                if stale is not None:
                    item.status = "conflict"
                    item.error = (f"Target or referenced type changed since proposal: {stale.title}. "
                                  "Reject and request a fresh proposal.")
                else:
                    with self.transaction():
                        for edit in item.edits:
                            edit.write()
                    item.status = "accepted"
            except Exception as error:
                item.status = "failed"
                item.error = str(error)
            item.release()
            self.revision += 1
            return item

    def close(self):
        with self._lock:
            self.closed = True
            for item in self._items.values():
                if item.status == "pending":
                    item.status = "expired"
                    item.error = "Binary view closed."
                item.release()
            self.transaction = None
            self.revision += 1

    def clear_resolved(self):
        with self._lock:
            self._items = {k: v for k, v in self._items.items() if v.status == "pending"}
            self.revision += 1
