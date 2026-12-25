"""Spread the swarm's workload across many API keys / endpoints.

Each provider gets a pool. Requests rotate round-robin across healthy keys, each key has
its own rate limit, and keys that get rate-limited (429) or rejected (401/403) are rested
automatically. When every key is exhausted the caller gets None and the agent simply
becomes less confident: an empty pool never makes the colony more reckless."""
from __future__ import annotations

import time
from dataclasses import dataclass, field


@dataclass
class KeyState:
    key: str
    rps: float
    tokens: float = 1.0
    last_refill: float = field(default_factory=time.monotonic)
    cooldown_until: float = 0.0
    failures: int = 0
    calls: int = 0
    errors: int = 0

    def __post_init__(self):
        self.tokens = max(1.0, self.rps)   # start with a full bucket

    def refill(self, now: float) -> None:
        self.tokens = min(max(1.0, self.rps), self.tokens + (now - self.last_refill) * self.rps)
        self.last_refill = now


class KeyPool:
    def __init__(self, name: str, keys: list[str], rps: float = 5.0):
        self.name = name
        self.keys = [KeyState(k, rps) for k in dict.fromkeys(k.strip() for k in keys) if k]
        self._i = 0

    @classmethod
    def from_csv(cls, name: str, *csvs: str, rps: float = 5.0) -> "KeyPool":
        keys = []
        for c in csvs:
            keys += [k for k in (c or "").replace("\n", ",").split(",") if k.strip()]
        return cls(name, keys, rps)

    def __len__(self) -> int:
        return len(self.keys)

    def acquire(self) -> str | None:
        now = time.monotonic()
        for _ in range(len(self.keys)):
            ks = self.keys[self._i % len(self.keys)]
            self._i += 1
            if now < ks.cooldown_until:
                continue
            ks.refill(now)
            if ks.tokens >= 1.0:
                ks.tokens -= 1.0
                ks.calls += 1
                return ks.key
        return None

    def report(self, key: str, status: int | None) -> None:
        """status: HTTP status, or None for a network error."""
        ks = next((k for k in self.keys if k.key == key), None)
        if ks is None:
            return
        if status is not None and status < 400:
            ks.failures = 0
            return
        ks.errors += 1
        ks.failures += 1
        if status in (401, 402, 403):
            ks.cooldown_until = time.monotonic() + 3600          # bad / exhausted key
        elif status == 429:
            ks.cooldown_until = time.monotonic() + min(600, 15 * 2 ** ks.failures)
        else:
            ks.cooldown_until = time.monotonic() + min(120, 2 * 2 ** ks.failures)

    def stats(self) -> dict:
        now = time.monotonic()
        return {"keys": len(self.keys),
                "healthy": sum(1 for k in self.keys if now >= k.cooldown_until),
                "calls": sum(k.calls for k in self.keys),
                "errors": sum(k.errors for k in self.keys)}
