from __future__ import annotations

from redis.exceptions import ConnectionError as RedisConnectionError

from english_agent.watchdog import check_backup, check_tick


class Clock:
    def __init__(self, value: float | None = None, down: bool = False) -> None:
        self.value, self.down = value, down

    async def mark(self, at: float) -> None:
        self.value = at

    async def last(self) -> float | None:
        if self.down:
            raise RedisConnectionError("down")
        return self.value


class Alerts:
    def __init__(self) -> None:
        self.kinds: list[str] = []

    async def alert(self, kind: str, text: str) -> None:
        self.kinds.append(kind)


async def test_a_fresh_tick_raises_no_alert() -> None:
    alerts = Alerts()
    assert await check_tick(Clock(1000.0), alerts, started=0.0, now=1100.0)
    assert alerts.kinds == []


async def test_a_stale_tick_alerts() -> None:
    alerts = Alerts()
    assert not await check_tick(Clock(1000.0), alerts, started=0.0, now=1400.0)
    assert alerts.kinds == ["scheduler stopped"]


async def test_a_new_deployment_gets_time_for_its_first_tick() -> None:
    alerts = Alerts()
    assert await check_tick(Clock(), alerts, started=1000.0, now=1100.0)
    assert not await check_tick(Clock(), alerts, started=1000.0, now=1400.0)
    assert alerts.kinds == ["scheduler stopped"]


async def test_an_unreadable_clock_alerts() -> None:
    alerts = Alerts()
    assert not await check_tick(Clock(down=True), alerts, started=0.0, now=10.0)
    assert alerts.kinds == ["scheduler watchdog"]


HOUR = 3600.0


async def test_a_backup_made_last_night_raises_no_alert() -> None:
    alerts = Alerts()
    assert await check_backup(Clock(100 * HOUR), alerts, now=120 * HOUR, stale_hours=36)
    assert alerts.kinds == []


async def test_a_backup_that_stopped_reaches_the_admin() -> None:
    alerts = Alerts()
    assert not await check_backup(Clock(100 * HOUR), alerts, now=137 * HOUR, stale_hours=36)
    assert alerts.kinds == ["database backup stale"]


async def test_a_server_that_never_made_a_backup_is_told_so() -> None:
    alerts = Alerts()
    assert not await check_backup(Clock(), alerts, now=HOUR, stale_hours=36)
    assert alerts.kinds == ["no database backup"]


async def test_an_unreachable_redis_is_not_reported_as_a_missing_backup() -> None:
    alerts = Alerts()
    assert await check_backup(Clock(down=True), alerts, now=HOUR, stale_hours=36)
    assert alerts.kinds == []  # the tick watchdog reports Redis
