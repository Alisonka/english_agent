from datetime import time
from functools import lru_cache
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from english_agent.models.cefr import Cefr
from english_agent.models.schedule import LearnerSchedule


class Settings(BaseSettings):
    """Runtime configuration. Values come from env vars or a local .env file."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    anthropic_api_key: SecretStr = Field(default=SecretStr(""))
    # Claude API model ids. Haiku 5.5 supports forced tool_choice (needed by the writer).
    research_model: str = "claude-haiku-5-5"
    writer_model: str = "claude-haiku-5-5"
    llm_max_tokens: int = 16000  # includes thinking

    # The Critic checks every written step and cheat sheet before a learner sees it: another model
    # than the writer, so it does not approve its own mistakes. Empty CRITIC_MODEL turns it off.
    critic_model: str = "claude-sonnet-5-5"
    critic_effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    critic_max_revisions: int = Field(default=1, ge=0, le=3)  # rewrites per step before the run fails
    # The Reflector reads a learner's new errors about once a day and names what keeps going wrong;
    # the grader, the Planner and the cheat sheet use it. Empty REFLECTOR_MODEL turns it off.
    reflector_model: str = "claude-sonnet-5-5"
    reflector_effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    # The Mentor plans each learner's next day in the evening. off: the deterministic policy plans;
    # shadow: the Mentor plans too, its plan is stored beside the executed fallback; live: its plan runs.
    mentor_mode: Literal["off", "shadow", "live"] = "off"
    mentor_model: str = "claude-opus-5-5"
    mentor_effort: Literal["low", "medium", "high", "xhigh", "max"] = "high"
    # events: a session only for a repeated failure, a suspected gap, a return, an open hypothesis or a
    # quiz the learner called too hard.
    mentor_triggers: Literal["events", "always"] = "events"
    mentor_evening_time: time = time(21, 0)  # local time; a session starts within the next 10 minutes
    mentor_max_steps: int = Field(default=12, ge=3, le=30)
    mentor_max_subagents: int = Field(default=3, ge=0, le=10)
    mentor_max_calls: int = Field(default=30, ge=5)  # every model call of the session, subagents included
    mentor_max_cost_usd: float = Field(default=0.5, gt=0)
    mentor_timeout_seconds: float = Field(default=300, gt=0)
    # One content run (research + plan + steps + reviews + cheat sheet) stops past these limits.
    content_run_max_calls: int = Field(default=60, ge=10)
    content_run_max_cost_usd: float = Field(default=2.0, gt=0)

    cache_dir: Path = Path(".cache")
    sitemap_ttl_days: int = 7  # days a cached sitemap stays fresh
    http_timeout_seconds: float = 20.0
    http_user_agent: str = "english-agent/0.1"

    research_max_steps: int = 12
    research_max_fetches_per_site: int = 2
    research_page_char_limit: int = 40_000  # grammar articles on these sites run 15-35k chars

    # Telegram delivery. Token from @BotFather. Learners register themselves with /start;
    # TELEGRAM_CHAT_ID is only the chat command-line runs act on (`pipeline`, `telegram ping`, ...).
    telegram_bot_token: SecretStr = Field(default=SecretStr(""))
    telegram_chat_id: str = ""
    telegram_api_base: str = "https://api.telegram.org"  # a fake Bot API in load tests
    # Webhook mode (off when empty): the public HTTPS URL Telegram posts updates to.
    telegram_webhook_url: str = ""
    telegram_webhook_secret: SecretStr = Field(default=SecretStr(""))
    telegram_webhook_port: int = Field(default=8080, ge=1, le=65535)
    # Outgoing rate limits, below Telegram's ~30 msg/s per bot and 1 msg/s per chat.
    telegram_global_rate_per_second: float = Field(default=25.0, gt=0)
    telegram_chat_rate_per_second: float = Field(default=1.0, gt=0)
    admin_chat_id: str = ""  # where operational alerts go; empty = alerts are only logged
    # The bot alerts when the newest database backup (scripts/pg_backup.sh records each one) is older
    # than this, or none was ever made. 0: backups are not watched (a laptop, a load test).
    backup_stale_hours: int = Field(default=36, ge=0)

    # Learner's CEFR level: picks which curriculum/<level>_topics.yaml is taught.
    # Default for a new learner only: once the learner picks a level in the bot, the
    # choice stored in the `learners` table wins.
    learner_cefr: Cefr = "A2"

    # PostgreSQL, e.g. postgresql+psycopg://english_agent:<pw>@localhost:5432/english_agent.
    database_url: SecretStr = Field(default=SecretStr(""))
    # Connections per process (bot, worker): pool_size kept open, max_overflow more under load.
    db_pool_size: int = Field(default=5, ge=1)
    db_max_overflow: int = Field(default=5, ge=0)

    # Redis: the job queue, de-duplication keys, the shared Telegram rate limit, the sitemap cache.
    # e.g. redis://localhost:6379/0. Holds no state that is not also in PostgreSQL.
    redis_url: SecretStr = Field(default=SecretStr(""))

    # Defaults for a new learner, who then keeps their own (/time, /timezone).
    lesson_send_time: time = time(9, 0)
    timezone: str = "Europe/Moscow"
    # A lesson not sent within this many hours after its send time is not sent that day.
    lesson_catch_up_hours: int = Field(default=6, ge=1, le=23)
    # A learner who answered nothing for this many days in a row is paused, with a note on how to
    # come back (/resume): nobody gets a step, a quiz and a task a day for weeks unread. 0: never.
    inactivity_pause_days: int = Field(default=7, ge=0)

    # Practice after the lesson: the quiz QUIZ_DELAY_MINUTES after the lesson, the translation
    # task at TRANSLATION_SEND_TIME but at least PRACTICE_GAP_MINUTES after the quiz; nothing
    # is sent after PRACTICE_CUTOFF_TIME (local time). QUIZ_DELAY_MINUTES and
    # TRANSLATION_SEND_TIME are defaults for new learners; the gap and the cutoff apply to everyone.
    quiz_delay_minutes: int = Field(default=60, ge=0, le=12 * 60)
    translation_send_time: time = time(18, 0)
    practice_gap_minutes: int = Field(default=60, ge=0)
    practice_cutoff_time: time = time(22, 0)

    # Spaced repetition (FSRS): the recall probability reviews aim for, and the longest gap between them.
    fsrs_desired_retention: float = Field(default=0.9, gt=0.5, lt=1.0)
    fsrs_maximum_interval_days: int = Field(default=180, ge=1)

    # Grades the learner's translation; effort is the Claude API `output_config.effort`.
    grader_model: str = "claude-haiku-5-5"
    grader_effort: Literal["low", "medium", "high", "xhigh", "max"] = "high"
    # The Interlocutor answers learners' questions about the material (/ask). Empty TUTOR_MODEL: off.
    tutor_model: str = "claude-sonnet-5-5"
    tutor_daily_limit: int = Field(default=10, ge=0)
    # The Examiner writes the exam report's summary and recommendations (verdicts are code's). Empty: templates.
    examiner_model: str = "claude-sonnet-5-5"
    # A disputed grade is checked again, independently, by a stronger model. Empty ARBITER_MODEL: off.
    arbiter_model: str = "claude-opus-5-5"
    arbiter_effort: Literal["low", "medium", "high", "xhigh", "max"] = "high"

    # Claude API client: per-request timeout, SDK retries (429/5xx/overloaded, with backoff), and
    # how many requests one process keeps in flight (the account's rate limit is shared by all).
    llm_timeout_seconds: float = Field(default=120.0, gt=0)
    llm_max_retries: int = Field(default=4, ge=0)
    llm_max_concurrency: int = Field(default=3, ge=1)
    # What the model may cost in a UTC day, all processes together (estimated prices); 0: no ceiling.
    # Background work stops at 80 % of it, so gradings and tutor answers keep the rest (llm/spend.py).
    llm_daily_budget_usd: float = Field(default=0, ge=0)

    # Background jobs: how often a failing job is retried, and when a claimed piece of work
    # (a lesson being sent, a lesson being written) is considered abandoned by a dead worker.
    # Which job stream this worker reads: "interactive" (a learner is waiting), "delivery" (the day's
    # scheduled sends) or "batch" (long model work).
    job_queue: Literal["batch", "delivery", "interactive"] = "batch"
    job_max_attempts: int = Field(default=5, ge=1)
    lesson_claim_stale_minutes: int = Field(default=10, ge=1)
    content_generation_stale_minutes: int = Field(default=20, ge=1)

    # Prometheus /metrics of this process (the bot, each worker); 0 turns it off.
    metrics_port: int = Field(default=0, ge=0, le=65535)

    log_format: Literal["text", "json"] = "text"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    # OpenTelemetry: OTLP/HTTP base endpoint (e.g. http://localhost:4318 for local
    # Jaeger). Empty = tracing disabled; spans become no-ops. Uses the standard
    # OTEL_EXPORTER_OTLP_ENDPOINT env var name.
    otel_exporter_otlp_endpoint: str = ""
    # The share of routine traces kept (the minute tick, the day's sends, bot updates): 1.0 keeps
    # them all, 0.1 one in ten. Traces of model work are always kept.
    traces_sample_ratio: float = Field(default=1.0, ge=0, le=1)
    # Put what was sent to the model on `llm.chat` spans too, not only what it answered. Off by
    # default: a prompt carries the learner's own sentences and whole fetched pages.
    trace_llm_input: bool = False

    @field_validator("timezone")
    @classmethod
    def known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as error:
            raise ValueError(f"unknown timezone {value!r}") from error
        return value

    def default_schedule(self) -> LearnerSchedule:
        """The schedule a new learner starts with."""
        return LearnerSchedule(
            timezone=self.timezone,
            lesson_send_time=self.lesson_send_time,
            translation_send_time=self.translation_send_time,
            quiz_delay_minutes=self.quiz_delay_minutes,
        )


@lru_cache(maxsize=2)
def get_settings() -> Settings:
    """The process's settings, read once: `Settings()` re-reads .env and the environment on every call."""
    return Settings()
