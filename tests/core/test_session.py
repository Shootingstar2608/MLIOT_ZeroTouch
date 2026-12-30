import asyncio
import json

import httpx
from openai import InternalServerError, RateLimitError
import pytest

from team_agent.config import AgentSettings
from team_agent.contracts import ImageInput, ModelProtocolError, ToolResult, ToolSpec
from team_agent.environment_adapter import HarborToolContext
from team_agent.registry import ToolRegistry, build_registry
from team_agent.session import _result_payload, compact_history, run_session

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


async def test_web_recovers_truncated_reply_without_executing_partial_content(
        model_factory, environment, tmp_path, monkeypatch):
    import team_agent.session as session
    async def install(*args): return {'entry_url': 'http://shop.local:8080/'}
    async def observe(*args): return {'title': 'Task app'}
    async def valid(*args): return True
    monkeypatch.setattr(session, 'install_web_workflow', install)
    monkeypatch.setattr(session, 'observe_web_entry', observe)
    monkeypatch.setattr(session, 'validate_web_output', valid)
    status, trace, requests = await execute(model_factory([
        reply('partial code must never execute', finish='length'),
        reply(calls=[tool_call()], finish='tool_calls'), reply('done'),
    ]), environment, tmp_path, instruction='Use http://shop.local:8080/ and write /app/output/answer.json')
    assert status == 'completed'
    assert len(environment.commands) == 1 and environment.commands[0][0] == 'printf hello'
    assert any(e['kind'] == 'web_reply_truncated' for e in trace['events'])
    assert len(requests) == 3
    assert requests[0]['max_tokens'] == 4096 and requests[1]['max_tokens'] == 8192


async def test_truncated_text_is_not_accepted_as_completion(model_factory, environment, tmp_path):
    parts = model_factory([reply("partly done", finish="length")])
    with pytest.raises(ModelProtocolError):
        await execute(parts, environment, tmp_path)
    assert json.loads(parts[2].path.read_text())["status"] == "error"


async def test_model_infrastructure_error_keeps_original_class_and_does_not_retry(model_factory, environment, tmp_path):
    parts = model_factory([(503, {"error": {"message": "unavailable"}})])
    with pytest.raises(InternalServerError):
        await execute(parts, environment, tmp_path)
    assert len(parts[3]) == 1
    assert json.loads(parts[2].path.read_text())["status"] == "error"


async def test_rate_limit_retries_the_same_request_without_replaying_the_tool(
        model_factory, environment, tmp_path, monkeypatch):
    delays = []

    async def sleep(seconds):
        delays.append(seconds)

    monkeypatch.setattr("team_agent.model_client.asyncio.sleep", sleep)
    parts = model_factory([reply(calls=[tool_call()], finish="tool_calls"),
                           (429, {"error": {"message": "quota"}}, {"retry-after": "3"}),
                           reply("done")])
    status, trace, requests = await execute(parts, environment, tmp_path)
    assert status == "completed"
    assert requests[1] == requests[2]
    assert len(environment.commands) == 1
    assert delays == [3]
    retries = [event for event in trace["events"] if event["kind"] == "model_rate_limit"]
    assert [(event["attempt"], event["outcome"]) for event in retries] == [(1, "retry")]
    responses = [event for event in trace["events"] if event["kind"] == "model_response"]
    assert [event["request"]["attempts"] for event in responses] == [1, 2]
    assert trace["usage"]["total_tokens"] == 30


async def test_rate_limit_stops_after_backoff_attempts(model_factory, environment, tmp_path, monkeypatch):
    delays = []

    async def sleep(seconds):
        delays.append(seconds)

    monkeypatch.setattr("team_agent.model_client.asyncio.sleep", sleep)
    monkeypatch.setattr("team_agent.model_client.uniform", lambda *_: 0)
    parts = model_factory([(429, {"error": {"message": "quota"}})] * 4)
    with pytest.raises(RateLimitError):
        await execute(parts, environment, tmp_path)
    assert delays == [5, 15, 45]
    assert len(parts[3]) == 4
    assert not environment.commands
    trace = json.loads(parts[2].path.read_text())
    assert [e["outcome"] for e in trace["events"] if e["kind"] == "model_rate_limit"] == [
        "retry", "retry", "retry", "retry_limit",
    ]


async def test_rate_limit_propagates_when_retry_after_exceeds_budget(model_factory, environment, tmp_path):
    parts = model_factory([(429, {"error": {"message": "quota"}}, {"retry-after-ms": "12000"})],
                          settings=AgentSettings(task_timeout_sec=15, finalization_reserve_sec=4))
    with pytest.raises(RateLimitError):
        await execute(parts, environment, tmp_path)
    assert len(parts[3]) == 1
    trace = json.loads(parts[2].path.read_text())
    rate_limit = next(e for e in trace["events"] if e["kind"] == "model_rate_limit")
    assert rate_limit["retry_after_seconds"] == 12
    assert rate_limit["outcome"] == "deadline"


async def test_vision_rate_limit_respects_its_request_window(model_factory):
    model, _, trajectory, requests, _ = model_factory(
        [(429, {"error": {"message": "quota"}}, {"retry-after": "3"})],
        settings=AgentSettings(request_timeout_sec=4),
    )
    try:
        with pytest.raises(RateLimitError):
            await model.vision([ImageInput("image/png", "fake-image-bytes", 10, 10)], "Read the label")
    finally:
        await model.close()
    assert len(requests) == 1
    retry = json.loads(trajectory.path.read_text())["events"][0]
    assert retry["purpose"] == "vision"
    assert retry["outcome"] == "deadline"
    assert retry["image_count"] == 1
    assert "fake-image-bytes" not in trajectory.path.read_text()


async def test_request_timeout_retries_once_without_replaying_tools(
        model_factory, environment, tmp_path, monkeypatch):
    delays = []

    async def sleep(seconds):
        delays.append(seconds)

    monkeypatch.setattr("team_agent.model_client.asyncio.sleep", sleep)
    monkeypatch.setattr("team_agent.model_client.uniform", lambda *_: 0)
    parts = model_factory([reply(calls=[tool_call()], finish="tool_calls"),
                           httpx.ReadTimeout("gateway timeout"), reply("done")])
    status, trace, requests = await execute(parts, environment, tmp_path)
    assert status == "completed"
    assert requests[1] == requests[2]
    assert len(environment.commands) == 1
    assert delays == [1]
    assert [e["outcome"] for e in trace["events"] if e["kind"] == "model_timeout"] == ["retry"]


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


async def test_last_turn_reminder_preserves_task_and_tool_result(model_factory, environment, tmp_path):
    parts = model_factory([reply(calls=[tool_call()], finish="tool_calls"), reply("done")],
                          settings=AgentSettings(max_steps=2))
    status, _, requests = await execute(parts, environment, tmp_path, instruction="Write a report")
    assert status == "completed"
    messages = requests[1]["messages"]
    assert messages[1]["content"] == "Write a report"
    assert messages[-2]["role"] == "tool"
    assert "1 lượt" in messages[-1]["content"]


async def test_screen_notes_persist_when_old_tool_turn_is_compacted(model_factory, environment, tmp_path):
    action = "desktop_perform_action"
    parts = model_factory([
        reply(calls=[tool_call(action, '{"visual_notes":{"policy":"Verified policy"}}')], finish="tool_calls"),
        reply(calls=[tool_call(action, '{}', call_id="call-2")], finish="tool_calls"),
        reply("done"),
    ], settings=AgentSettings(max_history_chars=1200))
    model, budget, trajectory, requests, settings = parts
    ctx = HarborToolContext(environment=environment, budget=budget, model=model, scratch_dir=tmp_path)

    async def perform(args):
        return ToolResult(True, {"sample": "x" * 3000})

    registry = ToolRegistry([ToolSpec(action, "Perform a GUI action", {"type": "object"}, perform)])
    try:
        await run_session(instruction="Do a screen task", model=model, ctx=ctx, registry=registry,
                          trajectory=trajectory, settings=settings, screen_only=True)
    finally:
        await model.close()
    assert "Verified policy" in requests[2]["messages"][-1]["content"]
    assert not any(m.get("tool_call_id") == "call-1" for m in requests[2]["messages"])


async def test_workbook_stop_retries_when_report_is_missing(model_factory, environment, tmp_path):
    parts = model_factory([reply(calls=[tool_call()], finish="tool_calls"), reply("done"), reply("done")])
    model, budget, trajectory, requests, settings = parts
    ctx = HarborToolContext(environment=environment, budget=budget, model=model, scratch_dir=tmp_path)

    async def shell(args):
        return ToolResult(True)

    async def inspect(args):
        if args["path"].startswith("/app/output/"):
            return ToolResult.failure("MISSING", "Workbook does not exist")
        return ToolResult(True, {"sheet_count": 1, "sheets": [{"name": "Data"}]})

    registry = ToolRegistry([ToolSpec("core_run_shell", "Run code", {"type": "object"}, shell),
                             ToolSpec("file_inspect_workbook", "Inspect workbook", {"type": "object"}, inspect)])
    try:
        status = await run_session(instruction="Edit a workbook", model=model, ctx=ctx, registry=registry,
                                   trajectory=trajectory, settings=settings,
                                   workbook_edit=("/app/files/in.xlsx", "/app/output/out.xlsx"))
    finally:
        await model.close()
    assert status == "incomplete"
    assert "Chưa mở được" in requests[-1]["messages"][-1]["content"]


async def test_workbook_shell_completion_checks_output_without_another_model_call(
    model_factory, environment, tmp_path,
):
    model, budget, trajectory, requests, settings = model_factory([
        reply(calls=[tool_call()], finish="tool_calls"),
    ])
    ctx = HarborToolContext(environment=environment, budget=budget, model=model, scratch_dir=tmp_path)
    inspected_paths = []

    async def shell(args):
        return ToolResult(True, {"exit_code": 0, "stdout": "Verified 4 rows\nWORKBOOK_OK\n"})

    async def inspect(args):
        inspected_paths.append(args["path"])
        return ToolResult(True, {"sheet_count": 1, "sheets": [{"name": "Data"}]})

    registry = ToolRegistry([ToolSpec("core_run_shell", "Run code", {"type": "object"}, shell),
                             ToolSpec("file_inspect_workbook", "Inspect workbook", {"type": "object"}, inspect)])
    paths = ("/app/files/in.xlsx", "/app/output/out.xlsx")
    try:
        status = await run_session(instruction="Edit a workbook", model=model, ctx=ctx, registry=registry,
                                   trajectory=trajectory, settings=settings, workbook_edit=paths)
    finally:
        await model.close()
    assert status == "completed"
    assert inspected_paths == list(paths)
    assert len(requests) == 1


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


def test_compaction_keeps_latest_observations_even_if_the_turn_exceeds_the_budget():
    original = [{"role": "system", "content": "s"}, {"role": "user", "content": "task"}]
    turn = [{"role": "assistant", "tool_calls": [tool_call()]},
            {"role": "tool", "tool_call_id": "call-1", "content": "x" * 2000}]
    assert compact_history(original + turn + turn, 700) == original + turn


@pytest.mark.parametrize("table_size", [30, 10000])
def test_web_payload_retains_navigation_under_serialized_budget(table_size):
    tables = [{"headers": ["Mã"], "rows": [["0" * table_size]]}]
    page = {"content_type": "text/html; charset=utf-8", "text_preview": '\n"' * 10000,
            "next_url": "https://app.example/?page=2", "has_more": True, "tables": tables,
            "saved_path": "/tmp/web/list.html"}
    payload = _result_payload(ToolResult(True, data=page), 16000, "web_request_page")
    result = json.loads(payload)
    assert len(payload) <= 8000
    assert result["data"]["next_url"] == page["next_url"]
    assert result["data"]["has_more"] is True
    assert result["data"]["saved_path"] == page["saved_path"]
    if table_size == 30:
        assert result["data"]["tables"] == tables
        assert result["data"]["text_truncated"] is True
    else:
        assert result["truncated"] is True


def test_non_web_payload_limit_accounts_for_json_escaping():
    payload = _result_payload(ToolResult(True, data='\n"' * 1000), 200)
    assert len(payload) <= 200
    assert json.loads(payload)["truncated"] is True

