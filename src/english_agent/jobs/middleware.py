"""One middleware for every job: a trace of its own (linked to the code that enqueued it), log
fields, metrics (how long it waited for a worker, how long it ran, how it ended), and an alert when
a job fails for good (no retry left, or not retryable).

A job is the root of its trace, not a child of the enqueuer's: one tick enqueues the sends of every
learner due that minute, and as children they would all land in the tick's trace. A span link keeps
the way back to the enqueuer."""

from __future__ import annotations

import time
from contextvars import Token
from typing import Any

from opentelemetry import context as otel_context
from opentelemetry import propagate, trace
from opentelemetry.context import Context
from opentelemetry.trace import Link, Span, SpanKind, Status, StatusCode
from taskiq import TaskiqMessage, TaskiqMiddleware, TaskiqResult

from english_agent.logs import pop, push
from english_agent.metrics import JOB_SECONDS, JOB_WAIT_SECONDS, JOBS
from english_agent.tracing import forget_learner, get_tracer

_TRACE_LABEL = "otel"  # W3C trace context of the code that enqueued the job: the job's span links to it
_ENQUEUED_LABEL = "enqueued_at"  # wall-clock time of the enqueue; every process shares the host's clock


class JobMiddleware(TaskiqMiddleware):
    def __init__(self, retryable: tuple[type[BaseException], ...], max_retries: int = 3) -> None:
        super().__init__()
        self._retryable, self._max_retries = retryable, max_retries
        self._running: dict[str, tuple[Span, Token[Context], Token[dict[str, Any] | None], float]] = {}

    def pre_send(self, message: TaskiqMessage) -> TaskiqMessage:
        message.labels[_ENQUEUED_LABEL] = time.time()
        carrier: dict[str, str] = {}
        propagate.inject(carrier)
        if carrier:
            message.labels[_TRACE_LABEL] = carrier
        return message

    def pre_execute(self, message: TaskiqMessage) -> TaskiqMessage:
        enqueued = message.labels.get(_ENQUEUED_LABEL)
        if isinstance(enqueued, int | float):
            queue = str(message.labels.get("queue_name", ""))
            JOB_WAIT_SECONDS.labels(message.task_name, queue).observe(max(0.0, time.time() - enqueued))
        carrier = message.labels.get(_TRACE_LABEL)
        origin = trace.get_current_span(propagate.extract(carrier)).get_span_context() if carrier else None
        links = [Link(origin)] if origin is not None and origin.is_valid else []
        forget_learner()
        span = get_tracer().start_span(
            f"job.{message.task_name}", context=Context(), kind=SpanKind.CONSUMER, links=links
        )
        span.set_attribute("job.id", message.task_id)
        span.set_attribute("job.retries", int(message.labels.get("_retries", 0)))
        attached = otel_context.attach(trace.set_span_in_context(span))
        fields = push(job=message.task_name, job_id=message.task_id)
        self._running[message.task_id] = (span, attached, fields, time.monotonic())
        return message

    def _final(self, message: TaskiqMessage, exception: BaseException) -> bool:
        if not message.labels.get("retry_on_error") or not isinstance(exception, self._retryable):
            return True
        retries = int(message.labels.get("_retries", 0)) + 1
        return retries >= int(message.labels.get("max_retries", self._max_retries))

    async def on_error(self, message: TaskiqMessage, result: TaskiqResult[Any], exception: BaseException) -> None:
        running = self._running.get(message.task_id)
        if running is not None:
            running[0].record_exception(exception)
            running[0].set_status(Status(StatusCode.ERROR, str(exception)))
        if self._final(message, exception):
            deps = getattr(self.broker.state, "deps", None)
            alerts = getattr(getattr(deps, "runtime", None), "alerts", None)
            if alerts is not None:
                await alerts.alert(f"job {message.task_name} failed", f"{type(exception).__name__}: {exception}")

    def post_execute(self, message: TaskiqMessage, result: TaskiqResult[Any]) -> None:
        running = self._running.pop(message.task_id, None)
        JOBS.labels(message.task_name, "error" if result.is_err else "ok").inc()
        if running is None:
            return
        span, attached, fields, started = running
        JOB_SECONDS.labels(message.task_name).observe(time.monotonic() - started)
        span.end()
        otel_context.detach(attached)
        forget_learner()  # what follows the job in this task (the stream's ack) is no part of the learner's trace
        pop(fields)
