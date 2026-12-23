import asyncio
import json

from openai import RateLimitError
import pytest

from team_agent.config import AgentSettings
from team_agent.contracts import ImageInput, ModelProtocolError, ToolResult, ToolSpec
from team_agent.environment_adapter import HarborToolContext
from team_agent.registry import ToolRegistry, build_registry
from team_agent.session import compact_history, run_session

from conftest import reply, tool_call, FakeEnvironment


async def execute(parts, environment, tmp_path, instruction="Create a task output"):
    model, budget, trajectory, requests, settings = parts
    ctx = HarborToolContext(environment=environment, budget=budget, model=model,
                           scratch_dir=tmp_path / "scratch")
    try:
        result = await run_session(instruction=instruction, model=model, ctx=ctx,
                                  registry=build_registry(ctx), trajectory=trajectory, settings=settings)
        return result, json.loads(trajectory.path.read_text()), requests
    finally:
        await model.close()


async def test_full_tool_round_trip_writes_response_ids_and_usage(model_factory, environment, tmp_path):
    parts = model_factory([reply(calls=[tool_call()], finish="tool_calls", response_id="id-1"),
                           reply("done", response_id="id-2")])
    status, trace, requests = await execute(parts, environment, tmp_path)
    assert status == "completed" and trace["usage"]["total_tokens"] == 30
    assert [e["response_id"] for e in trace["events"] if e["kind"] == "model_response"] == ["id-1", "id-2"]
    second = requests[1]["messages"]
    assert second[-2]["tool_calls"][0]["id"] == second[-1]["tool_call_id"]
    assert second[-1]["role"] == "tool" and environment.commands[0][0] == "printf hello"
    assert requests[0]["parallel_tool_calls"] is False
    assert requests[0]["tool_choice"] == "required"
    assert requests[1]["tool_choice"] == "auto"


async def test_bad_tool_json_becomes_feedback_without_host_execution(model_factory, environment, tmp_path):
    status, _, requests = await execute(model_factory([
        reply(calls=[tool_call(arguments="not json")], finish="tool_calls"), reply("done")]), environment, tmp_path)
    assert status == "completed" and not environment.commands
    assert "INVALID_ARGUMENTS" in requests[1]["messages"][-1]["content"]


async def test_truncated_text_is_not_accepted_as_completion(model_factory, environment, tmp_path):
    parts = model_factory([reply("partly done", finish="length")])
    with pytest.raises(ModelProtocolError):
        await execute(parts, environment, tmp_path)
    assert json.loads(parts[2].path.read_text())["status"] == "error"


async def test_model_infrastructure_error_keeps_original_class_and_does_not_retry(model_factory, environment, tmp_path):
    parts = model_factory([(429, {"error": {"message": "quota", "type": "rate_limit_error"}})])
    with pytest.raises(RateLimitError):
        await execute(parts, environment, tmp_path)
    assert len(parts[3]) == 1
    assert json.loads(parts[2].path.read_text())["status"] == "error"


async def test_deadline_and_step_limit_have_explicit_status(model_factory, environment, tmp_path):
    now = [0.0]
    parts = model_factory([], clock=lambda: now[0])
    now[0] = 1000
    status, _, requests = await execute(parts, environment, tmp_path)
    assert status == "deadline" and not requests
    parts = model_factory([reply(calls=[tool_call()], finish="tool_calls")],
                          settings=AgentSettings(max_steps=1), name="limited")
    status, trace, _ = await execute(parts, environment, tmp_path)
    assert status == trace["status"] == "step_limit"


async def test_parallel_tasks_do_not_mix_instructions_usage_or_logs(model_factory, tmp_path):
    first = model_factory([reply(calls=[tool_call()], finish="tool_calls", response_id="a-1"),
                           reply("a", response_id="a-2")], name="a")
    second = model_factory([reply(calls=[tool_call()], finish="tool_calls", response_id="b-1"),
                            reply("b", response_id="b-2")], name="b")
    results = await asyncio.gather(execute(first, FakeEnvironment(), tmp_path, "TASK-A"),
                                   execute(second, FakeEnvironment(), tmp_path, "TASK-B"))
    assert first[3][0]["messages"][1]["content"] == "TASK-A"
    assert second[3][0]["messages"][1]["content"] == "TASK-B"
    assert all(result[1]["usage"]["total_tokens"] == 30 for result in results)
    assert first[2].path != second[2].path


async def test_model_cannot_claim_completion_without_any_runtime_tool(model_factory, environment, tmp_path):
    parts = model_factory([reply("I have completed it")])
    with pytest.raises(ModelProtocolError, match="without observing"):
        await execute(parts, environment, tmp_path)
    assert not environment.commands


async def test_screenshot_tools_append_images_after_all_tool_replies(model_factory, environment, tmp_path):
    parts = model_factory([reply(calls=[tool_call("desktop_screen", "{}")], finish="tool_calls"), reply("done")])
    model, budget, trajectory, requests, settings = parts
    ctx = HarborToolContext(environment=environment, budget=budget, model=model, scratch_dir=tmp_path)

    async def screenshot(args):
        return ToolResult(True, images=[ImageInput("image/png", "fake-image-bytes", 1280, 800)])

    registry = ToolRegistry([ToolSpec("desktop_screen", "screen", {"type": "object"}, screenshot)])
    await run_session(instruction="read screen", model=model, ctx=ctx, registry=registry,
                      trajectory=trajectory, settings=settings)
    messages = requests[1]["messages"]
    assert messages[-2]["role"] == "tool" and messages[-1]["role"] == "user"
    assert messages[-1]["content"][1]["type"] == "image_url"
    assert "fake-image-bytes" not in trajectory.path.read_text()
    await model.close()


def test_compaction_keeps_whole_tool_groups_and_original_instruction():
    original = [{"role": "system", "content": "s"}, {"role": "user", "content": "task"}]
    old = [{"role": "assistant", "tool_calls": [tool_call()]},
           {"role": "tool", "tool_call_id": "call-1", "content": "x" * 2000}]
    new = [{"role": "assistant", "tool_calls": [tool_call(call_id="call-2")]},
           {"role": "tool", "tool_call_id": "call-2", "content": "small"}]
    assert compact_history(original + old + new, 700) == original + new

