"""The Mentor's long-term memory in LangGraph's Store: its journal, hypotheses and dossiers.

One namespace per learner and kind, ("mentor", "<learner id>", "journal" | "hypotheses" | "dossiers"),
one document per record. The Store keeps documents and knows nothing about them, so the rules live
here: a decision cites evidence that can back it, a hypothesis only moves forward, and outcomes and
statuses are computed by code.

The Store has no transactions. A learner has one Mentor session at a time, and a lock keeps its
parallel tool calls from taking the same id; the hourly maintenance reads a document again right
before it writes it, so it neither undoes a session's change nor brings back an erased learner's.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from typing import Any, Protocol

from langgraph.store.base import BaseStore, Item

from english_agent.mentor_memory import STALE_AFTER, Observation, can_move, evaluate_expectation
from english_agent.models.mentor import (
    CLOSED_HYPOTHESES,
    Dossier,
    Expectation,
    Hypothesis,
    HypothesisStatus,
    JournalEntry,
)
from english_agent.storage.graphs import MENTOR, mentor_namespace
from english_agent.storage.repositories import InvalidCitationsError

_PAGE = 1000  # the Store returns 10 items unless told otherwise, and drops the rest silently


class CitedEvidence(Protocol):
    """What the memory asks about a learner's evidence (`EvidenceRepo`)."""

    async def invalid_citations(self, learner_id: int, evidence_ids: list[int]) -> list[int]: ...

    async def observations(
        self, learner_id: int, expectation: Expectation, since: datetime, until: datetime
    ) -> list[Observation]: ...


def _key(record_id: int) -> str:
    return f"{record_id:010d}"  # sorts as the number does


class MentorMemoryRepo:
    """The Mentor's journal, hypotheses and dossier; outcomes and statuses are written by code only."""

    def __init__(self, store: BaseStore, evidence: CitedEvidence) -> None:
        self._store, self._evidence = store, evidence
        self._numbering = asyncio.Lock()

    async def _find(self, namespace: tuple[str, ...], **equal: Any) -> list[Item]:
        """The documents under `namespace` whose fields equal `equal`, in the order of their ids.

        Only equality is asked of the Store: its range filters compare numbers in memory but text in
        PostgreSQL, so dates are compared here, on the validated records.
        """
        found: dict[tuple[tuple[str, ...], str], Item] = {}
        offset = 0
        while True:
            page = await self._store.asearch(namespace, filter=equal or None, limit=_PAGE, offset=offset)
            found.update({(item.namespace, item.key): item for item in page})
            if len(page) < _PAGE:
                return [found[place] for place in sorted(found)]
            offset += _PAGE

    async def _next_id(self, namespace: tuple[str, ...]) -> int:
        taken = await self._find(namespace)
        return int(taken[-1].key) + 1 if taken else 1

    async def _require_citations(self, learner_id: int, evidence_ids: list[int]) -> None:
        if not evidence_ids:
            raise InvalidCitationsError([])
        if invalid := await self._evidence.invalid_citations(learner_id, evidence_ids):
            raise InvalidCitationsError(invalid)

    # -- journal -------------------------------------------------------------------

    async def _put_entry(self, entry: JournalEntry) -> None:
        # `kind` and `awaiting_outcome` are for the searches across learners (`check_due_expectations`).
        awaiting = entry.expectation is not None and entry.outcome is None
        value = {"kind": "journal_entry", "awaiting_outcome": awaiting, **entry.model_dump(mode="json")}
        await self._store.aput(mentor_namespace(entry.learner_id, "journal"), _key(entry.id), value)

    async def add_entry(
        self,
        learner_id: int,
        *,
        decision: str,
        reason: str,
        evidence_ids: list[int],
        expectation: Expectation | None = None,
        now: datetime,
    ) -> JournalEntry:
        """Append a decision; raises `InvalidCitationsError` unless every cited id can back it."""
        await self._require_citations(learner_id, evidence_ids)
        async with self._numbering:
            entry = JournalEntry(
                id=await self._next_id(mentor_namespace(learner_id, "journal")),
                learner_id=learner_id,
                decision=decision,
                reason=reason,
                evidence_ids=evidence_ids,
                expectation=expectation,
                outcome=None,
                checked_at=None,
                created_at=now,
            )
            await self._put_entry(entry)
        return entry

    async def entries(self, learner_id: int, *, after_id: int = 0, limit: int = 100) -> list[JournalEntry]:
        """The learner's entries newer than `after_id`, oldest first (at most `limit`, the newest ones)."""
        items = await self._find(mentor_namespace(learner_id, "journal"))
        entries = [JournalEntry.model_validate(item.value) for item in items]
        return [entry for entry in entries if entry.id > after_id][-limit:]

    async def check_due_expectations(self, today: date, now: datetime) -> int:
        """Compute the outcome of every expectation due by `today` that has none yet; returns how many.

        The window is from the entry to the end of `due_on` (UTC). A translation sentence the learner
        left out is not an answer and does not count.
        """
        checked = 0
        for item in await self._find((MENTOR,), kind="journal_entry", awaiting_outcome=True):
            entry = JournalEntry.model_validate(item.value)
            expectation = entry.expectation
            if expectation is None or expectation.due_on > today:
                continue
            until = datetime.combine(expectation.due_on + timedelta(days=1), datetime.min.time(), UTC)
            observations = await self._evidence.observations(entry.learner_id, expectation, entry.created_at, until)
            if await self._store.aget(item.namespace, item.key) is None:
                continue  # the learner was erased meanwhile
            outcome = evaluate_expectation(expectation, observations)
            await self._put_entry(entry.model_copy(update={"outcome": outcome, "checked_at": now}))
            checked += 1
        return checked

    # -- hypotheses ------------------------------------------------------------------

    async def _put_hypothesis(self, hypothesis: Hypothesis) -> None:
        value = {"kind": "hypothesis", **hypothesis.model_dump(mode="json")}
        await self._store.aput(mentor_namespace(hypothesis.learner_id, "hypotheses"), _key(hypothesis.id), value)

    async def open_hypothesis(
        self,
        learner_id: int,
        *,
        statement_ru: str,
        evidence_ids: list[int],
        topic_id: str | None = None,
        item_ids: list[int] | None = None,
        now: datetime,
    ) -> Hypothesis:
        await self._require_citations(learner_id, evidence_ids)
        async with self._numbering:
            hypothesis = Hypothesis(
                id=await self._next_id(mentor_namespace(learner_id, "hypotheses")),
                learner_id=learner_id,
                statement_ru=statement_ru,
                topic_id=topic_id,
                item_ids=item_ids or [],
                evidence_ids=evidence_ids,
                status="open",
                opened_at=now,
                last_evidence_at=now,
                closed_at=None,
            )
            await self._put_hypothesis(hypothesis)
        return hypothesis

    async def move_hypothesis(
        self, learner_id: int, hypothesis_id: int, status: HypothesisStatus, *, evidence_ids: list[int], now: datetime
    ) -> Hypothesis:
        """Move a hypothesis on the evidence that moved it; raises `ValueError` for a move the rules forbid."""
        item = await self._store.aget(mentor_namespace(learner_id, "hypotheses"), _key(hypothesis_id))
        if item is None:
            raise ValueError(f"no hypothesis {hypothesis_id} for this learner")
        current = Hypothesis.model_validate(item.value)
        if not can_move(current.status, status):
            raise ValueError(f"a hypothesis cannot move from {current.status} to {status}")
        await self._require_citations(learner_id, evidence_ids)
        moved = current.model_copy(
            update={
                "status": status,
                "evidence_ids": list(dict.fromkeys([*current.evidence_ids, *evidence_ids])),
                "last_evidence_at": now,
                "closed_at": now if status in CLOSED_HYPOTHESES else None,
            }
        )
        await self._put_hypothesis(moved)
        return moved

    async def open_hypotheses(self, learner_id: int) -> list[Hypothesis]:
        items = await self._find(mentor_namespace(learner_id, "hypotheses"))
        hypotheses = [Hypothesis.model_validate(item.value) for item in items]
        return [hypothesis for hypothesis in hypotheses if hypothesis.status not in CLOSED_HYPOTHESES]

    async def close_stale(self, now: datetime) -> int:
        """Mark every hypothesis without new evidence for two weeks as stale; returns how many."""

        def stale(item: Item | None) -> Hypothesis | None:
            hypothesis = Hypothesis.model_validate(item.value) if item is not None else None
            if hypothesis is None or hypothesis.status in CLOSED_HYPOTHESES:
                return None
            return hypothesis if hypothesis.last_evidence_at <= now - STALE_AFTER else None

        closed = 0
        for item in await self._find((MENTOR,), kind="hypothesis", closed_at=None):
            if stale(item) is None:
                continue
            hypothesis = stale(await self._store.aget(item.namespace, item.key))
            if hypothesis is not None:  # still so: no session moved it meanwhile
                await self._put_hypothesis(hypothesis.model_copy(update={"status": "stale", "closed_at": now}))
                closed += 1
        return closed

    # -- dossier -------------------------------------------------------------------

    async def latest_dossier(self, learner_id: int) -> Dossier | None:
        items = await self._find(mentor_namespace(learner_id, "dossiers"))
        return Dossier.model_validate(items[-1].value) if items else None

    async def save_dossier(self, dossier: Dossier) -> None:
        """Append a version: each one covers the journal further than the one before."""
        value = {"kind": "dossier", **dossier.model_dump(mode="json")}
        await self._store.aput(mentor_namespace(dossier.learner_id, "dossiers"), _key(dossier.until_entry_id), value)
