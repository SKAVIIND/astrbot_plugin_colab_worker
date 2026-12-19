"""Lifecycle state machine."""
from __future__ import annotations

import asyncio
from typing import Optional

from .models import ColabError, ErrorCode, State

ALLOWED_TRANSITIONS: dict[State, set[State]] = {
    State.STOPPED: {State.STARTING, State.ERROR},
    State.STARTING: {State.READY, State.ERROR, State.STOPPING, State.STOPPED},
    State.READY: {State.BUSY, State.STOPPING, State.ERROR, State.STARTING},
    State.BUSY: {State.READY, State.STOPPING, State.ERROR},
    State.STOPPING: {State.STOPPED, State.ERROR},
    State.ERROR: {State.STARTING, State.STOPPING, State.STOPPED},
}


class StateMachine:
    def __init__(self, initial: State = State.STOPPED) -> None:
        self._state = initial
        self._lock = asyncio.Lock()
        self.history: list[dict[str, str]] = []

    @property
    def state(self) -> State:
        return self._state

    async def transition(self, target: State, reason: str = "") -> State:
        async with self._lock:
            current = self._state
            if current == target:
                return target
            if target not in ALLOWED_TRANSITIONS.get(current, set()):
                raise ColabError(
                    ErrorCode.INTERNAL_ERROR,
                    f"非法状态转换: {current.value} -> {target.value}",
                )
            self._state = target
            self.history.append({"from": current.value, "to": target.value, "reason": reason})
            if len(self.history) > 100:
                self.history = self.history[-100:]
            return target

    def force_set(self, target: State) -> None:
        self._state = target
