"""Is the minute tick still running? It drives every lesson, so its silence must reach a human.

Each finished `schedule_tick` records its time in Redis. The bot, a process apart from the scheduler
and the workers, checks that time and alerts the admin when it goes stale. The scheduler's container
healthcheck reads the same value:

    python -m english_agent.watchdog 300   # exit 0 if a tick finished in the last 300 s
"""

from __future__ import annotations

import asyncio
import logging
import sys
import time
from collections.abc import Callable
from typing import Protocol

from redis import Redis as SyncRedis
from redis.asyncio import Redis
from redis.exceptions import RedisError

from english_agent.config import get_settings

log = logging.getLogger(__name__)

TICK_KEY = "ops:last_tick"
TICK_STALE_SECONDS = 300
CHECK_EVERY_SECONDS = 60


class TickClock(Protocol):
    async def mark(self, at: float) -> None: ...

    async def last(self) -> float | None: ...


class AlertSink(Protocol):
    async def alert(self, kind: str, text: str) -> None: ...


class RedisTickClock:
    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    async def mark(self, at: float) -> None:
        await self._redis.set(TICK_KEY, str(at))

    async def last(self) -> float | None:
        value = await self._redis.get(TICK_KEY)
        return None if value is None else float(value)


async def check_tick(
    clock: TickClock, alerts: AlertSink, started: float, now: float, stale: float = TICK_STALE_SECONDS
) -> bool:
    """True while ticks are fresh; a fresh start gets `stale` seconds to see its first tick."""
    try:
        last = await clock.last()
    except RedisError as error:
        await alerts.alert("scheduler watchdog", f"cannot read the last tick: {error}")
        return False
    age = now - (last if last is not None else started)
    if age < stale:
        return True
    await alerts.alert("scheduler stopped", f"no finished schedule_tick for {age:.0f} s: lessons are not going out")
    return False


async def watch_ticks(
    clock: TickClock,
    alerts: AlertSink,
    *,
    interval: float = CHECK_EVERY_SECONDS,
    wall_clock: Callable[[], float] = time.time,
) -> None:
    """Check the tick every `interval` seconds until cancelled."""
    started = wall_clock()
    while True:
        await asyncio.sleep(interval)
        await check_tick(clock, alerts, started, wall_clock())


def main(argv: list[str]) -> int:
    max_age = float(argv[1]) if len(argv) > 1 else TICK_STALE_SECONDS
    url = get_settings().redis_url.get_secret_value()
    if not url:
        return 1
    try:
        value = SyncRedis.from_url(url, decode_responses=True).get(TICK_KEY)
    except RedisError:
        return 1
    return 0 if isinstance(value, str) and time.time() - float(value) < max_age else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
