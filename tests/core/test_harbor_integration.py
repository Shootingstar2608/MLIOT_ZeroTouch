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


def test_screen_only_route_has_gui_and_report_tools_without_routing_mixed_tasks():
    prompt = "Dùng http://gui.local:8000/v1/screenshot và /v1/action để điều khiển màn hình."
    assert entry._uses_screen_only(prompt)
    assert not entry._uses_screen_only(prompt + " Đọc dữ liệu /app/files/quy_che.pdf.")
    procurement = (
        "Mở hộp thư trên Chromium (http://gui.local:8000) đọc Quy chế mua sắm (PDF) và báo giá. "
        "Trả lời 1 thư tờ trình với Nhà cung cấp đề xuất, Tổng giá trị, Báo giá bị loại; "
        "ghi /app/output/answer.json."
    )
    assert entry._uses_screen_only(procurement)
    assert not entry._uses_screen_only(procurement + " Đọc http://mail.local:8080/api.")
    names = {spec["function"]["name"] for spec in build_registry(object(), screen_only=True).schemas()}
    assert names == {
        "desktop_capture_screen", "desktop_perform_action", "desktop_action_sequence",
        "desktop_zoom_region", "desktop_calculate", "file_write_output",
    }


def test_x11_route_is_explicit_and_limits_tools_to_instruction_files():
    prompt = "Use the X11 display :99 to review /app/files/quy_che_quy_tien.pdf and save /app/output/answer.json."
    assert entry._uses_x11_gui(prompt)
    names = {spec["function"]["name"] for spec in build_registry(
        object(), x11_gui=True, instruction=prompt).schemas()}
    assert names == {
        "desktop_capture_screen", "desktop_perform_action", "desktop_action_sequence",
        "desktop_zoom_region", "desktop_calculate", "doc_read_pdf", "file_write_output",
    }
    viewer = "Use the X11 display :99 to inspect the invoice viewer. Output is prohibited under /app/output/."
    assert entry._uses_x11_gui(viewer)
    viewer_names = {spec["function"]["name"] for spec in build_registry(
        object(), x11_gui=True, instruction=viewer).schemas()}
    assert viewer_names == {
        "desktop_capture_screen", "desktop_perform_action", "desktop_action_sequence",
        "desktop_zoom_region", "desktop_calculate",
    }
    assert not entry._uses_x11_gui("Use http://gui.local:8000/v1/screenshot and /v1/action.")


def test_screen_only_routes_any_gui_http_task_without_keywords():
    generic = "Mở http://gui.local:8000 để xử lý yêu cầu nội bộ và ghi /app/output/answer.json."
    assert entry._uses_screen_only(generic)
    assert not entry._uses_screen_only(generic + " Tham khảo /app/inputs/data.xlsx.")
    assert not entry._uses_screen_only(generic + " Đọc http://shop.local:8080/api.")


def test_general_desktop_calculator_is_available_on_all_x11_and_screen_only_routes():
    for kwargs in (
        {"screen_only": True, "instruction": "http://gui.local:8000"},
        {"x11_gui": True, "instruction": "Use X11 display :99 to inspect an invoice form."},
    ):
        names = {spec["function"]["name"] for spec in build_registry(object(), **kwargs).schemas()}
        assert "desktop_calculate" in names
        assert "desktop_zoom_region" in names
        assert "desktop_reconcile_invoice" not in names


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
