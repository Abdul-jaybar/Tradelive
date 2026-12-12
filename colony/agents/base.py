from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from ..market import TokenState
from ..models import Vote

if TYPE_CHECKING:
    from ..colony import Colony


class Agent:
    role = "agent"

    def __init__(self, colony: "Colony", name: str | None = None):
        self.colony = colony
        self.name = name or self.role
        self.log = logging.getLogger(self.name)

    @property
    def cfg(self):
        return self.colony.cfg

    @property
    def market(self):
        return self.colony.market

    def now(self) -> float:
        return self.colony.clock.now()


class Analyst(Agent):
    """An agent that votes on whether the colony should buy a token."""

    can_veto = False

    async def evaluate(self, token: TokenState) -> Vote:  # pragma: no cover
        raise NotImplementedError

    def abstain(self, why: str) -> Vote:
        return Vote(self.name, 0.0, 0.0, reasons=[why])


def ramp(x: float, lo: float, hi: float) -> float:
    """Linear map of x from [lo, hi] onto [0, 1], clamped."""
    if hi == lo:
        return 1.0 if x >= hi else 0.0
    return max(0.0, min(1.0, (x - lo) / (hi - lo)))
