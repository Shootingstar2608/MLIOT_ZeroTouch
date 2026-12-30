"""Exercise runtime gateway routing without a real API key or network."""
import asyncio
import json

import httpx
import pytest
from openai import AsyncOpenAI

from team_agent.budget import TaskBudget
from team_agent.config import AgentSettings
from team_agent.model_client import VNPTModelClient
from team_agent.trajectory import Trajectory


@pytest.mark.parametrize('gateway', ['https://btc-proxy.example:8443/proxy/v1', 'http://model-gateway:8080/v1'])
def test_runtime_gateway_is_used_without_replacing_host_or_path(tmp_path, gateway):
    async def run():
        calls = []
        async def respond(request):
            calls.append(request)
            return httpx.Response(200, json={
                'id':'response-test', 'object':'chat.completion', 'created':0,
                'model':'vnptai-hackathon-2026/v-swift',
                'choices':[{'index':0,'message':{'role':'assistant','content':'ok'},'finish_reason':'stop'}],
                'usage':{'prompt_tokens':2,'completion_tokens':1,'total_tokens':3}})
        sdk = AsyncOpenAI(base_url=gateway, api_key='test-key',
                          http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)))
        model = VNPTModelClient(base_url=gateway, api_key='test-key',
            models=('vnptai-hackathon-2026/v-swift',), budget=TaskBudget(570,10),
            settings=AgentSettings(), trajectory=Trajectory(tmp_path), client=sdk)
        try:
            await model.complete([{'role':'user','content':'hello'}])
            assert str(calls[0].url)==gateway+'/chat/completions'
            assert json.loads(calls[0].content)['model']=='vnptai-hackathon-2026/v-swift'
            with pytest.raises(ValueError, match='not supplied'):
                await model.complete([],model_name='vnptai-hackathon-2026/v-pro')
            assert len(calls)==1
        finally:
            await model.close()
    asyncio.run(run())
