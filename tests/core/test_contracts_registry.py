import asyncio
import json

import pytest

from team_agent.budget import TaskBudget
from team_agent.config import AgentSettings, parse_models
from team_agent.contracts import BudgetExceeded, ToolResult, ToolSpec
from team_agent.registry import ToolRegistry


@pytest.mark.parametrize("value", ["", "gpt-4", "vnptai-hackathon-2026/v-swift," * 2])
def test_model_list_rejects_missing_external_and_duplicate_models(value):
    with pytest.raises(ValueError):
        parse_models(value)


def test_settings_reserve_time_before_competition_hard_timeout():
    defaults = AgentSettings()
    assert defaults.max_steps == 120
    assert defaults.max_task_tokens == 1_500_000
    with pytest.raises(ValueError):
        AgentSettings(task_timeout_sec=600)
    with pytest.raises(ValueError):
        AgentSettings(max_steps=1.5)
    for bad_tokens in (0, -1, 1.5):
        with pytest.raises(ValueError):
            AgentSettings(max_task_tokens=bad_tokens)
    with pytest.raises(ValueError):
        AgentSettings(request_timeout_sec=float("nan"))
    now = [1.0]
    budget = TaskBudget(10, 2, clock=lambda: now[0])
    assert budget.limit(20) == 8
    now[0] = 10
    with pytest.raises(BudgetExceeded):
        budget.limit(1)


async def test_registry_does_not_execute_invalid_arguments():
    called = []

    async def handler(args):
        called.append(args)
        return ToolResult(True)

    spec = ToolSpec("file_check", "check", {"type": "object", "properties": {
        "count": {"type": "integer"}}, "required": ["count"], "additionalProperties": False}, handler)
    registry = ToolRegistry([spec])
    ctx = type("Context", (), {"remaining_seconds": lambda _: 10})()
    for args in ['{"count":"3"}', '{"count":3,"extra":1}', "not JSON", "[]"]:
        result = await registry.invoke("file_check", args, ctx)
        assert result.error.code == "INVALID_ARGUMENTS"
    assert not called
    result = await registry.invoke("file_check", '{"count":3}', ctx)
    assert result.ok and called == [{"count": 3}]
    assert (await registry.invoke("file_missing", "{}", ctx)).error.code == "UNKNOWN_TOOL"
    with pytest.raises(ValueError):
        ToolRegistry([spec, spec])


async def test_tool_timeout_cancels_work_and_returns_a_recoverable_observation():
    cancelled = []

    async def slow(args):
        try:
            await asyncio.sleep(10)
        finally:
            cancelled.append(True)

    registry = ToolRegistry([ToolSpec("file_slow", "slow", {"type": "object"}, slow, 0.01)])
    ctx = type("Context", (), {"remaining_seconds": lambda _: 5})()
    assert (await registry.invoke("file_slow", "{}", ctx)).error.code == "TOOL_TIMEOUT"
    assert cancelled == [True]

