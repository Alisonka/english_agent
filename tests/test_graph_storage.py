"""LangGraph's tables in PostgreSQL: created by our command, used through our pool."""

from __future__ import annotations

import operator
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any, TypedDict

import pytest
from langgraph.graph import END, START, StateGraph
from sqlalchemy import make_url, text

from db import fresh_schema, run_alembic, schema_engine, search_path
from english_agent.config import Settings
from english_agent.mentor_memory import Observation
from english_agent.models.mentor import Dossier, Expectation
from english_agent.storage import MentorMemoryRepo
from english_agent.storage.graphs import learner_thread, open_graph_storage, setup_graph_storage
from english_agent.versions import Provenance

NOW = datetime(2026, 11, 10, 20, 0, tzinfo=UTC)


def settings_for(database_url: str, schema: str) -> Settings:
    url = make_url(database_url).update_query_dict(search_path(schema))
    return Settings(_env_file=None, database_url=url.render_as_string(hide_password=False))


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
        settings = settings_for(database_url, schema)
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


class OneRightAnswer:
    """Evidence that backs every citation and holds one right answer."""

    async def invalid_citations(self, learner_id: int, evidence_ids: list[int]) -> list[int]:
        return []

    async def observations(self, *args: Any) -> list[Observation]:
        return [Observation(correct=True)]


async def test_the_mentors_memory_on_postgresql_and_its_erasure(database_url: str) -> None:
    expectation = Expectation(
        topic_id="be_present", metric="accuracy", comparison="at_least", threshold=1, due_on=NOW.date(), min_evidence=1
    )
    with fresh_schema(database_url) as schema:
        settings = settings_for(database_url, schema)
        await setup_graph_storage(settings)
        async with open_graph_storage(settings) as storage:
            memory = MentorMemoryRepo(storage.store, OneRightAnswer())
            for learner in (4, 42):  # one id is the start of the other: their namespaces must not mix
                for n in range(12):  # more than the 10 documents the store returns by default
                    await memory.add_entry(
                        learner,
                        decision=f"d{n}",
                        reason="r",
                        evidence_ids=[1],
                        expectation=expectation if n < 2 else None,
                        now=NOW,
                    )
                await memory.open_hypothesis(learner, statement_ru="Старая.", evidence_ids=[1], now=NOW)

            assert await memory.check_due_expectations(NOW.date() - timedelta(days=1), NOW) == 0
            assert await memory.check_due_expectations(NOW.date(), NOW) == 4
            assert await memory.check_due_expectations(NOW.date(), NOW) == 0
            entries = await memory.entries(4)
            assert [entry.id for entry in entries] == list(range(1, 13))
            assert [entry.outcome for entry in entries[:3]] == ["met", "met", None]
            assert await memory.close_stale(NOW + timedelta(days=1)) == 0
            assert await memory.close_stale(NOW + timedelta(days=15)) == 2

            builder = StateGraph(Progress)
            builder.add_node("say", _say)
            builder.add_edge(START, "say")
            builder.add_edge("say", END)
            graph = builder.compile(checkpointer=storage.saver)
            for learner in (4, 42):
                await graph.ainvoke({}, learner_thread(f"ask:{learner}", learner))

            await storage.erase_learner(4)

            assert await memory.entries(4) == [] and len(await memory.entries(42)) == 12
            assert (await graph.aget_state(learner_thread("ask:4", 4))).values == {}
            assert (await graph.aget_state(learner_thread("ask:42", 42))).values == {"done": ["сказано"]}


async def _say(state: Progress) -> Progress:
    return {"done": ["сказано"]}


async def test_0022_moves_the_mentors_memory_into_the_store(database_url: str) -> None:
    dossier = Dossier(
        summary_ru="Путает форму глагола.",
        learner_id=1,
        until_entry_id=7,
        created_at=NOW,
        provenance=Provenance(component="dossier", schema_version=1, generated_at=NOW),
    )
    expectation = Expectation(
        topic_id="be_present", metric="accuracy", comparison="at_least", threshold=1, due_on=date(2026, 11, 12)
    )
    with fresh_schema(database_url) as schema, schema_engine(database_url, schema) as engine:
        run_alembic(engine, "upgrade", "0021")
        with engine.begin() as connection:
            connection.execute(text("INSERT INTO learners (id, telegram_chat_id, cefr) VALUES (1, '1', 'A2')"))
            connection.execute(
                text(
                    "INSERT INTO journal_entries (id, learner_id, decision, reason, evidence_ids, expectation, due_on,"
                    " created_at) VALUES (7, 1, 'Ремедиал.', 'Ошибки формы.', '[3]', CAST(:expected AS jsonb),"
                    " '2026-11-12', :at), (9, 1, 'Повторение.', 'Много ошибок.', '[4]', NULL, NULL, :at)"
                ),
                {"expected": expectation.model_dump_json(), "at": NOW},
            )
            connection.execute(
                text(
                    "INSERT INTO hypotheses (id, learner_id, statement_ru, evidence_ids, status, opened_at,"
                    " last_evidence_at) VALUES (5, 1, 'Форма глагола.', '[3]', 'probing', :at, :at)"
                ),
                {"at": NOW},
            )
            connection.execute(
                text(
                    "INSERT INTO dossiers (learner_id, until_entry_id, payload, created_at)"
                    " VALUES (1, 7, CAST(:payload AS jsonb), :at)"
                ),
                {"payload": dossier.model_dump_json(), "at": NOW},
            )

        with pytest.raises(RuntimeError, match="setup-graphs"):
            run_alembic(engine, "upgrade", "0022")  # never drops the rows before there is a place for them
        settings = settings_for(database_url, schema)
        await setup_graph_storage(settings)
        run_alembic(engine, "upgrade", "0022")

        async with open_graph_storage(settings) as storage:
            memory = MentorMemoryRepo(storage.store, OneRightAnswer())
            [first, second] = await memory.entries(1)
            assert (first.id, first.expectation, first.created_at) == (7, expectation, NOW)
            assert (second.id, second.expectation, second.outcome) == (9, None, None)
            [hypothesis] = await memory.open_hypotheses(1)
            assert (hypothesis.id, hypothesis.status, hypothesis.opened_at) == (5, "probing", NOW)
            assert await memory.latest_dossier(1) == dossier
            assert await memory.check_due_expectations(date(2026, 11, 12), NOW) == 1
            written = await memory.add_entry(1, decision="d", reason="r", evidence_ids=[1], now=NOW)
            assert written.id == 10  # numbering goes on after the moved rows
