"""Prometheus metrics: what to graph and alert on. Each process serves its own /metrics.

    METRICS_PORT=9100   # the bot and every worker expose http://<host>:9100/metrics (0 = off)

Counters are cheap and never raise; label values are bounded (task names, models, Bot API
methods), never chat ids.
"""

from __future__ import annotations

import logging

from prometheus_client import Counter, Histogram, start_http_server

log = logging.getLogger(__name__)

JOBS = Counter("english_agent_jobs_total", "Jobs finished, by task and outcome", ["task", "outcome"])
JOB_SECONDS = Histogram(
    "english_agent_job_duration_seconds",
    "Job run time",
    ["task"],
    buckets=(0.1, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300, 600, 1200),
)
JOB_WAIT_SECONDS = Histogram(
    "english_agent_job_wait_seconds",
    "Time a job waited in its stream before a worker started it",
    ["task", "queue"],
    buckets=(0.1, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300, 600, 1800),
)
LLM_TOKENS = Counter("english_agent_llm_tokens_total", "Claude API tokens", ["model", "kind"])
LLM_COST = Counter("english_agent_llm_cost_usd_total", "Estimated Claude API cost in USD", ["model"])
LLM_ERRORS = Counter("english_agent_llm_errors_total", "Claude API calls that failed after SDK retries", ["kind"])
LLM_BUDGET_REFUSALS = Counter(
    "english_agent_llm_budget_refusals_total", "Model calls not made: the day's budget was reached", ["scope"]
)
for _scope in ("background", "interactive"):  # born at zero: the alert fires on the first refusal
    LLM_BUDGET_REFUSALS.labels(_scope)
TELEGRAM_REQUESTS = Counter(
    "english_agent_telegram_requests_total", "Bot API requests, by method and outcome", ["method", "outcome"]
)
TELEGRAM_FLOOD_WAIT = Counter(
    "english_agent_telegram_retry_after_seconds_total", "Seconds waited because Telegram answered 429"
)
LESSONS_SENT = Counter("english_agent_lessons_sent_total", "Lessons delivered to a learner", ["cefr"])
LESSONS_FAILED = Counter("english_agent_lessons_failed_total", "Lesson attempts that failed", ["final"])
# A labelled series appears on its first increment, and `increase()` cannot see a series born at 1:
# the one an alert fires on at the first failure exists from the start, at zero.
LESSONS_FAILED.labels("true")
LEARNERS_PAUSED = Counter("english_agent_learners_paused_total", "Learners the course paused", ["reason"])
LEARNERS_PAUSED.labels("inactive")  # born at zero, like the series above: the first pause is an increase too
LEARNERS_ERASED = Counter("english_agent_learners_erased_total", "Learners who had their data deleted (/forget)")
ALERTS = Counter("english_agent_alerts_total", "Operational alerts raised", ["kind"])
CONTENT_RUNS = Counter("english_agent_content_runs_total", "Topic content runs, by outcome", ["outcome"])
REVIEWS = Counter("english_agent_reviews_total", "Critic reviews, by artifact and verdict", ["artifact", "verdict"])
REVIEW_ISSUES = Counter("english_agent_review_issues_total", "Issues the Critic reported, by kind", ["kind"])
REFLECTIONS = Counter("english_agent_reflections_total", "Reflector runs, by outcome", ["outcome"])
DIGESTS = Counter("english_agent_digests_sent_total", "Weekly digests delivered")
FEEDBACK = Counter("english_agent_feedback_total", "What learners said with the feedback buttons", ["about", "value"])
ARBITRATIONS = Counter("english_agent_arbitrations_total", "Disputed grades, by the Arbiter's ruling", ["outcome"])
MENTOR_SESSIONS = Counter("english_agent_mentor_sessions_total", "Mentor sessions, by outcome", ["outcome"])
POLICY_REFUSALS = Counter("english_agent_policy_refusals_total", "Day plans refused by the policy layer", ["rule"])
MENTOR_STEPS = Histogram(
    "english_agent_mentor_steps", "Orchestrator steps per Mentor session", buckets=(2, 4, 6, 8, 10, 12, 20)
)
MENTOR_COST = Histogram(
    "english_agent_mentor_cost_usd", "Estimated cost per Mentor session", buckets=(0.01, 0.05, 0.1, 0.2, 0.5, 1)
)


def serve_metrics(port: int) -> None:
    """Start the /metrics endpoint in a background thread of this process (no-op for port 0)."""
    if port <= 0:
        return
    start_http_server(port)
    log.info("metrics on :%d/metrics", port)
