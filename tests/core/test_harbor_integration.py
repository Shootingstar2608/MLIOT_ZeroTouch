"""Real Harbor 0.27 classes with fake task environment and mock HTTP gateway."""
import inspect
import json

from harbor.agents.base import BaseAgent
from harbor.models.agent.context import AgentContext
import pytest

import team_agent.agent as entry
from team_agent.agent import TeamAgent
from team_agent.contracts import ToolResult
from team_agent.model_client import VNPTModelClient
from team_agent.registry import build_registry

from conftest import BASE_URL, MODEL, reply, tool_call


def make_agent(tmp_path):
    return TeamAgent(
        logs_dir=tmp_path, model_name=f"openai/{MODEL}", base_url=BASE_URL,
        model_api_key_name="VNPTAI_API_KEY", model_api_format="openai_chat_completions",
        extra_env={"VNPTAI_API_KEY": "unit-test-key"})


def test_harbor_can_instantiate_agent_and_resolve_explicit_connection(tmp_path):
    assert issubclass(TeamAgent, BaseAgent) and not inspect.isabstract(TeamAgent)
    agent = make_agent(tmp_path)
    assert agent.model_connection.resolved_base_url.rstrip('/') == BASE_URL
    assert agent.model_connection.api_key == "unit-test-key"
    assert agent.model_connection.model_id == MODEL
    assert agent.to_agent_info().name == "vnpt-team-agent"


def test_sales_route_requires_supported_read_only_report():
    introduction = (
        "Tra cứu http://shop.local:8080/admin theo Quy ước báo cáo doanh số. "
        "Đây là việc tra cứu. Ghi /app/output/answer.json.\n"
    )
    assert entry._supports_sales_report(introduction + "1. Doanh số thuần tháng 09/2026 là bao nhiêu?")
    assert not entry._supports_sales_report(introduction + "1. Tháng nào có doanh số thuần cao nhất?")
    assert not entry._supports_sales_report("Tra thông tin từ bảng tính.")


def test_screen_only_route_keeps_gui_tasks_with_explicit_local_documents():
    prompt = "Dùng http://gui.local:8000/v1/screenshot và /v1/action để điều khiển màn hình."
    assert entry._uses_screen_only(prompt)
    assert entry._uses_screen_only(prompt + " Đọc dữ liệu /app/files/quy_che.pdf.")
    assert entry._uses_screen_only("Màn hình DISPLAY=:99, dùng chuột và bàn phím.")
    assert not entry._uses_screen_only("Đọc bảng Excel /app/files/data.xlsx")
    names = {spec["function"]["name"] for spec in build_registry(object(), screen_only=True).schemas()}
    assert names == {"desktop_capture_screen", "desktop_perform_action", "file_write_output"}


def test_workbook_edit_route_only_exposes_relevant_tools():
    prompt = "Edit `/app/files/data.xlsx`. Do not add sheets. Save to `/app/output/data.xlsx`."
    assert entry.workbook_edit_paths(prompt) == ("/app/files/data.xlsx", "/app/output/data.xlsx")
    assert entry.workbook_edit_paths(prompt + " Apply `/app/files/policy.pdf`.") is None
    assert entry.workbook_edit_paths(prompt + " Also open `/app/files/other.xlsx`.") is None
    names = {spec["function"]["name"] for spec in build_registry(object(), workbook_edit=True).schemas()}
    assert names == {"core_run_shell", "file_inspect_workbook", "file_write_output"}


async def test_real_harbor_entry_point_updates_agent_context(model_factory, environment, tmp_path, monkeypatch):
    parts = model_factory([reply(calls=[tool_call()], finish="tool_calls"), reply("done")])
    sdk = parts[0]._client
    monkeypatch.setenv("VNPTAI_MODELS", MODEL)
    monkeypatch.setattr(entry, 'VNPTModelClient', lambda **kw: VNPTModelClient(**kw, client=sdk))
    agent = make_agent(tmp_path / 'harbor')
    context = AgentContext()
    await agent.setup(environment)
    await agent.run("Do a runtime task", environment, context)
    assert context.n_input_tokens == 20 and context.n_output_tokens == 10
    assert context.metadata["session_status"] == "completed"
    trace = json.loads((tmp_path / 'harbor/trajectory.json').read_text())
    assert trace['status'] == 'completed'
    assert 'unit-test-key' not in json.dumps(trace)
    assert environment.commands == [('printf hello', 30)]


async def test_invalid_configuration_still_leaves_a_trajectory(tmp_path, environment, monkeypatch):
    monkeypatch.setenv("VNPTAI_MODELS", "other-provider/model")
    agent = make_agent(tmp_path)
    with pytest.raises(ValueError):
        await agent.run("task", environment, AgentContext())
    assert json.loads((tmp_path/'trajectory.json').read_text())['status'] == 'error'


def test_all_provider_exports_compose_without_tools_running(environment):
    # Providers must not execute commands or use models during registration.
    class Context:
        def remaining_seconds(self):
            return 10
    registry = build_registry(Context())
    schemas = registry.schemas()
    assert 'core_run_shell' in {schema['function']['name'] for schema in schemas}
    assert not environment.commands
