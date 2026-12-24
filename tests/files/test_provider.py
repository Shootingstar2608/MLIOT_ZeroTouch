"""Registration and actual tool round trips through the unchanged core registry."""
import json

import openpyxl

from team_agent.files import build_tools
from team_agent.registry import ToolRegistry, build_registry


def test_registration_has_no_side_effects(task_ctx):
    tools = build_tools(task_ctx)
    assert {tool.name for tool in tools} == {
        "file_inspect_workbook", "file_write_output", "file_run_operation",
    }
    assert not task_ctx.commands
    registry = build_registry(task_ctx)
    names = {schema["function"]["name"] for schema in registry.schemas()}
    assert {tool.name for tool in tools} | {"core_run_shell"} <= names
    assert not task_ctx.commands


async def test_registry_rejects_bad_schema_before_running(task_ctx):
    registry = ToolRegistry(build_tools(task_ctx))
    for tool, args in [
        ("file_inspect_workbook", {"path": "/app/files/a.xlsx", "max_rows": 1000}),
        ("file_write_output", {"path": "/app/output/x.json", "format_name": "executable",
                               "data": {}}),
        ("file_run_operation", {"operation": "delete", "arguments": {"path": "/app/files/x"}}),
        ("file_run_operation", {"operation": "read_text", "arguments": {
            "path": "/app/files/x", "extra": True}}),
    ]:
        result = await registry.invoke(tool, json.dumps(args), task_ctx)
        assert not result.ok and result.error.code == "INVALID_ARGUMENTS"
    assert not task_ctx.commands


async def test_registry_output_round_trip_and_task_error(task_ctx):
    registry = build_registry(task_ctx)
    content = {"id": "0001", "message": "Việt Nam", "count": 0, "missing": None}
    result = await registry.invoke("file_write_output", json.dumps({
        "path": "/app/output/result.json", "format_name": "json", "data": content,
    }), task_ctx)
    assert result.ok and result.data["validation"]["readable"]
    assert json.loads((task_ctx.root / "output/result.json").read_text()) == content
    observation = await registry.invoke("file_run_operation", json.dumps({
        "operation": "read_text", "arguments": {"path": "/app/output/result.json"},
    }), task_ctx)
    assert observation.ok and json.loads(observation.data["text"]) == content
    failure = await registry.invoke("file_run_operation", json.dumps({
        "operation": "read_text", "arguments": {"path": "/app/files/missing.txt"},
    }), task_ctx)
    assert not failure.ok and failure.error.code == "TOOL_ERROR"


async def test_registry_workbook_inspection(task_ctx):
    workbook = openpyxl.Workbook()
    workbook.active["A1"] = "0001"
    workbook.save(task_ctx.root / "files/data.xlsx")
    workbook.close()
    registry = ToolRegistry(build_tools(task_ctx))
    result = await registry.invoke("file_inspect_workbook", json.dumps({
        "path": "/app/files/data.xlsx", "sheet": "Sheet", "cell_range": "A1:A1",
    }), task_ctx)
    assert result.ok and result.data["sheets"][0]["preview"] == [["0001"]]


async def test_controller_executes_data_tool_and_observes_artifact(task_ctx, tmp_path):
    """Stub model drives the real session and registry, without gateway requests."""
    from types import SimpleNamespace

    from team_agent.config import AgentSettings
    from team_agent.session import run_session
    from team_agent.trajectory import Trajectory

    data = {"product": "0001", "quantity": 0}

    class StubModel:
        def __init__(self):
            self.calls = 0

        async def complete(self, messages, tools, *, force_tool=False):
            self.calls += 1
            if self.calls == 1:
                assert force_tool
                assert any(tool["function"]["name"] == "file_write_output" for tool in tools)
                return SimpleNamespace(
                    finish_reason="tool_calls",
                    message={"role": "assistant", "tool_calls": [{
                        "id": "write-1", "type": "function", "function": {
                            "name": "file_write_output",
                            "arguments": json.dumps({
                                "path": "/app/output/result.json",
                                "format_name": "json", "data": data,
                            }),
                        },
                    }]},
                )
            observation = json.loads(messages[-1]["content"])
            assert messages[-1]["tool_call_id"] == "write-1"
            assert observation["ok"] and observation["data"]["validation"]["readable"]
            return SimpleNamespace(finish_reason="stop", message={
                "role": "assistant", "content": "done",
            })

    trajectory = Trajectory(tmp_path / "logs")
    model = StubModel()
    status = await run_session(
        instruction="Write the requested JSON data in the output directory.",
        model=model, ctx=task_ctx, registry=build_registry(task_ctx),
        trajectory=trajectory, settings=AgentSettings(),
    )
    assert status == "completed" and model.calls == 2
    assert json.loads((task_ctx.root / "output/result.json").read_text()) == data
    assert json.loads((tmp_path / "logs/trajectory.json").read_text())["status"] == "completed"
