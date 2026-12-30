"""Admission for the one local model used by GUI chat and task workers.

Only the host owns live waiters. The installed chat module selects between
eligible requests. No prompt, credentials or provider settings enter the queue.
"""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import Future
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from typing import Any, Literal

WorkClass = Literal["request", "scheduled", "background"]
_ORDER = {"request": 0, "scheduled": 1, "background": 2}


@dataclass
class _Turn:
    sequence: int
    generation: str | None
    target: str
    category: WorkClass
    ready: Future[bool] = field(default_factory=Future)
    waited: bool = False
    confirmed: bool = False


class ModelTurns:
    """One admission per provider call. History compaction yields before the answer.

    The agent runs on a worker thread. GUI chat uses an event loop. Neither
    holds a database transaction while waiting. A stop withdraws a waiter
    but never frees an outstanding provider call on someone else's behalf.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active: _Turn | None = None
        self._pending: dict[int, _Turn] = {}
        self._sequence = 0
        self._streak = 0

    def _join(self, active: Any, generation: str | None, category: WorkClass = "background") -> _Turn:
        with self._lock:
            self._sequence += 1
            turn = _Turn(self._sequence, generation, str(id(active)), category)
            turn.waited = self._active is not None
            self._pending[turn.sequence] = turn
            self._select(active.module)
            return turn

    def _select(self, module: Any) -> None:
        if self._active is not None:
            return
        try:
            self._grant(module)
        except Exception:
            # Wake the entire snapshot on an invalid policy result. Do not lose
            # the previous turn's reply and never leave an orphaned waiter.
            for waiting in self._pending.values():
                waiting.ready.set_exception(RuntimeError("model_turn_unavailable"))
            self._pending.clear()
            self._streak = 0

    def _grant(self, module: Any) -> None:
        if not self._pending:
            self._streak = 0
            return
        if callable(getattr(module, "select_next_ticket", None)) and callable(getattr(module, "QueueTicket", None)):
            # Keep chat priority and its fairness bound in the installed policy.
            # Only the most urgent worker class competes at this boundary. The
            # class belongs to this admission, never to a future retry of the task.
            pending = self._pending.values()
            rank = min((_ORDER[t.category] for t in pending if t.generation), default=None)
            eligible = [t for t in pending if not t.generation or _ORDER[t.category] == rank]
            chosen = module.select_next_ticket(
                [module.QueueTicket(str(t.sequence), "background" if t.generation else "foreground",
                                    t.sequence, t.target) for t in eligible],
                trusted_target_keys={t.target for t in eligible},
                foreground_streak=self._streak,
            )
            key, self._streak = chosen.ticket.sequence, chosen.next_foreground_streak
        else:
            # Older adapters have no priority policy. Keep exclusive FIFO admission.
            key = next(iter(self._pending))
        self._active = self._pending.pop(key)
        self._active.ready.set_result(True)

    def _leave(self, turn: _Turn, module: Any) -> None:
        with self._lock:
            if self._active is turn:
                self._active = None
                self._select(module)
            elif self._pending.pop(turn.sequence, None):
                turn.ready.set_result(False)

    @asynccontextmanager
    async def foreground(self, active: Any):
        turn = self._join(active, None)
        try:
            # A cancelled coroutine must relinquish even a just-granted turn.
            await asyncio.shield(asyncio.wrap_future(turn.ready))
            yield turn.waited
        finally:
            self._leave(turn, active.module)

    @contextmanager
    def worker(self, active: Any, generation: str, timeout: float, *, category: WorkClass = "background"):
        turn = self._join(active, generation, category)
        try:
            yield turn.ready.result(timeout=timeout)
        finally:
            self._leave(turn, active.module)

    def withdraw(self, generation: str | None = None) -> None:
        """Wake only queued workers. Never interrupt a dispatched inference."""
        with self._lock:
            for turn in list(self._pending.values()):
                if turn.generation and (generation is None or turn.generation == generation):
                    del self._pending[turn.sequence]
                    turn.ready.set_result(False)

    def confirm(self, generation: str) -> None:
        """Only report a resumption after rechecking the live task and permissions."""
        with self._lock:
            if self._active and self._active.generation == generation:
                self._active.confirmed = True

    def phase(self, generation: str) -> dict[str, str]:
        with self._lock:
            if self._active and self._active.generation == generation and self._active.waited:
                return {"model_phase": "resumed" if self._active.confirmed else "waiting"}
            if any(t.generation == generation for t in self._pending.values()):
                return {"model_phase": "waiting"}
            return {}
