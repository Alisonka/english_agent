"""Load test: N learners due at the same minute, through the real scheduler, workers and bot code.

Run against a stack of its own (never production: it creates learners), whose services talk to
`scripts/fake_telegram.py` instead of Telegram:

    export POSTGRES_PORT=15432 REDIS_PORT=16379 JAEGER_UI_PORT=26686 JAEGER_GRPC_PORT=24317 JAEGER_OTLP_PORT=24318
    docker compose -p english-agent-soak -f docker-compose.yml -f docker-compose.soak.yml up -d --build
    docker compose -p english-agent-soak -f docker-compose.yml -f docker-compose.soak.yml \\
        run --rm soak python scripts/soak.py --learners 2000

It seeds the learners (lesson time: a coming minute; the quiz right after the lesson) and a ready
shared topic for their first step, so no Claude call and no research site is involved. Then it
waits until every learner has the step and the quiz and checks, against the fake API's record,
that every chat got exactly those messages once, and reports how often Telegram's limits were hit.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from english_agent.config import get_settings
from english_agent.content import content_key
from english_agent.day_plan import fallback_plan
from english_agent.models.curriculum import load_curriculum
from english_agent.models.practice import DAILY_QUIZ_SIZE
from english_agent.models.schedule import LearnerSchedule
from english_agent.models.topic import TopicContent
from english_agent.storage.repositories import Stores, open_stores
from english_agent.topic_graph import default_graph

CHAT_BASE = 9_000_000_000  # far from real Telegram user ids
MESSAGES_PER_CHAT = 1 + 1 + DAILY_QUIZ_SIZE  # the step, the quiz intro, the polls
SEED_CONCURRENCY = 8  # below the script's own connection pool


def learners_zone(now: datetime) -> str:
    """A fixed-offset zone where it is morning now, so the run never meets midnight or the practice cutoff."""
    offset = (9 - now.hour) % 24  # hours east of UTC that make it 09:xx
    if offset > 14:
        offset -= 24
    return "Etc/GMT" if offset == 0 else f"Etc/GMT{-offset:+d}"  # POSIX sign: Etc/GMT-3 is UTC+3


def sample_content(topic_id: str) -> TopicContent:
    """A valid one-step topic (what it teaches is irrelevant; only its delivery is tested)."""
    source = {"url": "https://skysmart.ru/articles/english/to-be", "title": "to be", "accessed_at": "2026-11-01"}
    message = {
        "hook_ru": "Как сказать по-английски «я студент», если в русской фразе нет глагола?",
        "key_idea_ru": "Где по-русски «я — студент» без глагола, по-английски нужен be: am, is или are.",
        "form": "I am / he, she, it is / we, you, they are",
        "examples": [
            {"en": "I am a student.", "ru": "Я студент.", "highlights": ["am"]},
            {"en": "She is at work.", "ru": "Она на работе.", "highlights": ["is"]},
            {"en": "They are friends.", "ru": "Они друзья.", "highlights": ["are"]},
        ],
        "incorrect": "I student.",
        "correct": "I am a student.",
        "contrast_ru": "Калька с русского «я студент» даёт I student: без глагола так сказать нельзя.",
        "self_check": {
            "prompt_en": "Say in English: Мы дома.",
            "answer_en": "We are at home.",
            "explanation_ru": "we → are",
        },
        "teaser_ru": None,
    }
    subjects = [("She", 1), ("They", 2), ("I", 0), ("We", 2), ("He", 1)]
    quiz = [
        {
            "kind": "gap_fill",
            "question": f"{subject} ___ at home today.",
            "options": ["am", "is", "are"],
            "correct_option": correct,
            "explanation_ru": "Форма be зависит от лица: I am, he/she/it is, we/you/they are.",
            "item_slug": "forms",
        }
        for subject, correct in subjects
    ]
    translation = [
        {"ru": ru, "reference_en": en, "focus_ru": "форма глагола be", "item_slug": "forms"}
        for ru, en in (
            ("Я студент.", "I am a student."),
            ("Она дома.", "She is at home."),
            ("Мы готовы.", "We are ready."),
        )
    ]
    step = {
        "topic_id": topic_id,
        "title_en": "am / is / are",
        "title_ru": "be в настоящем: am, is, are",
        "cefr": "A2",
        "slug": "forms",
        "index": 1,
        "total": 1,
        "message": message,
        "sources": [source],
    }
    return TopicContent.model_validate(
        {
            "topic_id": topic_id,
            "cefr": "A2",
            "plan": {
                "topic_id": topic_id,
                "cefr": "A2",
                "steps": [
                    {
                        "slug": "forms",
                        "title_en": step["title_en"],
                        "title_ru": step["title_ru"],
                        "key_idea_ru": message["key_idea_ru"],
                    }
                ],
                "characters": ["Anna"],
            },
            "steps": [step | {"variant": "main", "practice": {"quiz": quiz, "translation": translation}}],
            "alternatives": [step | {"variant": "alt", "practice": None}],
            "summary": {
                "topic_id": topic_id,
                "cefr": "A2",
                "title_en": step["title_en"],
                "title_ru": step["title_ru"],
                "sections": [{"title_ru": "Формы be", "lines_ru": ["I am", "he / she / it is", "we / you / they are"]}],
                "sources": [source],
            },
            "sources": [source],
        }
    )


def first_topic_id(day: date, now: datetime) -> str:
    """The topic the course's own policy gives a new A2 learner on their first day."""
    plan = fallback_plan(
        learner_id=0,
        day=day,
        cefr="A2",
        curriculum=load_curriculum("A2"),
        graph=default_graph(),
        progress={},
        skipped=set(),
        accuracy={},
        known=(),
        now=now,
    )
    if plan is None or plan.step is None:
        raise RuntimeError("the A2 course has no first step")
    return plan.step.topic_id


async def seed(stores: Stores, learners: int, send_at: datetime) -> list[int]:
    """The learners (lesson at `send_at`, their local time) and the ready shared topic; the learner ids."""
    settings = get_settings()
    topic_id = first_topic_id(send_at.date(), datetime.now(UTC))
    outcome, record = await stores.contents.claim(
        topic_id,
        "A2",
        load_curriculum("A2").version,
        content_key(settings),
        owner="soak",
        now=datetime.now(UTC),
        stale_after=timedelta(minutes=1),
        max_attempts=1000,
    )
    if outcome != "ready":
        await stores.contents.finish(record.id, sample_content(topic_id))
    schedule = LearnerSchedule(timezone=str(send_at.tzinfo), lesson_send_time=send_at.time(), quiz_delay_minutes=0)
    gate = asyncio.Semaphore(SEED_CONCURRENCY)

    async def one(n: int) -> int:
        chat_id = str(CHAT_BASE + n)
        async with gate:
            learner = await stores.learners.get_or_create(chat_id, "A2", schedule)
            await stores.learners.set_schedule(chat_id, schedule)
            await stores.learners.start_course(chat_id, send_at.date())
        return learner.id

    return list(await asyncio.gather(*(one(n) for n in range(learners))))


async def wait_until(what: str, count: Any, total: int, timeout: float) -> tuple[int, float]:
    """Poll `count()` every 10 seconds until it reaches `total` or `timeout` seconds pass."""
    started = time.monotonic()
    while True:
        done = await count()
        elapsed = time.monotonic() - started
        print(f"{elapsed:6.0f}s  {what} {done}/{total}", flush=True)
        if done >= total or elapsed > timeout:
            return done, elapsed
        await asyncio.sleep(10)


async def run(args: argparse.Namespace) -> int:
    settings = get_settings()
    ours = [str(CHAT_BASE + n) for n in range(args.learners)]
    async with open_stores(settings) as stores, httpx.AsyncClient(timeout=10) as http:
        if stores is None:
            print("DATABASE_URL must be set", file=sys.stderr)
            return 2

        async def stats() -> dict[str, Any]:
            return dict((await http.get(f"{args.fake.rstrip('/')}/stats")).json())

        now = datetime.now(UTC)
        zone = ZoneInfo(learners_zone(now))
        # Seeding takes a while: the lesson minute is far enough ahead for every learner to be due in one tick.
        lead = timedelta(seconds=90 + args.learners // 20)
        send_at = (now + lead).astimezone(zone).replace(second=0, microsecond=0)
        ids = await seed(stores, args.learners, send_at)
        print(f"seeded {len(ids)} learners due at {send_at:%H:%M} ({zone.key}); {MESSAGES_PER_CHAT} messages each")
        await asyncio.sleep(max(0.0, (send_at - datetime.now(UTC)).total_seconds()))

        async def lessons_sent() -> int:
            states = await stores.lessons.states([(learner_id, send_at.date()) for learner_id in ids])
            return sum(state.status == "sent" for state in states.values())

        async def chats_complete() -> int:
            received = (await stats())["messages"]
            return sum(received.get(chat, 0) >= MESSAGES_PER_CHAT for chat in ours)

        sent, lessons_took = await wait_until("lessons sent", lessons_sent, len(ids), args.timeout)
        complete, quiz_took = await wait_until("chats with their quiz", chats_complete, len(ids), args.timeout)
        final = await stats()

    received = final["messages"]
    short = [chat for chat in ours if received.get(chat, 0) < MESSAGES_PER_CHAT]
    extra = [chat for chat in ours if received.get(chat, 0) > MESSAGES_PER_CHAT]
    duplicates = sum(final["duplicates"].get(chat, 0) for chat in ours)
    print(f"lessons sent: {sent}/{len(ids)} in {lessons_took:.0f}s")
    print(f"quizzes delivered: {complete}/{len(ids)} in a further {quiz_took:.0f}s")
    print(f"chats short of their messages: {len(short)}; with more: {len(extra)}; duplicate messages: {duplicates}")
    print(f"429s answered by the fake API: {final['flood_waits']}")
    ok = sent == len(ids) and not short and not extra and not duplicates
    print("OK" if ok else "FAILED")
    return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Load test of the lesson and quiz delivery path.")
    parser.add_argument("--learners", type=int, default=200)
    parser.add_argument("--fake", default="http://fake-telegram:8081", help="the fake Bot API (for /stats)")
    parser.add_argument("--timeout", type=float, default=1800, help="seconds to wait for each phase")
    return asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
