"""One monotonic clock per task, including all nested vision/tool calls."""
from collections.abc import Callable
from time import monotonic
from .contracts import BudgetExceeded


class TaskBudget:
    def __init__(self, timeout_sec: float, reserve_sec: float,
                 clock: Callable[[], float] = monotonic):
        if timeout_sec <= reserve_sec or reserve_sec < 0:
            raise ValueError("Invalid deadline/reserve")
        self._clock = clock
        self._deadline = clock() + timeout_sec - reserve_sec

    def remaining_seconds(self) -> float:
        return max(0.0, self._deadline - self._clock())

    def limit(self, requested: float) -> float:
        remaining = self.remaining_seconds()
        if remaining <= 0 or requested <= 0:
            raise BudgetExceeded("Task operation deadline reached")
        return min(requested, remaining)

