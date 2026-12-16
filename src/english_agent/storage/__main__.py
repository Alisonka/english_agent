"""Storage maintenance commands.

uv run python -m english_agent.storage setup-graphs  # LangGraph's tables; run before `alembic upgrade head`
uv run python -m english_agent.storage set-schedule --chat 42 --lesson-time 08:30  # one learner's schedule
"""

from __future__ import annotations

import argparse
import asyncio
import logging
from datetime import date, time

from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from english_agent.config import get_settings
from english_agent.logs import configure_logging
from english_agent.models.schedule import LearnerSchedule, parse_clock
from english_agent.storage.graphs import setup_graph_storage
from english_agent.storage.repositories import open_stores

log = logging.getLogger(__name__)


def _clock(text: str) -> time:
    clock = parse_clock(text)
    if clock is None:
        raise argparse.ArgumentTypeError(f"not a time of day: {text!r} (use HH:MM)")
    return clock


async def _set_schedule(args: argparse.Namespace) -> int:
    """Set one learner's schedule; every option left out takes its value from the settings (.env)."""
    settings = get_settings()
    chat_id = args.chat or settings.telegram_chat_id
    if not chat_id:
        log.error("pass --chat or set TELEGRAM_CHAT_ID")
        return 2
    defaults = settings.default_schedule()
    try:
        schedule = LearnerSchedule(
            timezone=args.timezone or defaults.timezone,
            lesson_send_time=args.lesson_time or defaults.lesson_send_time,
            translation_send_time=args.translation_time or defaults.translation_send_time,
            quiz_delay_minutes=defaults.quiz_delay_minutes if args.quiz_delay is None else args.quiz_delay,
        )
    except ValidationError as error:
        log.error("invalid schedule: %s", error)
        return 2
    async with open_stores(settings) as stores:
        if stores is None:
            log.error("DATABASE_URL must be set")
            return 2
        try:
            if await stores.learners.get(chat_id) is None:
                log.error("no learner with chat id %s", chat_id)
                return 1
            record = await stores.learners.set_schedule(chat_id, schedule)
            if args.started_on is not None:
                record = await stores.learners.start_course(chat_id, args.started_on)
        except SQLAlchemyError as error:
            log.error("could not set the schedule: %s", error)
            return 1
    assert record is not None
    print(
        f"learner {record.id} (chat {record.telegram_chat_id}): {record.timezone}, "
        f"lesson {record.lesson_send_time:%H:%M}, translation {record.translation_send_time:%H:%M}, "
        f"quiz +{record.quiz_delay_minutes} min, started {record.curriculum_started_on}"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Storage maintenance commands.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("setup-graphs", help="create or upgrade LangGraph's tables; safe to run again")
    schedule = commands.add_parser(
        "set-schedule", help="set a learner's schedule; options left out take the values from the settings"
    )
    schedule.add_argument("--chat", help="the learner's chat id (default: TELEGRAM_CHAT_ID)")
    schedule.add_argument("--timezone", help="IANA time zone, e.g. Europe/Moscow (default: TIMEZONE)")
    schedule.add_argument("--lesson-time", type=_clock, help="HH:MM (default: LESSON_SEND_TIME)")
    schedule.add_argument("--translation-time", type=_clock, help="HH:MM (default: TRANSLATION_SEND_TIME)")
    schedule.add_argument("--quiz-delay", type=int, help="minutes after the lesson (default: QUIZ_DELAY_MINUTES)")
    schedule.add_argument(
        "--started-on", type=date.fromisoformat, help="course start YYYY-MM-DD, only if the learner has none"
    )
    args = parser.parse_args(argv)
    settings = get_settings()
    configure_logging(settings)

    if args.command == "setup-graphs":
        if not settings.database_url.get_secret_value():
            log.error("DATABASE_URL must be set")
            return 2
        asyncio.run(setup_graph_storage(settings))
        return 0
    if args.command == "set-schedule":
        return asyncio.run(_set_schedule(args))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
