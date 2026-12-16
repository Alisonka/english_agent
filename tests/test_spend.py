"""The day's model budget: counted by every process, a ceiling per kind of work, never a crash."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import fakeredis
import pytest
from anthropic import AsyncAnthropic
from redis.exceptions import ConnectionError as RedisConnectionError

from english_agent.config import Settings
from english_agent.llm import LLMBudgetExceeded, LLMUnavailable, spend
from english_agent.llm.anthropic_client import AnthropicLLM
from english_agent.llm.spend import BACKGROUND_SHARE, DailyBudget, LocalSpend, RedisSpend, make_daily_budget

NOW = datetime(2026, 11, 6, 12, 0, tzinfo=UTC)
TODAY = NOW.date()


async def test_calls_pass_until_the_days_spend_reaches_the_ceiling() -> None:
    budget = DailyBudget(LocalSpend(), limit_usd=10)
    await budget.add(9.99, NOW)
    await budget.check(NOW)

    await budget.add(0.01, NOW)

    with pytest.raises(LLMBudgetExceeded, match=r"\$10\.00 spent today") as refused:
        await budget.check(NOW)
    assert isinstance(refused.value, LLMUnavailable)  # every caller's "the model is not there" path handles it
    await budget.check(NOW + timedelta(days=1))  # a new UTC day starts from zero


async def test_background_work_stops_before_what_a_learner_waits_for() -> None:
    shared = LocalSpend()
    background = DailyBudget(shared, limit_usd=10, share=BACKGROUND_SHARE, scope="background")
    interactive = DailyBudget(shared, limit_usd=10)
    await interactive.add(8, NOW)  # every process adds to the same count

    with pytest.raises(LLMBudgetExceeded, match="background model work stops at \\$8.00 of the \\$10.00 budget"):
        await background.check(NOW)
    await interactive.check(NOW)  # the last fifth is the gradings' and the tutor's


async def test_the_operator_is_told_once_a_day() -> None:
    told: list[str] = []

    async def notify(message: str) -> None:
        told.append(message)

    budget = DailyBudget(LocalSpend(), limit_usd=1, notify=notify)
    await budget.add(2, NOW)
    for _ in range(3):
        with pytest.raises(LLMBudgetExceeded):
            await budget.check(NOW)
    assert len(told) == 1 and "$2.00 spent today" in told[0]

    await budget.add(2, NOW + timedelta(days=1))
    with pytest.raises(LLMBudgetExceeded):
        await budget.check(NOW + timedelta(days=1))
    assert len(told) == 2


async def test_a_budget_that_cannot_be_read_does_not_stop_the_calls(caplog: pytest.LogCaptureFixture) -> None:
    class Down:
        async def spent(self, day: date) -> float:
            raise RedisConnectionError("redis is down")

        async def add(self, day: date, usd: float) -> None:
            raise RedisConnectionError("redis is down")

    budget = DailyBudget(Down(), limit_usd=1)
    await budget.check(NOW)
    await budget.add(5, NOW)
    assert "the call goes through" in caplog.text and "could not be counted" in caplog.text


async def test_the_spend_is_one_redis_key_a_day_that_expires() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    first, second = RedisSpend(redis), RedisSpend(redis)  # two processes
    assert await first.spent(TODAY) == 0

    await first.add(TODAY, 0.25)
    await second.add(TODAY, 0.5)

    assert await first.spent(TODAY) == pytest.approx(0.75)
    assert await first.spent(TODAY + timedelta(days=1)) == 0
    assert 0 < await redis.ttl(f"llm:spend:{TODAY.isoformat()}") <= 2 * 24 * 60 * 60


def test_each_process_gets_its_share_of_the_budget() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)

    def budget(**settings: Any) -> DailyBudget | None:
        return make_daily_budget(Settings(_env_file=None, **settings), redis)

    assert budget() is None  # no budget set: no ceiling
    batch = budget(llm_daily_budget_usd=100)
    interactive = budget(llm_daily_budget_usd=100, job_queue="interactive")
    assert batch is not None and (batch.share, batch.scope) == (BACKGROUND_SHARE, "background")
    assert interactive is not None and (interactive.share, interactive.scope) == (1.0, "interactive")


class _Messages:
    def __init__(self) -> None:
        self.calls = 0

    async def create(self, **kwargs: Any) -> SimpleNamespace:
        self.calls += 1
        usage = SimpleNamespace(
            input_tokens=1_000_000, output_tokens=0, cache_creation_input_tokens=0, cache_read_input_tokens=0
        )
        return SimpleNamespace(usage=usage, stop_reason="end_turn", content=[])


async def test_the_client_counts_every_call_and_makes_none_past_the_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    messages = _Messages()
    client = cast(AsyncAnthropic, SimpleNamespace(messages=messages))
    llm = AnthropicLLM(Settings(_env_file=None, anthropic_api_key="k"), "claude-haiku-5-5", client=client)
    counted = LocalSpend()
    monkeypatch.setattr(spend, "_budget", DailyBudget(counted, limit_usd=0.01))

    turn = await llm.chat([{"role": "user", "content": "hi"}], [])  # a million input tokens: over a cent

    assert turn.usage is not None and turn.usage.cost_usd is not None
    assert counted.by_day[datetime.now(UTC).date()] == pytest.approx(turn.usage.cost_usd)
    with pytest.raises(LLMBudgetExceeded):
        await llm.chat([{"role": "user", "content": "hi"}], [])
    assert messages.calls == 1  # the refused call never reached the API

    monkeypatch.setattr(spend, "_budget", None)  # no budget: nothing is checked
    await llm.chat([{"role": "user", "content": "hi"}], [])
    assert messages.calls == 2
