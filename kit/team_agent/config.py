"""Validated settings; secrets and model connection come only from Harbor."""
from dataclasses import dataclass
import math

ALLOWED_MODELS = frozenset({f"vnptai-hackathon-2026/{name}"
                           for name in ("v-flash", "v-swift", "v-pro")})


def parse_models(value: str) -> tuple[str, ...]:
    models = tuple(part.strip() for part in value.split(",") if part.strip())
    if not models or len(models) != len(set(models)):
        raise ValueError("Provide a nonempty, nonduplicated VNPTAI_MODELS list")
    if set(models) - ALLOWED_MODELS:
        raise ValueError("VNPTAI_MODELS contains a model outside the competition list")
    return models


@dataclass(frozen=True, slots=True)
class AgentSettings:
    task_timeout_sec: float = 570.0
    finalization_reserve_sec: float = 10.0
    request_timeout_sec: float = 45.0
    max_steps: int = 120
    max_task_tokens: int = 1_500_000
    max_tokens: int = 4096
    max_tool_output_chars: int = 16000
    max_history_chars: int = 48000

    def __post_init__(self) -> None:
        numbers = (self.task_timeout_sec, self.finalization_reserve_sec,
                   self.request_timeout_sec, self.max_steps, self.max_task_tokens,
                   self.max_tokens, self.max_tool_output_chars, self.max_history_chars)
        if any(not math.isfinite(v) or v <= 0 for v in numbers):
            raise ValueError("All limits must be positive finite numbers")
        if self.task_timeout_sec > 580 or self.finalization_reserve_sec >= self.task_timeout_sec:
            raise ValueError("Keep a task budget below Harbor's 600-second hard limit")
        if any(not isinstance(v, int) for v in (self.max_steps, self.max_task_tokens,
                self.max_tokens, self.max_tool_output_chars, self.max_history_chars)):
            raise ValueError("Count and character limits must be integers")

