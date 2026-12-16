"""What a worker process holds for its jobs: built once at worker startup, closed at shutdown."""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from dataclasses import dataclass, field

from redis.asyncio import Redis
from taskiq import Context, TaskiqDepends

from english_agent.alerts import Alerter
from english_agent.arbiter import make_arbiter
from english_agent.config import Settings
from english_agent.grading import Grader, make_grader
from english_agent.health import beat
from english_agent.jobs.dedup import Deduper, RedisDeduper
from english_agent.llm import make_client, spend
from english_agent.mentor import MentorRepos
from english_agent.pipeline import Runtime
from english_agent.reflector import Reflector, make_reflector
from english_agent.research.sitemaps import RedisSitemapCache
from english_agent.srs import make_scheduler
from english_agent.storage.db import make_engine, make_session_factory
from english_agent.storage.graphs import open_graph_storage
from english_agent.storage.memory import MentorMemoryRepo
from english_agent.storage.repositories import EvidenceRepo, KnowledgeRepo, PlanRepo, sql_stores
from english_agent.telegram.sender import Sender, make_bot
from english_agent.telegram.throttle import RedisRateLimiter
from english_agent.tracing import instrument_engine
from english_agent.watchdog import RedisTickClock, TickClock


@dataclass
class WorkerDeps:
    runtime: Runtime
    dedup: Deduper
    grade: Grader
    reflect: Reflector | None = None  # None: the Reflector is off
    arbiter: Grader | None = None  # None: disputes are only marked
    mentor: MentorRepos | None = None  # the Mentor's repositories, over the same pool as the stores
    ticks: TickClock | None = None  # where a finished tick is recorded for the watchdog
    _stack: AsyncExitStack = field(default_factory=AsyncExitStack)

    async def close(self) -> None:
        await self._stack.aclose()


async def open_worker_deps(settings: Settings) -> WorkerDeps:
    """The database pools, Redis, the bot (with the shared rate budget) and the Claude client."""
    stack = AsyncExitStack()
    try:
        redis = Redis.from_url(settings.redis_url.get_secret_value(), decode_responses=True)
        stack.push_async_callback(redis.aclose)
        engine = make_engine(settings)
        stack.push_async_callback(engine.dispose)
        graphs = await stack.enter_async_context(open_graph_storage(settings))
        limiter = RedisRateLimiter(
            redis,
            global_per_second=settings.telegram_global_rate_per_second,
            chat_per_second=settings.telegram_chat_rate_per_second,
        )
        bot = make_bot(settings, limiter=limiter)
        stack.push_async_callback(bot.session.close)
        client = make_client(settings)
        stack.push_async_callback(client.close)
        heartbeat = asyncio.create_task(beat(), name="heartbeat")
        stack.callback(heartbeat.cancel)
        instrument_engine(engine)
        sender = Sender(bot)
        sessions = make_session_factory(engine)
        scheduler = make_scheduler(settings)
        alerts = Alerter(sender, settings.admin_chat_id)

        async def budget_reached(message: str) -> None:
            await alerts.alert("model budget", message)

        # Every Claude call of this process counts against the day's budget and is refused past it.
        spend.install(spend.make_daily_budget(settings, redis, budget_reached))
        stack.callback(spend.install, None)
        runtime = Runtime(
            settings,
            sql_stores(sessions, scheduler),
            sender,
            client=client,
            sitemaps=RedisSitemapCache(redis, ttl_days=settings.sitemap_ttl_days),
            alerts=alerts,
            graphs=graphs,
        )
        return WorkerDeps(
            runtime,
            RedisDeduper(redis),
            make_grader(settings, client),
            reflect=make_reflector(settings, client),
            arbiter=make_arbiter(settings, client),
            mentor=MentorRepos(
                memory=MentorMemoryRepo(graphs.store, EvidenceRepo(sessions)),
                knowledge=KnowledgeRepo(sessions, scheduler),
                evidence=EvidenceRepo(sessions),
                plans=PlanRepo(sessions),
            ),
            ticks=RedisTickClock(redis),
            _stack=stack,
        )
    except BaseException:
        await stack.aclose()
        raise


def worker_deps(context: Context = TaskiqDepends()) -> WorkerDeps:
    """Inject the worker's deps into a task (`deps: WorkerDeps = TaskiqDepends(worker_deps)`)."""
    deps = getattr(context.state, "deps", None)
    if not isinstance(deps, WorkerDeps):
        raise RuntimeError("worker deps are not set up: is this a worker process with REDIS_URL set?")
    return deps
