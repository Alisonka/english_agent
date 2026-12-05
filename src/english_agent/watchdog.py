"""Is the minute tick still running? It drives every lesson, so its silence must reach a human.

Each finished `schedule_tick` records its time in Redis. The bot, a process apart from the scheduler
and the workers, checks that time and alerts the admin when it goes stale. The scheduler's container
healthcheck reads the same value:

    python -m english_agent.watchdog 300   # exit 0 if a tick finished in the last 300 s

The database backup is watched the same way: `scripts/pg_backup.sh` records the time of each backup
that was dumped, checked and copied, and the bot alerts when the newest one is older than
BACKUP_STALE_HOURS (or none was ever made): a backup that silently stopped is found on the day it
is needed otherwise.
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
BACKUP_KEY = "ops:last_backup"  # set by scripts/pg_backup.sh
BACKUP_CHECK_EVERY_SECONDS = 6 * 3600  # a stale backup is said four times a day, not every minute


class TickClock(Protocol):
    async def mark(self, at: float) -> None: ...

    async def last(self) -> float | None: ...


class AlertSink(Protocol):
    async def alert(self, kind: str, text: str) -> None: ...


class RedisTickClock:
    """The time of the last finished tick (or, with `BACKUP_KEY`, of the last good backup) in Redis."""

    def __init__(self, redis: Redis, key: str = TICK_KEY) -> None:
        self._redis, self._key = redis, key

    async def mark(self, at: float) -> None:
        await self._redis.set(self._key, str(at))

    async def last(self) -> float | None:
        value = await self._redis.get(self._key)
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


async def check_backup(clock: TickClock, alerts: AlertSink, now: float, stale_hours: float) -> bool:
    """True while the newest database backup is fresh; a stale one, or none on record, is an alert."""
    try:
        last = await clock.last()
    except RedisError:
        return True  # an unreachable Redis is the tick watchdog's alert, once
    if last is None:
        await alerts.alert(
            "no database backup", "no backup on record: install the timer of deploy/systemd (README, Backups)"
        )
        return False
    age_hours = (now - last) / 3600
    if age_hours < stale_hours:
        return True
    await alerts.alert(
        "database backup stale", f"the newest backup is {age_hours:.0f} h old: check scripts/pg_backup.sh and its timer"
    )
    return False


async def watch_backups(
    clock: TickClock,
    alerts: AlertSink,
    *,
    stale_hours: float,
    interval: float = BACKUP_CHECK_EVERY_SECONDS,
    wall_clock: Callable[[], float] = time.time,
) -> None:
    """Check the newest backup's age at start and every `interval` seconds, until cancelled.

    At start too: a bot restarted more often than `interval` (deploys, a crash loop) would otherwise
    never get to its first check.
    """
    while True:
        await check_backup(clock, alerts, wall_clock(), stale_hours)
        await asyncio.sleep(interval)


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
