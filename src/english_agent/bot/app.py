"""Building the dispatcher: the handlers, a trace per update, the command menu."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware, Bot, Dispatcher
from aiogram.types import BotCommand, TelegramObject, Update
from opentelemetry.trace import SpanKind

from english_agent.bot.deps import BotDeps
from english_agent.bot.handlers import COMMANDS, build_router
from english_agent.telegram.sender import TelegramError
from english_agent.tracing import get_tracer

log = logging.getLogger(__name__)

ALLOWED_UPDATES = ["message", "callback_query", "poll_answer"]


class TraceUpdates(BaseMiddleware):
    """One trace per update: its queries, Redis calls and Telegram replies, and a link for the jobs it enqueues."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        with get_tracer().start_as_current_span("bot.update", kind=SpanKind.SERVER) as span:
            if isinstance(event, Update):
                span.set_attribute("update.type", event.event_type)
            return await handler(event, data)


def build_dispatcher(deps: BotDeps) -> Dispatcher:
    """A dispatcher whose handlers get `deps` injected by name."""
    dispatcher = Dispatcher(deps=deps)
    dispatcher.update.outer_middleware(TraceUpdates())
    dispatcher.include_router(build_router())
    dispatcher.startup.register(_register_commands)
    return dispatcher


async def _register_commands(bot: Bot) -> None:
    """Make the commands show in the bot's `/` menu; a failure is not a reason to stay down."""
    try:
        await bot.set_my_commands([BotCommand(command=name, description=text) for name, text in COMMANDS])
    except TelegramError as error:
        log.warning("could not register commands: %s", error)
