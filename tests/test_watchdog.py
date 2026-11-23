from __future__ import annotations

from redis.exceptions import ConnectionError as RedisConnectionError

from english_agent.watchdog import check_tick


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
