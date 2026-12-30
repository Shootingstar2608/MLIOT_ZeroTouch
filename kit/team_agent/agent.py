"""Harbor entry point: team_agent.agent:TeamAgent (owner A)."""
from __future__ import annotations

import asyncio
import os
import re

from harbor.agents.base import AgentCapabilities, BaseAgent
from harbor.agents.agent_auth_resolution import ModelConnectionSpec, ProviderAccess
from harbor.models.agent.context import AgentContext
from harbor.models.model_api_format import ModelApiFormat

from . import __version__
from .budget import TaskBudget
from .config import AgentSettings, parse_models
from .environment_adapter import HarborToolContext
from .files.spreadsheets import workbook_edit_paths
from .model_client import VNPTModelClient
from .registry import build_registry
from .session import run_session
from .trajectory import Trajectory


def _supports_sales_report(instruction: str) -> bool:
    text = instruction.casefold()
    if ("quy ước báo cáo doanh số" not in text or "đây là việc tra cứu" not in text
            or "/app/output/" not in text or not re.search(r"https?://\S+/admin\b", text)):
        return False
    questions = re.findall(r"(?m)^\s*\d+\.\s+([^\n]+)", text)
    supported = r"bán chạy nhất|bao nhiêu đơn đã giao|tổng mua.*vượt|doanh số thuần.*tháng\s+\d{1,2}/\d{4}"
    return bool(questions) and all(re.search(supported, question) for question in questions)


def _uses_screen_only(instruction: str) -> bool:
    text = instruction.casefold()
    forbidden = any(path in text for path in ("/app/files/", "/app/inputs/", "http://mail.local", "http://shop.local"))
    if forbidden:
        return False
    return "http://gui.local:8000" in text


def _uses_x11_gui(instruction: str) -> bool:
    text = instruction.casefold()
    explicit_x11 = any(marker in text for marker in (
        "display=:99", "display :99", "backend x11", "x11 display",
    )) or ("xvfb" in text and "xdotool" in text)
    return (explicit_x11 and not _uses_screen_only(instruction)
            and not any(url in text for url in ("http://", "https://")))


class TeamAgent(BaseAgent):
    # The same Harbor connection-override mechanism as the kit example, narrowed
    # to Chat Completions. Importing an unrelated built-in agent is unnecessary.
    MODEL_CONNECTION = ModelConnectionSpec(
        base_url_destination_names={"default": None},
        agent_provider_access=ProviderAccess(api_key_candidate_names=["VNPTAI_API_KEY"]),
        supported_api_formats=[ModelApiFormat.OPENAI_CHAT_COMPLETIONS],
    )
    capabilities = AgentCapabilities(base_url=True)

    @staticmethod
    def name() -> str:
        return "vnpt-team-agent"

    def version(self) -> str:
        return __version__

    async def setup(self, environment) -> None:
        # No downloads, host task reads, or modifications to task configuration.
        return None

    async def run(self, instruction: str, environment, context: AgentContext) -> None:
        connection = self.model_connection
        trajectory = Trajectory(self.logs_dir, secrets=(connection.api_key or "",))
        model = None
        try:
            models = parse_models(os.environ.get("VNPTAI_MODELS", ""))
            settings = AgentSettings()
            budget = TaskBudget(settings.task_timeout_sec, settings.finalization_reserve_sec)
            model = VNPTModelClient(
                base_url=connection.resolved_base_url or "", api_key=connection.api_key or "",
                models=models, budget=budget, settings=settings, trajectory=trajectory)
            ctx = HarborToolContext(environment=environment, budget=budget,
                                   model=model, scratch_dir=self.logs_dir / "scratch")
            sales_report = _supports_sales_report(instruction)
            screen_only = _uses_screen_only(instruction)
            x11_gui = _uses_x11_gui(instruction)
            workbook_edit = workbook_edit_paths(instruction)
            status = await run_session(instruction=instruction, model=model, ctx=ctx,
                                       registry=build_registry(ctx, sales_report=sales_report, screen_only=screen_only,
                                                               x11_gui=x11_gui, instruction=instruction,
                                                               workbook_edit=workbook_edit is not None),
                                       trajectory=trajectory, settings=settings,
                                       sales_report=sales_report, screen_only=screen_only, x11_gui=x11_gui,
                                       workbook_edit=workbook_edit)
            context.metadata = {**(context.metadata or {}), "session_status": status}
        except BaseException as exc:
            trajectory.finish("cancelled" if isinstance(exc, asyncio.CancelledError)
                              else "error", error_type=type(exc).__name__)
            raise
        finally:
            usage = trajectory.usage
            context.n_input_tokens = usage["prompt_tokens"]
            context.n_output_tokens = usage["completion_tokens"]
            if model is not None:
                try:
                    async with asyncio.timeout(5):
                        await model.close()
                except Exception as exc:
                    trajectory.record("cleanup_warning", error_type=type(exc).__name__)
