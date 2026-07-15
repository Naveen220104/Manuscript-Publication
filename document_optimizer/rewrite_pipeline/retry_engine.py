"""Retry engine — max N regeneration attempts with failure feedback."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable


@dataclass
class RetryState:
    attempt: int = 0
    max_retries: int = 3
    failures: list[str] = field(default_factory=list)

    @property
    def exhausted(self) -> bool:
        return self.attempt >= self.max_retries


async def run_with_retries(
    *,
    max_retries: int,
    attempt_fn: Callable[[RetryState], Awaitable[tuple[bool, Any, list[str]]]],
) -> tuple[bool, Any, RetryState]:
    """
    attempt_fn returns (success, payload, failure_reasons).
    On success returns immediately. On exhaustion returns last payload.
    """
    state = RetryState(max_retries=max(1, int(max_retries)))
    last_payload: Any = None
    while not state.exhausted:
        state.attempt += 1
        ok, payload, failures = await attempt_fn(state)
        last_payload = payload
        if ok:
            return True, payload, state
        state.failures = list(failures or [])
    return False, last_payload, state
