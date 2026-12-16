"""LangGraph's tables in PostgreSQL: created by our command, used through our pool."""

from __future__ import annotations

import operator
from typing import Annotated, Any, TypedDict

import pytest
from langgraph.graph import END, START, StateGraph
from sqlalchemy import make_url

from db import fresh_schema, search_path
from english_agent.config import Settings
from english_agent.storage.graphs import open_graph_storage, setup_graph_storage


class Progress(TypedDict, total=False):
    done: Annotated[list[str], operator.add]


async def test_an_attempt_goes_on_in_another_process_from_what_the_first_one_saved(database_url: str) -> None:
    ran: list[str] = []

    async def first(state: Progress) -> Progress:
        ran.append("first")
        return {"done": ["первый"]}

    async def second(state: Progress) -> Progress:
        ran.append("second")
        if ran.count("second") == 1:
            raise RuntimeError("the worker died")
        return {"done": ["второй"]}

    builder = StateGraph(Progress)
    builder.add_node("first", first)
    builder.add_node("second", second)
    builder.add_edge(START, "first")
    builder.add_edge("first", "second")
    builder.add_edge("second", END)
    config: Any = {"configurable": {"thread_id": "content:1:v1"}}

    with fresh_schema(database_url) as schema:
        url = make_url(database_url).update_query_dict(search_path(schema))
        settings = Settings(_env_file=None, database_url=url.render_as_string(hide_password=False))
        await setup_graph_storage(settings)
        await setup_graph_storage(settings)  # every deploy runs it

        async with open_graph_storage(settings) as storage:
            with pytest.raises(RuntimeError, match="the worker died"):
                await builder.compile(checkpointer=storage.saver).ainvoke({}, config)
        async with open_graph_storage(settings) as storage:
            graph = builder.compile(checkpointer=storage.saver)
            assert (await graph.aget_state(config)).next == ("second",)
            assert (await graph.ainvoke(None, config))["done"] == ["первый", "второй"]
            assert ran == ["first", "second", "second"]

            await storage.saver.adelete_thread("content:1:v1")
            assert (await graph.aget_state(config)).values == {}
