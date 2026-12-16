"""LangGraph's own tables: a graph's progress between runs, and the agents' long-term memory.

They live in the project's database, but LangGraph creates and upgrades them itself
(`setup_graph_storage`): it builds its indexes CONCURRENTLY, which PostgreSQL refuses inside a
transaction, so they cannot be part of an Alembic migration. The `migrate` service runs it first.

A graph's saved state is plain JSON, never pydantic objects or records: an attempt started before a
deploy must still be readable after it. What a graph works with (repositories, models, the bot) is
its context, which is never saved.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.store.base import BaseStore
from langgraph.store.postgres.aio import AsyncPostgresStore
from psycopg import AsyncConnection
from psycopg.rows import DictRow, dict_row
from psycopg_pool import AsyncConnectionPool
from sqlalchemy import make_url

from english_agent.config import Settings

MENTOR = "mentor"  # the Store's namespace of the Mentor's memory (storage/memory.py)


def mentor_namespace(learner_id: int, *kind: str) -> tuple[str, ...]:
    return (MENTOR, str(learner_id), *kind)


@dataclass(frozen=True)
class GraphStorage:
    """What the process's graphs save to; tests build it over LangGraph's in-memory classes."""

    saver: BaseCheckpointSaver[Any]
    store: BaseStore

    async def erase_learner(self, learner_id: int) -> None:
        """Delete the Mentor's memory of the learner and every thread of theirs (`learner_thread`).

        The learner's row cascades to the project's own tables only, not to these.
        """
        while memories := await self.store.asearch(mentor_namespace(learner_id), limit=1000):
            for memory in memories:
                await self.store.adelete(memory.namespace, memory.key)
        tagged = self.saver.alist(None, filter={"learner_id": learner_id})
        for thread_id in {checkpoint.config["configurable"]["thread_id"] async for checkpoint in tagged}:
            await self.saver.adelete_thread(thread_id)


def learner_thread(name: str, learner_id: int) -> RunnableConfig:
    """The config of a thread that belongs to one learner: tagged with them, so it can be found and erased."""
    return {"configurable": {"thread_id": name}, "metadata": {"learner_id": learner_id}}


def _pool(settings: Settings) -> AsyncConnectionPool[AsyncConnection[DictRow]]:
    """A pool beside SQLAlchemy's: LangGraph commits by itself and reads rows by column name."""
    url = settings.database_url.get_secret_value()
    if not url:
        raise ValueError("DATABASE_URL is not set")
    return AsyncConnectionPool(
        make_url(url).set(drivername="postgresql").render_as_string(hide_password=False),
        connection_class=AsyncConnection[DictRow],
        kwargs={"autocommit": True, "row_factory": dict_row, "prepare_threshold": 0},
        min_size=0,  # a process that runs no graph holds no connection
        max_size=settings.db_pool_size,
        check=AsyncConnectionPool.check_connection,  # as pool_pre_ping: PostgreSQL restarts under a living process
        open=False,
    )


@asynccontextmanager
async def open_graph_storage(settings: Settings) -> AsyncIterator[GraphStorage]:
    async with _pool(settings) as pool:
        yield GraphStorage(AsyncPostgresSaver(pool), AsyncPostgresStore(pool))


async def setup_graph_storage(settings: Settings) -> None:
    """Create or upgrade LangGraph's tables; safe to run again."""
    async with _pool(settings) as pool:
        await AsyncPostgresSaver(pool).setup()
        await AsyncPostgresStore(pool).setup()
