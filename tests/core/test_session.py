import asyncio
import json
from types import SimpleNamespace

import httpx
from openai import InternalServerError, RateLimitError
import pytest

from team_agent.config import AgentSettings
from team_agent.contracts import ImageInput, ModelProtocolError, ToolError, ToolResult, ToolSpec
from team_agent.environment_adapter import HarborToolContext
from team_agent.registry import ToolRegistry, build_registry
from team_agent.session import (_desktop_result_payload, _merge_visual_notes, _result_payload,
                                _x11_recovery_schemas, compact_history, run_session)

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


async def test_task_token_limit_reminds_then_stops_cleanly(model_factory, environment, tmp_path):
    parts = model_factory([
        reply(calls=[tool_call(call_id="c1")], finish="tool_calls"),
        reply(calls=[tool_call(call_id="c2")], finish="tool_calls"),
    ], settings=AgentSettings(max_task_tokens=17))
    status, trace, requests = await execute(parts, environment, tmp_path, instruction="Write a report")
    assert status == trace["status"] == "token_limit"
    assert trace["steps"] == 2 and trace["total_tokens"] == 30
    assert "2 token" in requests[1]["messages"][-1]["content"]


async def test_x11_pdf_evidence_is_carried_in_bounded_visual_notes():
    class LocalModel:
        def __init__(self):
            self.requests = []

        async def complete(self, messages, tools, force_tool=False):
            self.requests.append(messages)
            if len(self.requests) == 1:
                message = {"role": "assistant", "tool_calls": [tool_call("doc_read_pdf", "{}") ]}
                return SimpleNamespace(message=message, finish_reason="tool_calls")
            return SimpleNamespace(message={"role": "assistant", "content": "done"}, finish_reason="stop")

    class LocalContext:
        def remaining_seconds(self):
            return 100

    class LocalTrajectory:
        def record(self, *args, **kwargs):
            pass

        def finish(self, *args, **kwargs):
            pass

    model = LocalModel()

    async def read_pdf(args):
        return ToolResult(True, {"text": "Verified PDF policy " + "p" * 7000, "unread_count": 0})

    registry = ToolRegistry([ToolSpec("doc_read_pdf", "Read PDF", {"type": "object"}, read_pdf)])
    status = await run_session(instruction="X11 policy task", model=model, ctx=LocalContext(), registry=registry,
                               trajectory=LocalTrajectory(), settings=AgentSettings(), x11_gui=True)
    notes = model.requests[1][-1]["content"]
    assert status == "completed" and "Verified PDF policy" in notes
    assert len(notes) < 7000


async def test_x11_preblocked_action_reuses_last_verified_screenshot():
    image = ImageInput("image/png", "ZmFrZQ==", 1280, 800)

    class LocalModel:
        def __init__(self):
            self.requests = []

        async def complete(self, messages, tools, force_tool=False):
            self.requests.append(messages)
            if len(self.requests) == 1:
                return SimpleNamespace(message={"role": "assistant", "tool_calls": [
                    tool_call("desktop_capture_screen", '{"backend":"x11"}')
                ]}, finish_reason="tool_calls")
            if len(self.requests) == 2:
                return SimpleNamespace(message={"role": "assistant", "tool_calls": [
                    tool_call("desktop_perform_action", '{"backend":"x11","action":{"type":"click","x":100,"y":100}}',
                              call_id="call-2")
                ]}, finish_reason="tool_calls")
            return SimpleNamespace(message={"role": "assistant", "content": "done"}, finish_reason="stop")

    class LocalContext:
        def remaining_seconds(self):
            return 100

    class LocalTrajectory:
        def record(self, *args, **kwargs):
            pass

        def finish(self, *args, **kwargs):
            pass

    model = LocalModel()
    async def capture(args):
        return ToolResult(True, {"width": 1280, "height": 800}, images=[image])

    async def blocked(args):
        return ToolResult(False, {"action_applied": False},
                          error=__import__("team_agent.contracts", fromlist=["ToolError"]).ToolError(
                              "GUI_REPEATED_CLICK", "No click sent"))

    registry = ToolRegistry([ToolSpec("desktop_capture_screen", "capture", {"type": "object"}, capture),
                             ToolSpec("desktop_perform_action", "action", {"type": "object"}, blocked)])
    status = await run_session(instruction="X11 task", model=model, ctx=LocalContext(), registry=registry,
                               trajectory=LocalTrajectory(), settings=AgentSettings(max_history_chars=1200),
                               x11_gui=True)
    observation = [m for m in model.requests[2] if isinstance(m.get("content"), list)
                   and m["content"][0].get("text") == "Latest desktop observation:"]
    assert status == "incomplete" and len(observation) == 1
    assert observation[0]["content"][1]["image_url"]["url"].endswith("ZmFrZQ==")


async def test_x11_recovery_filters_schema_and_rejects_repeated_pointer_response():
    image = ImageInput("image/png", "ZmFrZQ==", 1280, 800)

    class LocalModel:
        def __init__(self):
            self.requests = []
            self.schemas = []

        async def complete(self, messages, tools, force_tool=False):
            self.requests.append(messages)
            self.schemas.append(tools)
            step = len(self.requests)
            if step in {1, 2}:
                call = tool_call("desktop_perform_action", '{"backend":"x11","action":{"type":"click","x":500,"y":500}}',
                                 call_id=f"call-{step}")
                return SimpleNamespace(message={"role": "assistant", "tool_calls": [call]}, finish_reason="tool_calls")
            if step == 3:
                call = tool_call("desktop_perform_action", '{"backend":"x11","action":{"type":"key","key":"Tab"}}',
                                 call_id="call-3")
                return SimpleNamespace(message={"role": "assistant", "tool_calls": [call]}, finish_reason="tool_calls")
            return SimpleNamespace(message={"role": "assistant", "content": "done"}, finish_reason="stop")

    class LocalContext:
        def remaining_seconds(self):
            return 100

    class LocalTrajectory:
        def record(self, *args, **kwargs):
            pass

        def finish(self, *args, **kwargs):
            pass

    model = LocalModel()
    action_types = []

    async def perform(args):
        action = args["action"]
        action_types.append(action["type"])
        if action["type"] == "click":
            code = "GUI_REPEATED_TRANSITION" if action_types.count("click") == 1 else "GUI_NAVIGATION_RECOVERY_REQUIRED"
            return ToolResult(False, {"action_applied": False}, ToolError(code, "blocked"))
        return ToolResult(True, {"action_applied": True, "screen_changed": True}, images=[image])

    registry = ToolRegistry([ToolSpec("desktop_perform_action", "action", {"type": "object"}, perform)])
    status = await run_session(instruction="X11 task", model=model, ctx=LocalContext(), registry=registry,
                               trajectory=LocalTrajectory(), settings=AgentSettings(), x11_gui=True)
    second_desktop = next(s["function"]["parameters"]["properties"]["action"]
                          for s in model.schemas[1] if s["function"]["name"] == "desktop_perform_action")
    assert status == "completed" and "desktop_action_sequence" not in {
        s["function"]["name"] for s in model.schemas[1]}
    assert second_desktop["properties"]["type"]["enum"] == ["key", "scroll"]
    assert action_types == ["click", "click", "key"]


def test_x11_desktop_model_payload_is_compact_and_keeps_bounds_and_save_evidence():
    result = ToolResult(True, {"action": "click", "action_applied": True, "screen_changed": False,
                               "screen_width": 1280, "screen_height": 800, "save_confirmed": True,
                               "verification_text": "Saved", "details": {"x": 1, "y": 2, "padding": "x" * 5000}})
    payload = json.loads(_desktop_result_payload(result, "desktop_perform_action"))
    assert payload["data"]["screen_width"] == 1280 and payload["data"]["save_confirmed"] is True
    assert "details" not in payload["data"] and len(json.dumps(payload)) < 1000


def test_structured_x11_progress_keeps_multiple_page_facts_and_legacy_strings():
    notes = {}
    _merge_visual_notes(notes, {"progress": json.dumps({"source": "invoice", "page": 1, "item_id": "A"})})
    _merge_visual_notes(notes, {"progress": json.dumps({"source": "receipt", "page": 2, "accepted_quantity": 3})})
    facts = json.loads(notes["progress"])["records"]
    assert facts["invoice:1"]["item_id"] == "A"
    assert facts["receipt:2"]["accepted_quantity"] == 3
    legacy = {}
    _merge_visual_notes(legacy, {"progress": "read one page"})
    assert legacy["progress"] == "read one page"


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


def test_compaction_keeps_only_latest_desktop_image_and_preserves_document_evidence():
    base = [{"role": "system", "content": "s"}, {"role": "user", "content": "task"}]
    old = [{"role": "assistant", "tool_calls": [tool_call(call_id="old")]},
           {"role": "tool", "tool_call_id": "old", "content": "ok"},
           {"role": "user", "content": [{"type": "text", "text": "Latest desktop observation:"},
                                           {"type": "image_url", "image_url": {"url": "old"}}]},
           {"role": "user", "content": [{"type": "text", "text": "Runtime images from the preceding tools:"},
                                           {"type": "image_url", "image_url": {"url": "policy"}}]}]
    new = [{"role": "assistant", "tool_calls": [tool_call(call_id="new")]},
           {"role": "tool", "tool_call_id": "new", "content": "ok"},
           {"role": "user", "content": [{"type": "text", "text": "Latest desktop observation:"},
                                           {"type": "image_url", "image_url": {"url": "new"}}]}]
    compacted = compact_history(base + old + new, 50000)
    assert sum(m.get("content", [{}])[0].get("text") == "Latest desktop observation:"
               for m in compacted if isinstance(m.get("content"), list)) == 1
    assert any("policy" in str(m.get("content")) for m in compacted)
    assert [(m.get("role"), m.get("tool_call_id")) for m in compacted if m.get("role") == "tool"] == [
        ("tool", "old"), ("tool", "new")]


async def test_x11_recovery_allows_zoom_region_and_clears_lock_while_keeping_base_screen():
    base_img = ImageInput("image/png", "base-bytes", 1280, 800)
    zoom_img = ImageInput("image/png", "zoom-bytes", 400, 300)

    class LocalModel:
        def __init__(self):
            self.requests = []
            self.schemas = []

        async def complete(self, messages, tools, force_tool=False):
            self.requests.append(messages)
            self.schemas.append(tools)
            step = len(self.requests)
            if step == 1:
                call = tool_call("desktop_capture_screen", '{"backend":"x11"}', call_id="c1")
            elif step == 2:
                call = tool_call("desktop_perform_action", '{"backend":"x11","action":{"type":"click","x":100,"y":100}}', call_id="c2")
            elif step == 3:
                call = tool_call("desktop_zoom_region", '{"backend":"x11","x1":50,"y1":50,"x2":250,"y2":200}', call_id="c3")
            elif step == 4:
                call = tool_call("desktop_perform_action", '{"backend":"x11","action":{"type":"click","x":120,"y":110}}', call_id="c4")
            else:
                return SimpleNamespace(message={"role": "assistant", "content": "done"}, finish_reason="stop")
            return SimpleNamespace(message={"role": "assistant", "tool_calls": [call]}, finish_reason="tool_calls")

    class LocalContext:
        def remaining_seconds(self):
            return 100

    class LocalTrajectory:
        def record(self, *args, **kwargs):
            pass

        def finish(self, *args, **kwargs):
            pass

    model = LocalModel()
    clicks = 0

    async def capture(args):
        return ToolResult(True, {"width": 1280, "height": 800}, images=[base_img])

    async def perform(args):
        nonlocal clicks
        clicks += 1
        if clicks == 1:
            return ToolResult(False, {"action_applied": False}, ToolError("GUI_REPEATED_CLICK", "blocked"))
        return ToolResult(True, {"action_applied": True, "screen_changed": True}, images=[base_img])

    async def zoom(args):
        return ToolResult(True, {"crop": [50, 50, 250, 200], "scale": 2, "grid_step": 25,
                                 "screen_width": 1280, "screen_height": 800, "recovery_cleared": True},
                          images=[zoom_img])

    registry = ToolRegistry([
        ToolSpec("desktop_capture_screen", "cap", {"type": "object"}, capture),
        ToolSpec("desktop_perform_action", "act", {"type": "object"}, perform),
        ToolSpec("desktop_zoom_region", "zoom", {"type": "object"}, zoom),
    ])
    status = await run_session(instruction="X11 task", model=model, ctx=LocalContext(), registry=registry,
                               trajectory=LocalTrajectory(), settings=AgentSettings(), x11_gui=True)
    assert status == "completed"
    # During recovery (step 3), zoom MUST still be exposed
    assert "desktop_zoom_region" in {s["function"]["name"] for s in model.schemas[2]}
    # After zoom (step 4), both base screen and zoomed region are visible, and pointer click is allowed again!
    labels = [m["content"][0]["text"] for m in model.requests[3]
              if isinstance(m.get("content"), list) and m["content"]]
    assert "Latest desktop observation:" in labels and "Latest zoomed region:" in labels
    assert clicks == 2
    step4_schema = next(s["function"]["parameters"] for s in model.schemas[3]
                        if s["function"]["name"] == "desktop_perform_action")
    assert "action" not in step4_schema.get("properties", {})


async def test_invalid_arguments_on_desktop_sequence_preserves_latest_observation():
    base_img = ImageInput("image/png", "keep-me", 1280, 800)

    class LocalModel:
        def __init__(self):
            self.requests = []

        async def complete(self, messages, tools, force_tool=False):
            self.requests.append(messages)
            step = len(self.requests)
            if step == 1:
                call = tool_call("desktop_capture_screen", '{"backend":"x11"}', call_id="c1")
            elif step == 2:
                # Missing required 'actions' -> INVALID_ARGUMENTS from ToolRegistry
                call = tool_call("desktop_action_sequence", '{}', call_id="c2")
            else:
                return SimpleNamespace(message={"role": "assistant", "content": "done"}, finish_reason="stop")
            return SimpleNamespace(message={"role": "assistant", "tool_calls": [call]}, finish_reason="tool_calls")

    class LocalContext:
        def remaining_seconds(self):
            return 100

    class LocalTrajectory:
        def record(self, *args, **kwargs):
            pass

        def finish(self, *args, **kwargs):
            pass

    async def capture(args):
        return ToolResult(True, {"width": 1280, "height": 800}, images=[base_img])

    async def seq(args):
        return ToolResult(True, {"steps_completed": 1}, images=[base_img])

    registry = ToolRegistry([
        ToolSpec("desktop_capture_screen", "cap", {"type": "object"}, capture),
        ToolSpec("desktop_action_sequence", "seq", {
            "type": "object",
            "properties": {"actions": {"type": "array"}},
            "required": ["actions"],
        }, seq),
    ])
    model = LocalModel()
    status = await run_session(instruction="X11 task", model=model, ctx=LocalContext(), registry=registry,
                               trajectory=LocalTrajectory(), settings=AgentSettings(), x11_gui=True)
    assert status == "completed"
    obs = [m for m in model.requests[2] if isinstance(m.get("content"), list)
           and m["content"][0].get("text") == "Latest desktop observation:"]
    assert len(obs) == 1 and obs[0]["content"][1]["image_url"]["url"].endswith("keep-me")


async def test_screen_only_repeated_click_restricts_to_keyboard_and_zoom_then_clears():
    base_img = ImageInput("image/png", "gui-bytes", 1280, 720)

    class LocalModel:
        def __init__(self):
            self.requests = []
            self.schemas = []

        async def complete(self, messages, tools, force_tool=False):
            self.requests.append(messages)
            self.schemas.append(tools)
            step = len(self.requests)
            if step == 1:
                call = tool_call("desktop_perform_action", '{"backend":"gui_http","action":{"type":"click","x":50,"y":920}}', call_id="g1")
            elif step == 2:
                call = tool_call("desktop_perform_action", '{"backend":"gui_http","action":{"type":"key","key":"Down"}}', call_id="g2")
            else:
                return SimpleNamespace(message={"role": "assistant", "content": "done"}, finish_reason="stop")
            return SimpleNamespace(message={"role": "assistant", "tool_calls": [call]}, finish_reason="tool_calls")

    class LocalContext:
        def remaining_seconds(self):
            return 100

    class LocalTrajectory:
        def record(self, *args, **kwargs):
            pass

        def finish(self, *args, **kwargs):
            pass

    async def perform(args):
        if args["action"]["type"] == "click":
            return ToolResult(False, {"action_applied": False}, ToolError("GUI_REPEATED_CLICK", "blocked"))
        return ToolResult(True, {"action_applied": True, "screen_changed": True}, images=[base_img])

    async def zoom(args):
        return ToolResult(True, {"crop": [0, 800, 200, 1000]}, images=[base_img])

    registry = ToolRegistry([
        ToolSpec("desktop_perform_action", "act", {"type": "object"}, perform),
        ToolSpec("desktop_zoom_region", "zoom", {"type": "object"}, zoom),
    ])
    model = LocalModel()
    status = await run_session(instruction="http://gui.local:8000", model=model, ctx=LocalContext(),
                               registry=registry, trajectory=LocalTrajectory(),
                               settings=AgentSettings(), screen_only=True)
    assert status == "completed"
    # Step 2 (recovery): only key/scroll allowed, including Down/Return, and zoom stays exposed
    step2_names = {s["function"]["name"] for s in model.schemas[1]}
    assert "desktop_zoom_region" in step2_names
    step2_act = next(s["function"]["parameters"]["properties"]["action"]
                     for s in model.schemas[1] if s["function"]["name"] == "desktop_perform_action")
    assert step2_act["properties"]["type"]["enum"] == ["key", "scroll"]
    assert "Down" in step2_act["properties"]["key"]["enum"]
    assert "Return" in step2_act["properties"]["key"]["enum"]
    # Step 3 (after key changed screen): recovery lock is cleared
    step3_act = next(s["function"]["parameters"] for s in model.schemas[2]
                     if s["function"]["name"] == "desktop_perform_action")
    assert "action" not in step3_act.get("properties", {})


async def test_x11_retains_base_zoom_and_pdf_text_together():
    base_img = ImageInput("image/png", "base-bytes", 1280, 800)
    zoom_img = ImageInput("image/png", "zoom-bytes", 400, 300)

    class LocalModel:
        def __init__(self):
            self.requests = []

        async def complete(self, messages, tools, force_tool=False):
            self.requests.append(messages)
            step = len(self.requests)
            if step == 1:
                call = tool_call("doc_read_pdf", '{}', call_id="c1")
            elif step == 2:
                call = tool_call("desktop_capture_screen", '{"backend":"x11"}', call_id="c2")
            elif step == 3:
                call = tool_call("desktop_zoom_region", '{"backend":"x11","x1":0,"y1":0,"x2":300,"y2":300}', call_id="c3")
            else:
                return SimpleNamespace(message={"role": "assistant", "content": "done"}, finish_reason="stop")
            return SimpleNamespace(message={"role": "assistant", "tool_calls": [call]}, finish_reason="tool_calls")

    class LocalContext:
        def remaining_seconds(self):
            return 100

    class LocalTrajectory:
        def record(self, *args, **kwargs):
            pass

        def finish(self, *args, **kwargs):
            pass

    async def read_pdf(args):
        return ToolResult(True, {"text": "POLICY " + "x" * 3500, "unread_count": 0})

    async def capture(args):
        return ToolResult(True, {"width": 1280, "height": 800}, images=[base_img])

    async def zoom(args):
        return ToolResult(True, {"crop": [0, 0, 300, 300]}, images=[zoom_img])

    registry = ToolRegistry([
        ToolSpec("doc_read_pdf", "pdf", {"type": "object"}, read_pdf),
        ToolSpec("desktop_capture_screen", "cap", {"type": "object"}, capture),
        ToolSpec("desktop_zoom_region", "zoom", {"type": "object"}, zoom),
    ])
    model = LocalModel()
    status = await run_session(instruction="X11 task", model=model, ctx=LocalContext(), registry=registry,
                               trajectory=LocalTrajectory(), settings=AgentSettings(), x11_gui=True)
    assert status == "completed"
    labels = [m["content"][0]["text"] for m in model.requests[3]
              if isinstance(m.get("content"), list) and m["content"]]
    assert "Latest desktop observation:" in labels and "Latest zoomed region:" in labels
    assert any("POLICY " in str(m.get("content")) for m in model.requests[3])


async def test_desktop_length_truncation_retries_and_trims_parallel_desktop_calls():
    base_img = ImageInput("image/png", "img", 1280, 720)
    calls_made = []

    class LocalModel:
        def __init__(self):
            self.requests = []

        async def complete(self, messages, tools, force_tool=False):
            self.requests.append(messages)
            step = len(self.requests)
            if step == 1:
                return SimpleNamespace(message={"role": "assistant", "tool_calls": [
                    tool_call("desktop_capture_screen", '{"backend":"gui_http"}', call_id="c1"),
                    tool_call("desktop_perform_action", '{"backend":"gui_http","action":{"type":"click","x":1,"y":1}}', call_id="c2"),
                ]}, finish_reason="tool_calls")
            if step == 2:
                return SimpleNamespace(message={"role": "assistant", "content": ""}, finish_reason="length")
            return SimpleNamespace(message={"role": "assistant", "content": "done"}, finish_reason="stop")

    class LocalContext:
        def remaining_seconds(self):
            return 100

    class LocalTrajectory:
        def record(self, *args, **kwargs):
            pass

        def finish(self, *args, **kwargs):
            pass

    async def capture(args):
        calls_made.append("capture")
        return ToolResult(True, {"width": 1280, "height": 720}, images=[base_img])

    async def perform(args):
        calls_made.append("perform")
        return ToolResult(True, {"action_applied": True, "screen_changed": True}, images=[base_img])

    registry = ToolRegistry([
        ToolSpec("desktop_capture_screen", "cap", {"type": "object"}, capture),
        ToolSpec("desktop_perform_action", "act", {"type": "object"}, perform),
    ])
    model = LocalModel()
    status = await run_session(instruction="http://gui.local:8000", model=model, ctx=LocalContext(),
                               registry=registry, trajectory=LocalTrajectory(),
                               settings=AgentSettings(), screen_only=True)
    assert status == "completed"
    # Second parallel desktop call was trimmed cleanly
    assert calls_made == ["capture"]
    # Truncation nudge was appended before step 3
    assert "bị cắt do vượt giới hạn độ dài" in str(model.requests[2][-1]["content"])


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

