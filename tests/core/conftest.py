"""A's offline fixtures. No task files, Docker or API keys are needed."""
from types import SimpleNamespace

import httpx
from openai import AsyncOpenAI
import pytest

from team_agent.budget import TaskBudget
from team_agent.config import AgentSettings
from team_agent.model_client import VNPTModelClient
from team_agent.trajectory import Trajectory

MODEL = "vnptai-hackathon-2026/v-swift"
BASE_URL = "https://api.genai.vnpt.vn/llm/v1"


def reply(content=None, calls=None, finish="stop", response_id="test-response"):
    return {"id": response_id, "object": "chat.completion", "created": 0,
            "model": MODEL, "choices": [{"index": 0, "finish_reason": finish,
             "message": {"role": "assistant", "content": content,
                         **({"tool_calls": calls} if calls else {})}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}


def tool_call(name="core_run_shell", arguments='{"command":"printf hello"}', call_id="call-1"):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": arguments}}


class FakeEnvironment:
    def __init__(self):
        self.commands = []
        self.transfers = []

    async def exec(self, *, command, timeout_sec):
        self.commands.append((command, timeout_sec))
        return SimpleNamespace(return_code=0, stdout="hello", stderr=None)

    async def upload_file(self, **kwargs):
        self.transfers.append(("upload", kwargs))

    async def download_file(self, **kwargs):
        self.transfers.append(("download", kwargs))


@pytest.fixture
def environment():
    return FakeEnvironment()


@pytest.fixture
def model_factory(tmp_path):
    def make(responses, *, settings=None, name="task", clock=None):
        requests = []
        pending = iter(responses)

        async def respond(request):
            import json
            requests.append(json.loads(request.content))
            result = next(pending)
            if isinstance(result, Exception):
                raise result
            if isinstance(result, tuple):
                status, body, *headers = result
                return httpx.Response(status, json=body, headers=headers[0] if headers else None)
            return httpx.Response(200, json=result)

        settings = settings or AgentSettings()
        budget = TaskBudget(settings.task_timeout_sec, settings.finalization_reserve_sec,
                            **({"clock": clock} if clock else {}))
        trajectory = Trajectory(tmp_path / name, secrets=("unit-test-key",))
        sdk = AsyncOpenAI(base_url=BASE_URL, api_key="unit-test-key", max_retries=0,
                          http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)))
        model = VNPTModelClient(base_url=BASE_URL, api_key="unit-test-key", models=(MODEL,),
                                budget=budget, settings=settings, trajectory=trajectory, client=sdk)
        return model, budget, trajectory, requests, settings
    return make

