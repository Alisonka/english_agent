# english-agent

Daily A2 English grammar lessons, researched from curated Russian-language
learning sites and written up by an LLM. The project researches a grammar topic
against live sources, then produces a structured, validated lesson.

## How it works

```mermaid
flowchart LR
    topic["Curriculum topic (curriculum/*.yaml)"] --> research[ResearchAgent]
    research -->|"reads live sites via sitemaps"| sources[("englex.ru / skyeng.ru / skysmart.ru")]
    research --> notes[TopicNotes]
    notes --> plan[plan_topic]
    plan --> steps["write_step x N (+ re-teach) and write_summary"]
    steps --> critic["Critic (second model): accept, or one rewrite"]
    critic -->|"checked"| content["Validated TopicContent (JSON)"]
    content --> telegram["Telegram (one step a day, then the cheat sheet)"]
```

- **Research** ([src/english_agent/research/](src/english_agent/research/)): an
  agent crawls sitemaps and reads grammar articles from three curated sources
  (`englex.ru`, `skyeng.ru`, `skysmart.ru`), returning structured notes.
- **Generation** ([src/english_agent/session_runner.py](src/english_agent/session_runner.py)):
  a topic is taught over **1–4 short daily steps**, not one long lesson. The planner
  ([topic_planner.py](src/english_agent/topic_planner.py)) splits the research notes into ordered
  steps; the step writer ([step_writer.py](src/english_agent/step_writer.py)) turns each
  into a `LessonStep` (a scannable message plus a practice bank, with an `alt` re-teach
  variant); the summary writer ([summary_writer.py](src/english_agent/summary_writer.py))
  builds the end-of-topic cheat sheet. Before any learner sees them, the Critic
  ([critic.py](src/english_agent/critic.py), `CRITIC_MODEL`, another model than the writer)
  checks every step and the cheat sheet against the research notes and the level, answers each
  quiz question itself (a key that differs from its answer blocks the step) and sends a step
  with blocking issues back for one rewrite; a step still rejected fails the run, which is
  retried later. The runner holds the run to `CONTENT_RUN_MAX_CALLS` / `CONTENT_RUN_MAX_COST_USD`
  and stores a report of it (stages, calls, cost, rewrites) in `lesson_contents.run`. The whole
  `TopicContent` is written once per (topic, level) and shared. Provenance and `sources` are code-owned. Lessons stored in
  the old single-lesson schema (`Lesson`) are still read, but no longer written.
- **Telegram** ([src/english_agent/telegram/](src/english_agent/telegram/)): renders a
  step as one short HTML message (a hook, one key idea, three examples with the Russian
  behind a spoiler, a self-check, a progress bar and a "tomorrow" teaser) and the cheat
  sheet with the learner's weak points, and sends them through the Bot API.
- **Pipeline** ([src/english_agent/pipeline.py](src/english_agent/pipeline.py)): walks
  the course one step a day ([progression.py](src/english_agent/progression.py)),
  advancing by step, re-teaching a step whose accuracy stays below 60 % over two days,
  and sending a topic's cheat sheet when the learner moves on.
- **Practice** ([src/english_agent/practice.py](src/english_agent/practice.py),
  [src/english_agent/practice_select.py](src/english_agent/practice_select.py),
  [src/english_agent/grader.py](src/english_agent/grader.py)): what a day's practice reviews
  besides today's step is decided by the Planner ([planner.py](src/english_agent/planner.py))
  from the learner's own FSRS cards: the quiz (`QUIZ_DELAY_MINUTES` after the step) has two
  questions on today's step, one on the topic's least-recalled earlier step and one to three
  older items that are due (most overdue first, else the least recalled); the translation task
  (`TRANSLATION_SEND_TIME`) adds to two sentences on today's step one on an item missed in that
  morning's quiz, else a due one. Questions asked in the last 60 days are avoided.
  Poll answers and the translation are stored, wrong answers go to the `errors` table, and
  the translation is graded by `GRADER_MODEL` (corrections and an explanation in Russian,
  with a button to dispute the grade).

## Reproducibility (provenance)

Every `Lesson` and `ResearchResult` carries a `provenance` passport so you can
trace exactly how it was produced: the pipeline version, the LLM model id, the
content fingerprints of the prompts used, the data schema version, and the
curriculum version. Component versions live in one place,
[src/english_agent/versions.py](src/english_agent/versions.py). Bump a
`SCHEMA_VERSIONS` entry when a model's shape changes; prompt fingerprints update
automatically from the prompt files.

## Tracing (OpenTelemetry)

The pipeline is instrumented with [OpenTelemetry](https://opentelemetry.io/): one
run becomes a trace whose spans mirror the pipeline, so you can see where time and
tokens go.

```mermaid
flowchart TD
    pipelineRun["pipeline.run"] --> researchRun["research.run"]
    pipelineRun --> writeLesson["topic.generate (planner, writer.write_step, writer.write_summary)"]
    pipelineRun --> sendLesson["POST sendMessage (the day's step)"]
    researchRun --> llmChat["llm.chat (tokens)"]
    researchRun --> toolSpans["tool.search_site / tool.fetch_page / tool.finish"]
    toolSpans --> httpGet["GET englex.ru/... (auto httpx span)"]
    writeLesson --> llmChat2["llm.chat"]
    sendLesson --> httpPost["POST api.telegram.org (token redacted)"]
```

Tracing is **off unless `OTEL_EXPORTER_OTLP_ENDPOINT` is set** (see
[src/english_agent/tracing.py](src/english_agent/tracing.py)): with no endpoint
the tracer is a no-op, so CI and normal runs are unaffected. HTTP spans come for
free via `opentelemetry-instrumentation-httpx`; the Telegram bot token is scrubbed
from captured URLs.

Each `llm.chat` span carries token usage, an estimated `gen_ai.usage.cost_usd`, and
a `gen_ai.content.completion` event with *what the model answered* - its text and
tool-call arguments, i.e. the research notes (`finish`) and the finished lesson
(`submit_lesson`). Prompts and fetched page *text* are never put on spans. Because
the capture only happens on recording spans, it costs nothing when tracing is off
(no endpoint configured).

The cost is estimated locally from token counts using the price table in
[src/english_agent/llm/pricing.py](src/english_agent/llm/pricing.py) (the API does
not return a price). Keep that table in sync with Anthropic's pricing; a model that
is not listed there simply gets no cost attribute.

To view traces locally, run [Jaeger](https://www.jaegertracing.io/) with the
provided [docker-compose.yml](docker-compose.yml):

```bash
# 1. Start Jaeger (OTLP collector + storage + UI)
docker compose up -d

# 2. Run the pipeline with tracing on (prints the topic content, does not send it)
OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318 \
  uv run python -m english_agent.pipeline --topic there_is_are --no-send
# --no-store instead of --no-send also sends every step and the cheat sheet to TELEGRAM_CHAT_ID

# 3. Open the Jaeger UI and pick the "english-agent" service
open http://localhost:16686

# 4. Stop Jaeger when done (in-memory traces are lost)
docker compose down
```

On the server every service already exports to the `jaeger` service of the same
compose stack (it keeps the last `JAEGER_MAX_TRACES` traces in memory, 50 000 by
default). To send traces to another OTLP/HTTP backend instead, set `TRACES_ENDPOINT`
and `TRACES_HEADERS` in `.env`; the code does not change. For
[Langfuse](https://langfuse.com/integrations/native/opentelemetry), which reads the
`gen_ai.*` attributes of `llm.chat` as model calls with tokens and cost:

```bash
TRACES_ENDPOINT=https://cloud.langfuse.com/api/public/otel
TRACES_HEADERS=Authorization=Basic <base64 of public-key:secret-key>
```

A job that works for one learner names them on its trace as `user.id` (the learner's
row id: a pseudonym, never the chat id) and their study day as `session.id`, the two
attributes trace backends group by.

## Requirements

- Python >= 3.12
- [uv](https://docs.astral.sh/uv/) for dependency management
- An Anthropic API key (Claude)
- A Telegram bot token (from [@BotFather](https://t.me/BotFather)) to receive lessons

## Setup

```bash
# 1. Install dependencies into a local .venv
uv sync

# 2. Create your local env file and fill in the API key and bot token
cp .env.example .env
# then edit .env and set ANTHROPIC_API_KEY=... and TELEGRAM_BOT_TOKEN=...

# 3. Open your bot in Telegram and send it /start (bots cannot message you first),
#    then find your chat id and put it into .env as TELEGRAM_CHAT_ID
uv run python -m english_agent.telegram chats

# 4. Check delivery
uv run python -m english_agent.telegram ping
```

Configuration is read from environment variables or a local `.env` file (see
[src/english_agent/config.py](src/english_agent/config.py)). Never commit `.env`.

### Environment variables

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `ANTHROPIC_API_KEY` | yes | – | Anthropic (Claude) API key |
| `TELEGRAM_BOT_TOKEN` | for sending | – | Bot token from @BotFather |
| `TELEGRAM_CHAT_ID` | for CLI runs | – | The chat command-line runs act on (`pipeline`, `telegram ping`, `storage set-schedule`); learners register with /start |
| `CURRICULUM_START_DATE` | for `--no-send` previews | – | Course day 1 (`YYYY-MM-DD`) when previewing the topic of a day |
| `DATABASE_URL` | for sending | – | PostgreSQL URL, `postgresql+psycopg://english_agent:<pw>@localhost:5432/english_agent` (compose sets it for its services) |
| `POSTGRES_PASSWORD` | for compose | – | Password of the compose `postgres` service; use a URL-safe one (`openssl rand -hex 24`) |
| `LESSON_SEND_TIME` | no | `09:00` | A new learner's lesson time (each learner then sets their own with /time) |
| `TIMEZONE` | no | `Europe/Moscow` | A new learner's time zone (/timezone), and "today" for CLI previews |
| `LEARNER_CEFR` | no | `A2` | Level of a new learner; the level chosen with /level wins |
| `QUIZ_DELAY_MINUTES` | no | `60` | A new learner's delay of the quiz polls after the lesson |
| `TRANSLATION_SEND_TIME` | no | `18:00` | A new learner's translation task time (/translation) |
| `PRACTICE_GAP_MINUTES` | no | `60` | Minimum gap between the quiz and the translation task |
| `PRACTICE_CUTOFF_TIME` | no | `22:00` | No practice is sent after this local time |
| `GRADER_MODEL` | no | `claude-haiku-5-5` | Model that grades the learner's translation |
| `GRADER_EFFORT` | no | `high` | Claude API `output_config.effort` for the grader |
| `FSRS_DESIRED_RETENTION` | no | `0.9` | Recall probability the review schedule aims for |
| `FSRS_MAXIMUM_INTERVAL_DAYS` | no | `180` | Longest gap between two reviews of an item |
| `RESEARCH_MODEL` | no | `claude-haiku-5-5` | Model used by the research agent |
| `WRITER_MODEL` | no | `claude-haiku-5-5` | Model used by the lesson writer |
| `CRITIC_MODEL` | no | `claude-sonnet-5-5` | Model that reviews every written step and cheat sheet; empty turns the Critic off |
| `CRITIC_EFFORT` | no | `medium` | Claude API `output_config.effort` for the Critic |
| `CRITIC_MAX_REVISIONS` | no | `1` | Rewrites the Critic may ask for per step before the run fails |
| `MENTOR_TRIGGERS` | no | `events` | `events`: a Mentor session only for a repeated failure, a suspected gap, a return or an open hypothesis; `always`: every day with new evidence |
| `CONTENT_RUN_MAX_CALLS` / `CONTENT_RUN_MAX_COST_USD` | no | `60` / `2.0` | Limits of one topic's content run (research, writing, reviews) |
| `REFLECTOR_MODEL` | no | `claude-sonnet-5-5` | Model that reads a learner's new errors and names what keeps going wrong; empty turns the Reflector off |
| `REFLECTOR_EFFORT` | no | `medium` | Claude API `output_config.effort` for the Reflector |
| `LLM_MAX_TOKENS` | no | `16000` | Max tokens per LLM call |
| `RESEARCH_MAX_STEPS` | no | `12` | Max research agent steps |
| `RESEARCH_MAX_FETCHES_PER_SITE` | no | `2` | Max page fetches per site |
| `RESEARCH_PAGE_CHAR_LIMIT` | no | `40000` | Max chars read per page |
| `SITEMAP_TTL_DAYS` | no | `7` | Days a cached sitemap stays fresh |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | no | – | OTLP/HTTP endpoint for traces (e.g. `http://localhost:4318`); unset disables tracing. Compose sets it for its services |
| `TRACES_ENDPOINT` / `TRACES_HEADERS` | for compose | the stack's Jaeger / – | Another OTLP/HTTP backend for the compose services' traces, and its auth headers (see Tracing) |
| `JAEGER_MAX_TRACES` | for compose | `50000` | Traces the compose `jaeger` service keeps in memory |
| `GRAFANA_PASSWORD` | for compose | `admin` | Grafana's admin password in the `observability` profile (the default must be changed at the first login) |
| `HTTP_TIMEOUT_SECONDS` | no | `20` | Timeout of research and Telegram HTTP requests |
| `HTTP_USER_AGENT` | no | `english-agent/0.1` | User-Agent of research page fetches |
| `CACHE_DIR` | no | `.cache` | Where sitemaps are cached on disk |
| `LLM_TIMEOUT_SECONDS` | no | `120` | Timeout of one Claude API request |
| `LLM_MAX_RETRIES` | no | `4` | Retries of a Claude API request on 429, 5xx and overloaded, with backoff |
| `LLM_MAX_CONCURRENCY` | no | `3` | Claude API requests one process keeps in flight |
| `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` | no | `5` / `5` | PostgreSQL connections per process, kept open / extra under load |
| `REDIS_URL` | for the worker | – | Redis for the job queue, de-duplication and rate limits, e.g. `redis://localhost:6379/0` |
| `TELEGRAM_GLOBAL_RATE_PER_SECOND` | no | `25` | Outgoing Telegram messages per second, all chats together |
| `TELEGRAM_CHAT_RATE_PER_SECOND` | no | `1` | Outgoing Telegram messages per second to one chat |
| `TELEGRAM_API_BASE` | no | `https://api.telegram.org` | Bot API server (a fake one in load tests) |
| `TELEGRAM_WEBHOOK_URL` / `TELEGRAM_WEBHOOK_SECRET` / `TELEGRAM_WEBHOOK_PORT` | no | – / – / `8080` | Receive updates by webhook instead of long polling |
| `ADMIN_CHAT_ID` | no | – | Chat that receives operational alerts |
| `LESSON_CATCH_UP_HOURS` | no | `6` | A lesson not sent this long after its send time is not sent that day |
| `JOB_QUEUE` | no | `batch` | The job stream this worker reads: `batch`, `delivery` or `interactive` (compose sets it) |
| `JOB_MAX_ATTEMPTS` | no | `5` | Attempts of a failing background job |
| `LESSON_CLAIM_STALE_MINUTES` | no | `10` | A lesson claimed this long ago by a dead worker is taken over |
| `CONTENT_GENERATION_STALE_MINUTES` | no | `20` | A lesson being written this long ago by a dead worker is taken over |
| `LOG_FORMAT` | no | `text` | `json` for one JSON object per line (the server) |
| `LOG_LEVEL` | no | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR` |
| `METRICS_PORT` | no | `0` | Port of this process's Prometheus `/metrics` (0 = off; compose sets 9100) |

See [.env.example](.env.example) for the full template.

## Usage

Topic ids come from [curriculum/a2_topics.yaml](curriculum/a2_topics.yaml).

Run the full pipeline (research + write a lesson + send it to Telegram):

```bash
uv run python -m english_agent.pipeline --topic there_is_are
```

Add `--no-send` to only print the lesson without sending it. Without `--topic`
the pipeline sends the learner's next topic: the first topic of their level, by
order, they have not had yet, so a failed day, a pause or a missed day never loses
a topic. The learner is `TELEGRAM_CHAT_ID` unless `--chat` names another one.
`--no-send` without `--topic` previews the topic of a course day instead, counted
from `CURRICULUM_START_DATE` (`--date YYYY-MM-DD` picks the day). After the last
topic the learner hears "курс завершён" once and stops getting lessons until they
pick another level; a failed lesson is reported to the chat without error details
(those go to the log).

Sending needs PostgreSQL (`DATABASE_URL`): every sent lesson is recorded in the
`lessons` table, one per learner per day, and a run for a day whose lesson is
already sent does nothing. `--no-send` never touches the database; `--no-store`
sends without it.

### Learners and their schedule

Anyone who sends the bot /start becomes a learner and starts the course. Each
learner keeps their own schedule; `LESSON_SEND_TIME`, `TRANSLATION_SEND_TIME`,
`QUIZ_DELAY_MINUTES` and `TIMEZONE` are only what a new learner starts with:

| Command | What it does |
| --- | --- |
| `/start` | Register and start the course (again, after blocking the bot) |
| `/level`, `/mylevel` | Pick or show the CEFR level; progress is kept per level |
| `/time 09:00` | When the daily lesson comes, in the learner's time zone |
| `/translation 18:00` | When the translation task comes (at least `PRACTICE_GAP_MINUTES` after the quiz) |
| `/timezone Europe/Moscow` | The learner's IANA time zone |
| `/pause`, `/resume` | Stop and resume lessons and practice |
| `/status` | The current settings |

A lesson is due from the learner's send time for `LESSON_CATCH_UP_HOURS`
(a restart or a deploy inside that window still sends it); a failed day is not
retried that day, and its topic comes the next day. A learner who blocks the
bot is deactivated until they send /start again. To give an existing learner a
schedule other than the defaults, e.g. the values of an older `.env`:

```bash
uv run python -m english_agent.storage set-schedule --chat 42 --lesson-time 08:30 --timezone Asia/Vladivostok
```

### Running on the server

Everything runs on the server (`ssh vpn`) as one docker compose stack, see
[docker-compose.yml](docker-compose.yml):

- `postgres` — PostgreSQL 17, data in the `pgdata` volume, published on `127.0.0.1:5432` only;
- `redis` — Redis 7: the job queue (a Redis Stream), de-duplication keys, the Telegram
  rate budget shared by all processes and the sitemap cache. No state lives only here;
- `migrate` — runs `alembic upgrade head` once, before the others start;
- `bot` — `python -m english_agent.bot`: answers commands, quiz answers and
  translations (aiogram 3, long polling, updates handled concurrently) and hands
  gradings to the queue;
- `worker` — `taskiq worker` on the `batch` stream: long model work (writing topics ahead, the
  Mentor's sessions, profile refreshes), up to 16 jobs at once; scale it with
  `docker compose up -d --scale worker=2`;
- `worker-delivery` — the same worker on the `delivery` stream (`JOB_QUEUE=delivery`): the day's
  lessons and practice. Thousands of them share a minute and each mostly waits for Telegram's rate
  limits, so it runs up to 32 at once and never queues behind a content run;
- `worker-interactive` — the same worker on the `interactive` stream: gradings, disputes, tutor
  answers, exams and the scheduler's tick. A learner (or the clock) is waiting, so these never queue
  behind a wave of sends;
- `scheduler` — `taskiq scheduler`: exactly one; every minute it enqueues the job
  `schedule_tick`, which works out from PostgreSQL what is due and enqueues it;
  every six hours `prewarm_content` writes the next lesson of every active learner
  ahead of time;
- `jaeger` — traces from the bot and the workers;
- `prometheus`, `alertmanager`, `grafana` — the `observability` profile, started with
  `docker compose --profile observability up -d`: metrics of the bot and every worker, the
  alert rules of [deploy/prometheus/alerts.yml](deploy/prometheus/alerts.yml) delivered to
  `ADMIN_CHAT_ID`, and the "English Agent" dashboard (see Operations).

Each finished tick is recorded in Redis. The bot alerts `ADMIN_CHAT_ID` when none finished for five
minutes, so a dead scheduler or worker does not stop lessons silently.

```bash
cd ~/english_agent && git pull
docker compose up -d --build --remove-orphans   # migrate applies new migrations, then the rest restarts
docker compose logs -f bot worker worker-delivery worker-interactive scheduler
docker compose run --rm --no-deps worker python -m english_agent.pipeline --topic there_is_are   # manual run
```

The bot must be the only `getUpdates` consumer: do not run
`python -m english_agent.telegram chats` against the same bot while it is up. With
`TELEGRAM_WEBHOOK_URL` set the bot serves a webhook on `TELEGRAM_WEBHOOK_PORT`
instead (behind an HTTPS proxy), which also allows more than one bot process.

How the jobs stay correct (PostgreSQL is the source of truth, Redis Streams deliver
at least once, and every job may run twice):

| Work | Claimed in PostgreSQL by | If a worker dies |
| --- | --- | --- |
| A learner's lesson of the day | the `lessons` row: `pending` → `sending` → `sent`, with `claimed_at` and `attempts` | after `LESSON_CLAIM_STALE_MINUTES` the next tick takes it over and sends only the messages that had not arrived (each sent message id is recorded at once) |
| The shared lesson content | the `lesson_contents` row (`generating`) | taken over after `CONTENT_GENERATION_STALE_MINUTES` |
| A quiz or a translation task | the `practice_deliveries` row (lesson, kind) | stays claimed, not resent (a duplicate quiz is worse than a missing one) |
| A translation grade | the answer row while `pending`, `grading_attempts` | regraded after 15 minutes, up to 3 attempts; then the learner is asked to send it again |

A failed lesson send (a Telegram outage) is retried after 2, 4, 8 … minutes up to
`JOB_MAX_ATTEMPTS`; a lesson that could not be written is skipped for the day and its
topic comes the next day. Each process keeps its own limits: `LLM_MAX_CONCURRENCY`
Claude requests in flight with SDK retries and a timeout, `DB_POOL_SIZE` +
`DB_MAX_OVERFLOW` connections; the Telegram budget (`TELEGRAM_GLOBAL_RATE_PER_SECOND`,
`TELEGRAM_CHAT_RATE_PER_SECOND`) is shared through Redis, and a 429 is waited out and
retried. On SIGTERM the bot finishes the updates in progress and the worker waits up
to four minutes for running jobs; a job cut short is taken over as above.

The bot and the workers write a heartbeat file every 30 seconds; their healthcheck fails
(and Docker restarts them) when it is older than two minutes.

From a laptop, reach the database and the Jaeger UI through an SSH tunnel:

```bash
ssh -N -L 5432:localhost:5432 -L 16686:localhost:16686 vpn
psql postgresql://english_agent:<pw>@localhost:5432/english_agent
```

### Operations

**Logs.** Every service logs one JSON object per line (`LOG_FORMAT=json`) with
`chat_id`, `job`, `job_id` and the OpenTelemetry `trace_id` where they apply, so one
learner's or one job's lines can be filtered and joined with its trace in Jaeger:

```bash
docker compose logs worker | grep '"chat_id": "42"'
docker compose logs worker | grep '"job": "deliver_lesson"' | grep ERROR
```

**Traces.** Jaeger shows each job as `job.<name>`, continuing the trace of whatever
enqueued it, with the database queries, Redis calls, Claude calls (`llm.chat`, tokens
and estimated cost) and Telegram requests (bot token redacted) inside.

**Metrics.** The bot and each worker serve Prometheus metrics on port 9100 of the
compose network (`bot:9100`, `worker:9100`, `worker-delivery:9100`, `worker-interactive:9100`). The
`observability` profile scrapes them and Grafana shows them on the "English Agent" dashboard
([deploy/grafana/dashboards/english-agent.json](deploy/grafana/dashboards/english-agent.json)); what to watch:

| Metric | Watch for |
| --- | --- |
| `english_agent_job_wait_seconds{queue}` | how long jobs wait for a worker: seconds on the interactive stream, minutes at most on delivery |
| `english_agent_jobs_total{outcome="error"}` | a rising rate: jobs failing |
| `english_agent_job_duration_seconds{task="deliver_lesson"}` | lessons taking minutes: content not prewarmed, Claude slow |
| `english_agent_lessons_sent_total`, `english_agent_lessons_failed_total` | sent per day vs. learners due |
| `english_agent_llm_errors_total`, `english_agent_llm_cost_usd_total` | Claude outages and spend |
| `english_agent_content_runs_total{outcome}`, `english_agent_reviews_total{verdict="revise"}`, `english_agent_review_issues_total{kind}` | failing content runs, how often and why the Critic sends steps back |
| `english_agent_reflections_total{outcome="failed"}` | the Reflector failing (the previous reflection is kept) |
| `english_agent_telegram_requests_total{outcome!="ok"}`, `english_agent_telegram_retry_after_seconds_total` | blocked chats, flood control |
| `english_agent_alerts_total` | anything that also went to `ADMIN_CHAT_ID` |

**Alerts.** With `ADMIN_CHAT_ID` set, the workers send a message there when a job fails
for good (no retry left, or a failure retrying cannot fix) and when a lesson could not
be written; the same kind of alert at most once per ten minutes per worker.

Those are sent by the application itself. The `observability` profile adds the alerts that must
arrive even when it cannot send any: Prometheus evaluates
[deploy/prometheus/alerts.yml](deploy/prometheus/alerts.yml) and Alertmanager delivers to the same
chat (with the bot's token; without `ADMIN_CHAT_ID` the alerts are only shown in Prometheus):

| Alert | Fires when |
| --- | --- |
| `ProcessDown` | the bot or a worker has not answered `/metrics` for 5 minutes, or has no replica left |
| `SchedulerStalled` | no `schedule_tick` finished for 10 minutes |
| `InteractiveJobsWaiting` | gradings, tutor answers or the tick wait more than 30 s for a worker (p95) |
| `DeliveryBacklog` | lessons and practice wait more than 30 minutes for a worker (p95) |
| `JobsFailing`, `LessonsNotWritten` | a job failed more than 5 times in 15 minutes; a learner lost a day to an unwritten topic |
| `ClaudeErrors`, `ClaudeSpendHigh` | more than 20 failed calls in 15 minutes; more than $150 in 24 hours (set it to your scale) |
| `TelegramFloodControl` | more than 2 minutes waited on Telegram's 429 in 10 minutes |
| `MentorMostlyFallingBack` | more than 30 % of the Mentor's sessions ended without a plan |

```bash
docker compose --profile observability up -d
ssh -N -L 3000:localhost:3000 -L 9090:localhost:9090 vpn    # Grafana (admin / GRAFANA_PASSWORD) and Prometheus
# after editing the rules: check them and their unit tests, then reload
docker run --rm -v "$PWD/deploy/prometheus:/rules:ro" --entrypoint promtool prom/prometheus:v3.5.0 \
    test rules /rules/alerts_test.yml
docker compose --profile observability restart prometheus
```

**Common tasks.**

```bash
# a learner's state
docker compose exec postgres psql -U english_agent -c "SELECT * FROM learners WHERE telegram_chat_id = '42'"
# today's unfinished lessons
docker compose exec postgres psql -U english_agent -c \
  "SELECT learner_id, status, attempts, claimed_at, error FROM lessons WHERE status <> 'sent' AND lesson_date >= current_date - 1"
# send one learner's lesson now (the same claim rules: never twice)
docker compose run --rm --no-deps worker python -m english_agent.pipeline --chat 42
# pause a learner
docker compose exec postgres psql -U english_agent -c "UPDATE learners SET paused_at = now() WHERE telegram_chat_id = '42'"
# what is waiting in each stream (`lag`: jobs no worker has taken yet)
for s in english_agent english_agent:delivery english_agent:interactive; do docker compose exec redis redis-cli XINFO GROUPS $s; done
```

To rotate the bot token, change `TELEGRAM_BOT_TOKEN` in `.env` and run
`docker compose up -d bot worker worker-delivery worker-interactive`. Restore a backup with `pg_restore` into a stopped
stack (see Backups); Redis needs nothing, the scheduler rebuilds the queue.

**Load test.** `scripts/soak.py` puts N learners on the same minute and runs the
real scheduler, workers and bot against a fake Telegram (`scripts/fake_telegram.py`,
which answers 429 like Telegram does above its limits) in a compose project of its
own, then checks that every learner got the step and the quiz after it exactly once.
The overlay gives every service a dummy Claude key, so a run never pays for a model call:

```bash
export POSTGRES_PORT=15432 REDIS_PORT=16379 JAEGER_UI_PORT=26686 JAEGER_GRPC_PORT=24317 JAEGER_OTLP_PORT=24318
docker compose -p english-agent-soak -f docker-compose.yml -f docker-compose.soak.yml up -d --build
docker compose -p english-agent-soak -f docker-compose.yml -f docker-compose.soak.yml \
    run --rm soak python scripts/soak.py --learners 2000
docker compose -p english-agent-soak -f docker-compose.yml -f docker-compose.soak.yml down -v
```

### Database

Storage is PostgreSQL through SQLAlchemy 2.0 (async, psycopg 3), see
[src/english_agent/storage/](src/english_agent/storage/). Repositories return the
pydantic records from [models/storage.py](src/english_agent/models/storage.py);
ORM objects stay inside the package. Tables: `learners` (with each learner's
schedule), `lesson_contents`, `lessons`, the practice tables, and the learner model:

- `lesson_contents` — a lesson written once per topic, level and *recipe* and sent
  to every learner who reaches that topic ([content.py](src/english_agent/content.py)):
  research and writing cost up to ~14 Claude calls, so they run once per topic and
  level, not once per learner. The recipe key combines the lesson schema version,
  the research and writer prompt fingerprints and both models; changing any of them
  makes new content. A claim row makes sure one worker writes it while the others
  wait; a dead worker's claim is taken over after `CONTENT_GENERATION_STALE_MINUTES`,
  a failed attempt is retried after the same cool-down, and a topic whose
  `JOB_MAX_ATTEMPTS` attempts all failed is skipped. Lessons sent before this
  became content keyed `legacy` (migration 0005).
- `lessons` — one per learner and day: status, Telegram message ids and the
  `content_id` that was sent (the lesson JSON is still copied into `payload` too).

- `items` — one core item per taught topic, `<topic_id>:core`, created when the
  lesson is sent ([items.py](src/english_agent/items.py)); the unit that reviews
  and errors attach to.
- `cards`, `review_logs` — FSRS-6 state per learner and item
  ([srs.py](src/english_agent/srs.py), the `fsrs` package with learning steps off).
  Every quiz answer and every graded translation sentence is one rating (correct ->
  good, wrong -> again), applied in the same transaction as the answer; `source_ref`
  makes a replayed event a no-op.
- `errors` — wrong answers and corrected sentences, each pointing at its item.
- `learner_profiles` — append-only versions of the profile
  ([models/profile.py](src/english_agent/models/profile.py)): weak items, error
  patterns and 7-day accuracy, recomputed by code after a finished quiz or a graded
  translation ([profile.py](src/english_agent/profile.py)). The same refresh runs the
  Reflector ([reflector.py](src/english_agent/reflector.py), `REFLECTOR_MODEL`) when the learner
  has new errors (three, or one after a quiet week; at most about once a day): it names up to
  three recurring mistakes, each tied to the items and the error rows it rests on, plus a note for
  the grader. For 14 days that `reflection` steers the learner's practice (a focus item that is
  due or weak gets the first review slot), the grader's explanations (never its verdicts) and the
  hints in the cheat sheet.

Migrations are managed by [Alembic](migrations/):

```bash
uv run alembic upgrade head                              # apply (DATABASE_URL from .env)
uv run alembic revision --autogenerate -m "add a table"  # then review the generated file
```

The level chosen in the bot used to live in `.state/learner.json`; import it once with

```bash
uv run python -m english_agent.storage import-learner-json            # local file
docker compose run --rm --no-deps -T worker python -m english_agent.storage import-learner-json - < .state/learner.json
```

Lessons and answers stored before the learner model existed are brought in with
two idempotent commands (run in this order; safe to rerun):

```bash
docker compose run --rm --no-deps worker python -m english_agent.storage backfill-items    # core items for sent lessons
docker compose run --rm --no-deps worker python -m english_agent.storage backfill-reviews  # link old polls, rate old answers
```

### Backups

[scripts/pg_backup.sh](scripts/pg_backup.sh) writes a `pg_dump -Fc` into
`~/backups/english_agent/` and keeps the 14 newest. The systemd user units in
[deploy/systemd/](deploy/systemd/) run it daily at 03:00:

```bash
mkdir -p ~/.config/systemd/user
cp deploy/systemd/english-agent-backup.* ~/.config/systemd/user/
loginctl enable-linger "$USER"      # run user timers without an open session
systemctl --user daemon-reload
systemctl --user enable --now english-agent-backup.timer
```

Run only the research step for one topic:

```bash
uv run python -m english_agent.research --topic present_perfect_vs_past_simple
```

Both commands print JSON to stdout.

## Development

```bash
# Run the test suite (storage tests are skipped unless DATABASE_URL is exported;
# they work in a throwaway schema, so even a real database is left untouched)
uv run pytest
DATABASE_URL=postgresql+psycopg://english_agent:<pw>@localhost:5432/english_agent uv run pytest

# Lint, format and type-check
uv run ruff check .
uv run ruff format --check .
uv run mypy
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for the full development workflow
(branching, commit conventions, linting) and [CHANGELOG.md](CHANGELOG.md) for the
release history.

## Project layout

```
src/english_agent/
  bot/             # the bot process: aiogram dispatcher, update handlers, polling or webhook
  jobs/            # TaskIQ broker, scheduler tick, job bodies, de-duplication keys
  planning.py      # when is what due (pure rules the scheduler applies)
  health.py        # heartbeat file for container healthchecks
  metrics.py       # Prometheus metrics; alerts.py: operational alerts to ADMIN_CHAT_ID
  config.py        # runtime settings (env / .env)
  content.py       # shared lesson content: recipe key, claim owner
  grader.py        # learner's translation -> validated TranslationGrade
  grading.py       # grade a stored answer, save it, show it (bot or job)
  items.py         # sent lesson -> core item in the `items` table (+ backfill)
  logs.py          # logging setup: text or JSON, bound context fields, trace ids
  profile.py       # learner profile: computed from answers, errors and cards; versioned
  srs.py           # spaced repetition (FSRS-6 via py-fsrs): ratings, scheduling
  paths.py         # repo-relative paths
  pipeline.py      # topic -> research -> lesson -> Telegram -> lessons table
  practice.py      # quiz and translation task after the lesson (scheduling, sending)
  planner.py       # what a day's practice reviews, from the learner's cards (pure rules)
  reflector.py     # a learner's recurring mistakes, from their new errors (LLM, in the profile refresh)
  topic_planner.py # research notes -> the topic's 1-4 steps (LLM)
  tracing.py       # OpenTelemetry setup (opt-in OTLP export)
  session_runner.py # research -> topic plan -> steps -> Critic -> cheat sheet (TopicContent), budget, report
  critic.py        # second-model review of steps and cheat sheets
  llm/             # Anthropic (Claude) client + token-cost estimate
  models/          # pydantic models (curriculum, lesson, practice, golden, storage records)
  prompts/         # system prompts
  research/        # research agent, tools, sitemaps, sources
  storage/         # PostgreSQL: SQLAlchemy mappings, repositories
  telegram/        # HTML rendering, the aiogram sender, outgoing rate limits
migrations/        # Alembic migrations
deploy/systemd/    # backup timer units
scripts/           # pg_backup.sh, fake_telegram.py and soak.py (load test)
curriculum/        # A2 / B1 topic definitions
evals/datasets/    # evaluation goldens
tests/             # test suite
```

## License

Released under the [MIT License](LICENSE).
