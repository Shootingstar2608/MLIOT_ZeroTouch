import pytest

from team_agent.contracts import BudgetExceeded
from team_agent.gateway_pacing import GatewayPacer, gateway_pacer


async def test_shared_cooldown_respects_task_deadline_and_reduces_gap_after_success(monkeypatch):
    import team_agent.gateway_pacing as pacing
    sleeps = []
    monkeypatch.setattr(pacing, 'monotonic', lambda: 100)
    async def sleep(delay): sleeps.append(delay)
    monkeypatch.setattr(pacing.asyncio, 'sleep', sleep)
    pacer = GatewayPacer()
    pacer.limited(15)
    await pacer.wait(lambda: 30)
    assert sleeps == [15]
    gap = pacer.gap
    pacer.succeeded()
    assert pacer.gap < gap
    with pytest.raises(BudgetExceeded, match='cooldown'):
        await pacer.wait(lambda: 1)


def test_same_key_shares_pacing_across_model_clients():
    assert gateway_pacer('https://example.invalid', 'test-key') is gateway_pacer('https://example.invalid', 'test-key')
    assert gateway_pacer('https://example.invalid', 'other-key') is not gateway_pacer('https://example.invalid', 'test-key')
