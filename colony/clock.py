import time


class Clock:
    """Real wall clock, or a simulated clock driven by feed timestamps."""

    def __init__(self, simulated: bool = False):
        self.simulated = simulated
        self._t = 0.0

    def now(self) -> float:
        return self._t if self.simulated else time.time()

    def advance_to(self, t: float) -> None:
        if self.simulated and t > self._t:
            self._t = t
