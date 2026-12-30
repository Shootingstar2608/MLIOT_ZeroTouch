"""Coordinate VNPT request cooldowns across tasks in the same worker process."""
import asyncio
from hashlib import sha256
from time import monotonic

from .contracts import BudgetExceeded


class GatewayPacer:
    def __init__(self):
        self.next_allowed = 0.0
        self.gap = 0.0

    async def wait(self, remaining_seconds):
        now = monotonic()
        delay = max(0.0, self.next_allowed - now)
        if delay + 2 >= remaining_seconds():
            raise BudgetExceeded('Gateway cooldown exceeds remaining task budget')
        self.next_allowed = max(now, self.next_allowed) + self.gap
        if delay:
            await asyncio.sleep(delay)

    def limited(self, delay):
        self.gap = min(5.0, max(0.5, self.gap * 1.5))
        self.next_allowed = max(self.next_allowed, monotonic() + delay)

    def succeeded(self):
        self.gap *= 0.5


_PACERS = {}


def gateway_pacer(base_url, key):
    # Never retain or log the gateway credential itself.
    identity = sha256((base_url + '\0' + key).encode()).digest()
    if identity not in _PACERS:
        _PACERS[identity] = GatewayPacer()
    return _PACERS[identity]
