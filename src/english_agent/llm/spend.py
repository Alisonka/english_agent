"""A ceiling on what the model costs in a day, shared by every process.

Each call's estimated cost goes into one Redis counter per UTC day, and before a call the counter
is read against LLM_DAILY_BUDGET_USD. Background work (writing content, the Mentor, diagnoses)
stops at `BACKGROUND_SHARE` of the budget, so what a learner is waiting for (a grade, a ruling, a
tutor's answer) keeps the rest for itself. A refused call raises `LLMBudgetExceeded`, an
`LLMUnavailable`: every caller already has a way on without the model (reviews instead of an
unwritten topic, the rules instead of the Mentor, "send it again later" for a grade), so a spent
budget makes the day plainer, it does not break it.

The count is of estimated prices (`pricing.py`): a model without a price is not counted. When
Redis cannot be read the call goes through: the guard must never be what stops the lessons.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Protocol

from redis.asyncio import Redis
from redis.exceptions import RedisError

from english_agent.config import Settings
from english_agent.llm.base import LLMUnavailable
from english_agent.metrics import LLM_BUDGET_REFUSALS

log = logging.getLogger(__name__)

BACKGROUND_SHARE = 0.8  # of the day's budget: where work no learner is waiting for stops
KEY_TTL_SECONDS = 2 * 24 * 60 * 60


class LLMBudgetExceeded(LLMUnavailable):
    """The day's model budget is reached; the call was not made. It comes back at midnight UTC."""


class Spend(Protocol):
    async def spent(self, day: date) -> float: ...

    async def add(self, day: date, usd: float) -> None: ...


class RedisSpend:
    """The day's spend in one Redis key, added to by every process."""

    def __init__(self, redis: Redis, prefix: str = "llm:spend") -> None:
        self._redis, self._prefix = redis, prefix

    def _key(self, day: date) -> str:
        return f"{self._prefix}:{day.isoformat()}"

    async def spent(self, day: date) -> float:
        return float(await self._redis.get(self._key(day)) or 0)

    async def add(self, day: date, usd: float) -> None:
        await self._redis.incrbyfloat(self._key(day), usd)
        await self._redis.expire(self._key(day), KEY_TTL_SECONDS)


class LocalSpend:
    """The same count in memory, for one process (tests)."""

    def __init__(self) -> None:
        self.by_day: dict[date, float] = {}

    async def spent(self, day: date) -> float:
        return self.by_day.get(day, 0.0)

    async def add(self, day: date, usd: float) -> None:
        self.by_day[day] = self.by_day.get(day, 0.0) + usd


Notify = Callable[[str], Awaitable[None]]


@dataclass
class DailyBudget:
    spend: Spend
    limit_usd: float
    share: float = 1.0  # the part of the limit this process may reach
    scope: str = "interactive"  # what this process does, for the metric and the alert
    notify: Notify | None = None  # told once a day, on the first refusal
    _told_on: date | None = field(default=None, repr=False)

    async def check(self, now: datetime | None = None) -> None:
        """Raise `LLMBudgetExceeded` when this process's part of the day's budget is spent."""
        day = (now or datetime.now(UTC)).date()
        try:
            spent = await self.spend.spent(day)
        except (RedisError, OSError) as error:
            log.warning("the model budget cannot be read, the call goes through: %s", error)
            return
        ceiling = self.limit_usd * self.share
        if spent < ceiling:
            return
        LLM_BUDGET_REFUSALS.labels(self.scope).inc()
        message = (
            f"${spent:.2f} spent today: {self.scope} model work stops at ${ceiling:.2f} "
            f"of the ${self.limit_usd:.2f} budget until midnight UTC"
        )
        if self.notify is not None and self._told_on != day:
            self._told_on = day
            await self.notify(message)
        raise LLMBudgetExceeded(message)

    async def add(self, usd: float, now: datetime | None = None) -> None:
        """Count a call that was made; a failure to count is logged, the call's result stands."""
        try:
            await self.spend.add((now or datetime.now(UTC)).date(), usd)
        except (RedisError, OSError) as error:
            log.warning("the model spend could not be counted: %s", error)


_budget: DailyBudget | None = None


def install(budget: DailyBudget | None) -> None:
    """Set (or, with None, remove) the process's budget: every `AnthropicLLM` call checks it."""
    global _budget
    _budget = budget


def current() -> DailyBudget | None:
    return _budget


def make_daily_budget(settings: Settings, redis: Redis, notify: Notify | None = None) -> DailyBudget | None:
    """The process's share of LLM_DAILY_BUDGET_USD; None when no budget is set."""
    if not settings.llm_daily_budget_usd:
        return None
    waited_for = settings.job_queue == "interactive"
    return DailyBudget(
        RedisSpend(redis),
        settings.llm_daily_budget_usd,
        share=1.0 if waited_for else BACKGROUND_SHARE,
        scope="interactive" if waited_for else "background",
        notify=notify,
    )
