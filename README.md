# english-agent

A personal English grammar tutor in Telegram for Russian-speaking learners, A2 to C1. Every day
a learner gets one short step of a topic, a quiz on it an hour later and a translation task in
the evening; what they get tomorrow depends on how today went. The grammar is researched from
curated Russian-language learning sites and every piece of content is checked by a second model
before anyone sees it.

One rule runs through the code: **the model proposes, code checks and records.** A model never
writes to the database, never grades its own work and never decides a number that code can
compute (review dates, exam verdicts, limits). PostgreSQL holds every fact; Redis only the job
queue, de-duplication keys and the shared rate budget.

## How it works

Content is written once per topic and level and shared by every learner who reaches it:

```mermaid
flowchart LR
    topic["Curriculum topic (curriculum/*.yaml)"] --> research[ResearchAgent]
    research -->|"reads live sites via sitemaps"| sources[("englex.ru / skyeng.ru / skysmart.ru")]
    research --> notes[TopicNotes]
    notes --> plan[plan_topic]
    plan --> steps["write_step x N (+ re-teach) and write_summary"]
    steps --> critic["Critic (second model): accept, or one rewrite"]
    critic -->|"checked"| content["Validated TopicContent (JSON)"]
```

The route through that content is each learner's own:

```mermaid
flowchart LR
    evidence[("evidence: every answer, grade, question")] --> evening{"evening: does the day need judgement?"}
    evening -->|"a repeated failure, a suspected gap, a return"| mentor["Mentor (agent) + policy layer"]
    evening -->|"an ordinary day, a rule day"| policy["deterministic policy"]
    mentor --> dayplan["day plan (what, and why)"]
    policy --> dayplan
    dayplan --> morning["morning: the step, or reviews, a light day, an exam"]
    morning --> quiz["quiz polls, +1 h"]
    quiz --> translation["translation task, evening"]
    translation --> grade["grade, with a dispute button"]
    quiz --> evidence
    grade --> evidence
    words["buttons: how hard the quiz was, was the step clear"] --> evidence
```

- **Research** ([src/english_agent/research/](src/english_agent/research/)): an
  agent crawls sitemaps and reads grammar articles from three curated sources
  (`englex.ru`, `skyeng.ru`, `skysmart.ru`), returning structured notes. It can fetch only pages
  of those sites that its own search returned; every redirect is checked against the same list.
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
  retried later and goes on from the stage that failed: what was researched, written and accepted
  is not paid for twice. The runner holds each attempt to `CONTENT_RUN_MAX_CALLS` / `CONTENT_RUN_MAX_COST_USD`
  and stores a report of it (stages, calls, cost, rewrites) in `lesson_contents.run`. Provenance
  and `sources` are code-owned. Days stored in the old single-lesson schema (`Lesson`) are still
  read and practiced, but no longer written.
- **The day plan** ([models/plan.py](src/english_agent/models/plan.py)): what one learner does on
  one day and why, as a document code can check and replay: a step of a topic (new, the next one,
  a re-teach, a remedial on a weak prerequisite, a contrast of two confused constructions), a
  review day, an exam or a light day, plus what the practice leans on. The Mentor plans in the
  evening and the policy is code, so the morning never waits for a model.
  - The deterministic policy ([day_plan.py](src/english_agent/day_plan.py),
    [progression.py](src/english_agent/progression.py)) plans every ordinary day: the next step,
    a re-teach of a step whose accuracy stays below 60 % over two days, the next topic from the
    frontier of the prerequisite graph ([topic_graph.py](src/english_agent/topic_graph.py),
    `curriculum/prerequisites.yaml`). A step the learner marked as not clear is re-taught too,
    without waiting for wrong answers. The policy also plans the days that take counting, not
    judgement: a light day (a three-question review) for a learner back after three or more days
    with nothing sent, a day of reviews alone once ten are due (never two in a row, so the course
    still moves), and a checkpoint exam on the two longest-finished topics before a new topic
    starts (each topic once, three days after its last step at the earliest, one exam a week).
    A course without the Mentor still reviews, examines and eases a learner back in.
  - The **Mentor** ([mentor.py](src/english_agent/mentor.py), `MENTOR_MODE`, `MENTOR_MODEL`) is an
    agent that plans the days that need judgement ([mentor_triggers.py](src/english_agent/mentor_triggers.py):
    a repeated failure, a suspected gap in a prerequisite, a return after a pause, a hypothesis
    waiting for evidence, a quiz the learner called too hard). It reads the learner's state
    through tools, may ask the
    **Diagnostician** ([diagnostician.py](src/english_agent/diagnostician.py)) why a mistake keeps
    happening, order a remedial lesson or exercises written to the gap
    ([composer.py](src/english_agent/composer.py), checked by the Critic), keeps a journal with
    expectations code scores later ([mentor_memory.py](src/english_agent/mentor_memory.py)), and
    commits a plan. Every plan passes the policy layer ([policies.py](src/english_agent/policies.py):
    prerequisites, the day's load, a minimum of due reviews, exam rules, evidence that exists); a
    refused plan goes back to the Mentor naming the rule. A session has limits on steps, subagent calls, model calls, cost and
    time; when it produces no plan, the deterministic policy plans the day. `MENTOR_MODE=shadow`
    stores the Mentor's plan beside the executed one for comparison.
- **Pipeline** ([src/english_agent/pipeline.py](src/english_agent/pipeline.py)): executes the day
  plan in the morning: sends the step (or a review quiz, or starts an exam) and a finished topic's
  cheat sheet. A day that is not simply the course's next step opens with one or two sentences on
  what today is and why; `/why` repeats them.
- **Telegram** ([src/english_agent/telegram/](src/english_agent/telegram/)): renders a
  step as one short HTML message (a hook, one key idea, three examples with the Russian
  behind a spoiler, a self-check, a progress bar and a "tomorrow" teaser, with two buttons under
  it: clear, not clear) and the cheat sheet with the learner's weak points, and sends them through
  the Bot API under a rate budget shared by every process.
- **Practice** ([src/english_agent/practice.py](src/english_agent/practice.py),
  [src/english_agent/practice_select.py](src/english_agent/practice_select.py),
  [src/english_agent/grader.py](src/english_agent/grader.py)): what a day's practice reviews
  besides today's step is decided by the Planner ([planner.py](src/english_agent/planner.py))
  from the learner's own FSRS cards: the quiz (`QUIZ_DELAY_MINUTES` after the step) has two
  questions on today's step, one on the topic's least-recalled earlier step and one to three
  older items that are due (most overdue first, else the least recalled); the translation task
  (`TRANSLATION_SEND_TIME`) adds to two sentences on today's step one on an item missed in that
  morning's quiz, else a due one. Questions asked in the last 60 days are avoided, and among the
  rest a quiz takes the ones whose difficulty suits the learner: the question they are predicted
  to get right about 80 % of the time comes first (their ability against the question's calibrated
  difficulty, see the learner model), so a strong learner meets a bank's harder questions and a
  struggling one its easier ones. For two weeks after the learner calls a quiz hard the aim is
  90 %, after easy 70 %. The day plan can lean it: focus items, probe questions, a quiz size.
  Poll answers and the translation are stored, wrong answers go to the `errors` table, and
  the translation is graded by `GRADER_MODEL` (corrections and an explanation in Russian,
  with a button to dispute the grade).
- **The Arbiter** ([arbiter.py](src/english_agent/arbiter.py), `ARBITER_MODEL`): a disputed grade
  is checked again by a stronger model that sees neither the first verdict nor the notes on the
  learner. A sentence it accepts is overturned and the data is compensated: the error and the
  evidence are cancelled, the ability move is taken back, the memory card is rebuilt.
- **The learner model**: every answer, grade, exam result, question and word of feedback is one
  row of `evidence`. From it code keeps FSRS memory cards per item
  ([srs.py](src/english_agent/srs.py)), an ability
  estimate and each question's difficulty ([knowledge.py](src/english_agent/knowledge.py), an Elo
  step per answer), a status per topic, and a versioned profile with what keeps going wrong
  ([profile.py](src/english_agent/profile.py), [reflector.py](src/english_agent/reflector.py)).
- **Placement and exams** ([placement.py](src/english_agent/placement.py),
  [examiner.py](src/english_agent/examiner.py), [adaptive.py](src/english_agent/adaptive.py)):
  `/placement` is 15–25 adaptive questions that credit whole levels and set the starting frontier.
  An exam on a block of studied topics is run and scored by code, one adaptive poll at a time;
  `EXAMINER_MODEL` only writes the summary. A level change is offered, and confirmed by the learner.
- **The Interlocutor** ([interlocutor.py](src/english_agent/interlocutor.py), `TUTOR_MODEL`):
  `/ask` answers a question about the material from the checked steps the learner was sent and
  their recent errors, with read-only tools and a daily limit. It remembers the day's earlier
  questions, so a follow-up («а почему?») has something to refer to.
- **Feedback** ([feedback.py](src/english_agent/feedback.py)): under a finished quiz the learner
  says whether it was easy, about right or hard; under a step, whether it was clear. The first
  press on a message is one row of evidence, and each word leads somewhere without a model: the
  aim of the next quizzes moves, an unclear step is explained again in its other variant, "hard"
  is a reason for a Mentor session. The operator sees the words added up (see Operations).
- **Progress** ([progress.py](src/english_agent/progress.py)): `/progress` shows where the learner
  stands (topics done of the level's, the topic in progress, days in a row with an answer, the
  week's accuracy beside the week before, the review queue, what keeps going wrong), counted from
  the tables. The same summary goes out by itself on Sunday evening to everyone who answered that week.
- **Evaluation** ([scenarios.py](src/english_agent/scenarios.py),
  [simulator.py](src/english_agent/simulator.py), [mentor_eval.py](src/english_agent/mentor_eval.py),
  [evals/datasets/](evals/datasets/)): decision scenarios the policy and the Mentor are scored on,
  synthetic learners with a planted gap to compare deciders over weeks, and golden sets of known
  false claims the Critic must catch. `uv run python -m english_agent.scenarios` runs the rules
  on the scenario set and fails when one they must pass does not. The translation grader has a
  labelled set of its own ([grader_eval.py](src/english_agent/grader_eval.py),
  `evals/datasets/translations-v1.yaml`): `uv run python -m english_agent.grader_eval --max-cost 1`
  grades it with the real prompt and model and counts the right answers marked wrong (the
  failure that costs a learner's trust) and the wrong ones let through; run it before and after
  any change to the grader.

### Graphs and memory (LangGraph)

Whatever calls a model, loops, or waits for the learner is a [LangGraph](https://docs.langchain.com/oss/python/langgraph)
graph. What a graph works with (repositories, the Claude client, the bot) is its context; what it has
produced is its state.

| Graph | Nodes | Saved between runs |
|---|---|---|
| The tool loop of every agent ([agent_loop.py](src/english_agent/llm/agent_loop.py)) | model, tools, nudge | no |
| One forced call with validation ([forced_tool.py](src/english_agent/llm/forced_tool.py)) | ask, check | no |
| A topic's content ([session_runner.py](src/english_agent/session_runner.py)) | research, plan, steps one by one, then the re-teach steps and the cheat sheet in parallel; each is written, reviewed and rewritten once by a graph of its own | after every stage, until the content is stored |
| The Mentor's evening ([mentor.py](src/english_agent/mentor.py)) | evidence, reasons, dossier, the agent, commit or close; the [composer](src/english_agent/composer.py) is a graph its tool runs | no |
| An exam or the placement test ([examiner.py](src/english_agent/examiner.py)) | ask, wait (an interrupt), finish | while it runs |
| A question to the tutor ([interlocutor.py](src/english_agent/interlocutor.py)) | find the answer, record | the day's questions and replies |
| Grading and a dispute ([grading.py](src/english_agent/grading.py), [arbiter.py](src/english_agent/arbiter.py)) | grade, store, show, refresh; rule, compensate, reply | no |

Short-term memory is a graph's saved state (its checkpoints, one thread per piece of work); the
Mentor's long-term memory is LangGraph's Store ([storage/memory.py](src/english_agent/storage/memory.py)).
Both live in the project's PostgreSQL database, in tables LangGraph creates itself. Saved state is plain
JSON with a version in `versions.py`: bumping it starts unfinished work over instead of reading an old
shape. The bot, the queue, the day's sends, FSRS and the policies are not graphs: they have neither a
model nor an agent's state. The Claude client is the project's own (prompt caching, the day's budget,
cost, which errors are worth a retry), and traces go to OpenTelemetry; LangSmith is not used.

## Reproducibility (provenance)

Every model output that is stored (research notes, a step, a cheat sheet, a review, a grade,
a day plan, a diagnosis) carries a `provenance` passport so you can trace exactly how it was
produced: the pipeline version, the LLM model id, the content fingerprints of the prompts used,
the data schema version, and the curriculum version. Component versions live in one place,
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

Each `llm.chat` span carries the model, token usage (cache reads and writes apart), an
estimated `gen_ai.usage.cost` in USD, the fingerprint of its system prompt (the same one
as in the stored output's provenance, so calls group by prompt version) and
`gen_ai.completion`: *what the model answered*, its text and tool-call arguments, i.e. the
research notes, a written step, a grade. What was *sent* to the model (the learner's own
sentences, whole fetched pages) is put on the span as `gen_ai.prompt` only with
`TRACE_LLM_INPUT=true`. Because the capture only happens on recording spans, it costs
nothing when tracing is off (no endpoint configured).

Every job is the root of its own trace, linked to the code that enqueued it, so a trace is
one unit of work: a Mentor session, a topic's content run, a grade, a dispute, a tutor
answer. Those are always kept (a content run that a lesson's send had to do itself starts a
trace of its own when the send's trace is not kept). The routine traces (the minute tick, a
day's sends, each Telegram update, a worker polling Redis) say the same thing by the thousand,
so `TRACES_SAMPLE_RATIO` keeps a share of them (compose: one in ten).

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

A job that works for one learner names them on every span of its trace as `user.id` (the
learner's row id: a pseudonym, never the chat id) and their study day as `session.id`, the
two attributes trace backends group by: cost and latency per learner and per study day
are read straight off the model-call spans.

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
| `MENTOR_MODE` | no | `off` | `off`: the deterministic policy plans every day; `shadow`: the Mentor plans too and its plan is stored beside the executed one; `live`: its plan runs |
| `MENTOR_MODEL` / `MENTOR_EFFORT` | no | `claude-opus-5-5` / `high` | Model of the Mentor and its `output_config.effort` |
| `MENTOR_TRIGGERS` | no | `events` | `events`: a Mentor session only for a repeated failure, a suspected gap, a return, an open hypothesis or a quiz the learner called too hard; `always`: every day with new evidence |
| `MENTOR_EVENING_TIME` | no | `21:00` | Local time the evening planning starts (within the next 10 minutes) |
| `MENTOR_MAX_STEPS` / `MENTOR_MAX_SUBAGENTS` / `MENTOR_MAX_CALLS` | no | `12` / `3` / `30` | Limits of one Mentor session: orchestrator steps, subagent calls, model calls (subagents included) |
| `MENTOR_MAX_COST_USD` / `MENTOR_TIMEOUT_SECONDS` | no | `0.5` / `300` | Cost and time one Mentor session may spend before the policy plans the day instead |
| `ARBITER_MODEL` / `ARBITER_EFFORT` | no | `claude-opus-5-5` / `high` | Model that rules on a disputed grade; empty turns the Arbiter off (a dispute is only recorded) |
| `TUTOR_MODEL` / `TUTOR_DAILY_LIMIT` | no | `claude-sonnet-5-5` / `10` | Model that answers `/ask`, and questions per learner per day; an empty model turns it off |
| `EXAMINER_MODEL` | no | `claude-sonnet-5-5` | Model that writes an exam report's summary (verdicts are code's); empty uses templates |
| `CONTENT_RUN_MAX_CALLS` / `CONTENT_RUN_MAX_COST_USD` | no | `60` / `2.0` | Limits of one attempt at a topic's content (research, writing, reviews) |
| `REFLECTOR_MODEL` | no | `claude-sonnet-5-5` | Model that reads a learner's new errors and names what keeps going wrong; empty turns the Reflector off |
| `REFLECTOR_EFFORT` | no | `medium` | Claude API `output_config.effort` for the Reflector |
| `LLM_MAX_TOKENS` | no | `16000` | Max tokens per LLM call |
| `RESEARCH_MAX_STEPS` | no | `12` | Max research agent steps |
| `RESEARCH_MAX_FETCHES_PER_SITE` | no | `2` | Max page fetches per site |
| `RESEARCH_PAGE_CHAR_LIMIT` | no | `40000` | Max chars read per page |
| `SITEMAP_TTL_DAYS` | no | `7` | Days a cached sitemap stays fresh |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | no | – | OTLP/HTTP endpoint for traces (e.g. `http://localhost:4318`); unset disables tracing. Compose sets it for its services |
| `TRACES_ENDPOINT` / `TRACES_HEADERS` | for compose | the stack's Jaeger / – | Another OTLP/HTTP backend for the compose services' traces, and its auth headers (see Tracing) |
| `TRACES_SAMPLE_RATIO` | no | `1.0` (compose: `0.1`) | Share of routine traces kept (the tick, sends, bot updates); traces of model work are always kept |
| `TRACE_LLM_INPUT` | no | `false` | Also record what was sent to the model on `llm.chat` spans (learners' sentences, fetched pages) |
| `JAEGER_MAX_TRACES` | for compose | `50000` | Traces the compose `jaeger` service keeps in memory |
| `GRAFANA_PASSWORD` | for compose | `admin` | Grafana's admin password in the `observability` profile (the default must be changed at the first login) |
| `HTTP_TIMEOUT_SECONDS` | no | `20` | Timeout of research and Telegram HTTP requests |
| `HTTP_USER_AGENT` | no | `english-agent/0.1` | User-Agent of research page fetches |
| `CACHE_DIR` | no | `.cache` | Where sitemaps are cached on disk |
| `LLM_TIMEOUT_SECONDS` | no | `120` | Timeout of one Claude API request |
| `LLM_MAX_RETRIES` | no | `4` | Retries of a Claude API request on 429, 5xx and overloaded, with backoff |
| `LLM_MAX_CONCURRENCY` | no | `3` (compose: `8` in `worker-interactive`, `INTERACTIVE_LLM_CONCURRENCY`) | Claude API requests one process keeps in flight |
| `LLM_DAILY_BUDGET_USD` | no | `0` (no ceiling) | What Claude may cost in a UTC day, all processes together, by estimated prices. Past 80 % of it background work stops (content is not written, the rules plan the days); gradings, rulings and tutor answers stop at 100 % |
| `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` | no | `5` / `5` | PostgreSQL connections per process, kept open / extra under load |
| `REDIS_URL` | for the bot and the workers | – | Redis for the job queue, de-duplication and rate limits, e.g. `redis://localhost:6379/0` |
| `TELEGRAM_GLOBAL_RATE_PER_SECOND` | no | `25` | Outgoing Telegram messages per second, all chats together |
| `TELEGRAM_CHAT_RATE_PER_SECOND` | no | `1` | Outgoing Telegram messages per second to one chat |
| `TELEGRAM_API_BASE` | no | `https://api.telegram.org` | Bot API server (a fake one in load tests) |
| `TELEGRAM_WEBHOOK_URL` / `TELEGRAM_WEBHOOK_SECRET` / `TELEGRAM_WEBHOOK_PORT` | no | – / – / `8080` | Receive updates by webhook instead of long polling |
| `ADMIN_CHAT_ID` | no | – | Chat that receives operational alerts |
| `BACKUP_STALE_HOURS` | no | `36` | The bot alerts when the newest database backup is older than this (or none exists); `0` does not watch backups |
| `LESSON_CATCH_UP_HOURS` | no | `6` | A lesson not sent this long after its send time is not sent that day |
| `INACTIVITY_PAUSE_DAYS` | no | `7` | A learner who answered nothing this many days in a row is paused and told how to come back (/resume); `0` never pauses |
| `JOB_QUEUE` | no | `batch` | The job stream this worker reads: `batch`, `delivery` or `interactive` (compose sets it) |
| `JOB_MAX_ATTEMPTS` | no | `5` | Attempts of a failing background job |
| `LESSON_CLAIM_STALE_MINUTES` | no | `10` | A lesson claimed this long ago by a dead worker is taken over |
| `CONTENT_GENERATION_STALE_MINUTES` | no | `20` | A lesson being written this long ago by a dead worker is taken over |
| `LOG_FORMAT` | no | `text` | `json` for one JSON object per line (the server) |
| `LOG_LEVEL` | no | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR` |
| `METRICS_PORT` | no | `0` | Port of this process's Prometheus `/metrics` (0 = off; compose sets 9100) |

See [.env.example](.env.example) for the full template.

## Usage

Topic ids come from the level's file in [curriculum/](curriculum/), e.g. [a2_topics.yaml](curriculum/a2_topics.yaml).

Run the full pipeline (research + write a lesson + send it to Telegram):

```bash
uv run python -m english_agent.pipeline --topic there_is_are
```

Add `--no-send` to only write and print the topic. Without `--topic`
the pipeline executes the learner's plan for the day, as the morning job does: the
next step of their course, so a failed day, a pause or a missed day never loses
a topic. The learner is `TELEGRAM_CHAT_ID` unless `--chat` names another one, and
`--date YYYY-MM-DD` runs another day than today. After the last
topic the learner hears "курс завершён" once and stops getting lessons until they
pick another level. A topic that could not be written does not cost the learner the
day: they get a review quiz from their own cards, and only a learner with nothing to
review yet is told the lesson failed (without error details: those go to the log).

Sending needs PostgreSQL (`DATABASE_URL`): every sent lesson is recorded in the
`lessons` table, one per learner per day, and a run for a day whose lesson is
already sent does nothing. `--no-send` never touches the database and `--no-store`
sends without it: both need `--topic`, since a learner's next lesson is only known
from the database.

### Learners and their schedule

Anyone who sends the bot /start becomes a learner and starts the course. Each
learner keeps their own schedule; `LESSON_SEND_TIME`, `TRANSLATION_SEND_TIME`,
`QUIZ_DELAY_MINUTES` and `TIMEZONE` are only what a new learner starts with:

| Command | What it does |
| --- | --- |
| `/start` | Register and start the course (again, after blocking the bot) |
| `/level`, `/mylevel` | Pick or show the CEFR level; progress is kept per level |
| `/placement` | A 15–25 question adaptive test that sets the level and credits what is already known |
| `/time 09:00` | When the daily lesson comes, in the learner's time zone |
| `/translation 18:00` | When the translation task comes (at least `PRACTICE_GAP_MINUTES` after the quiz) |
| `/timezone Europe/Moscow` | The learner's IANA time zone |
| `/ask <question>` | Ask about the material already studied (`TUTOR_DAILY_LIMIT` a day) |
| `/why` | Why today's lesson is what it is: the reason recorded with the day's plan |
| `/progress` | Where the learner stands: the course, the week, the review queue |
| `/goal`, `/interests football, IT` | Why the learner studies, and themes for the exercises written for them |
| `/pause`, `/resume` | Stop and resume lessons and practice |
| `/status` | The current settings |
| `/forget` | Delete everything recorded about the learner, after a confirmation |

A lesson is due from the learner's send time for `LESSON_CATCH_UP_HOURS`
(a restart or a deploy inside that window still sends it); a failed day is not
retried that day, and its topic comes the next day. A learner who blocks the
bot is deactivated until they send /start again. A learner who simply stops
answering is not messaged forever: every day whose quiz and translation task
got no answer at all is recorded as `missed_day` evidence, and after
`INACTIVITY_PAUSE_DAYS` such days in a row the course pauses itself with one
message on how to continue (/resume picks up at the same step and says when the
next lesson comes). On Sunday at 20:00 of their own time every learner who
answered that week gets a digest of it: what `/progress` shows.

`/forget` deletes the learner's row and, by the tables' cascades, everything recorded
about them: lessons sent, answers, grades, errors, cards, evidence, plans, profiles,
exams. What LangGraph keeps about them (the Mentor's memory, the day's questions to the
tutor, an exam under way) is deleted just before. What is shared and names nobody stays
(topic content, items, question difficulty). Database dumps made before keep the learner
until they rotate out (see Backups).

To give an existing learner a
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
- `migrate` — creates LangGraph's tables (`python -m english_agent.storage setup-graphs`) and runs
  `alembic upgrade head`, once, before the others start;
- `bot` — `python -m english_agent.bot`: answers commands, quiz answers and
  translations (aiogram 3, long polling, updates handled concurrently) and hands
  gradings to the queue;
- `worker` — `taskiq worker` on the `batch` stream: long model work (writing topics ahead, the
  Mentor's sessions, profile refreshes), up to 16 jobs at once; scale it with
  `docker compose up -d --scale worker=2`;
- `worker-delivery` — the same worker on the `delivery` stream (`JOB_QUEUE=delivery`): the day's
  lessons and practice, the Sunday digests. Thousands of them share a minute and each mostly
  waits for Telegram's rate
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
minutes, so a dead scheduler or worker does not stop lessons silently; it watches the age of the
newest database backup the same way (see Backups).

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
| The Sunday digest | `learners.digest_sent_on`, set before it is sent | not resent: a missing digest is better than two |

A failed lesson send (a Telegram outage) is retried after 2, 4, 8 … minutes up to
`JOB_MAX_ATTEMPTS`; a lesson that could not be written becomes a review quiz for the day
and its topic comes the next day. Each process keeps its own limits: `LLM_MAX_CONCURRENCY`
Claude requests in flight with SDK retries and a timeout, `DB_POOL_SIZE` +
`DB_MAX_OVERFLOW` connections; the day's model budget (`LLM_DAILY_BUDGET_USD`) is one
counter in Redis that every process adds to; the Telegram budget (`TELEGRAM_GLOBAL_RATE_PER_SECOND`,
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

**Traces.** Jaeger shows each job as a trace of its own, `job.<name>` (with a link to the
tick or the update that enqueued it), and each Telegram update as `bot.update`, with the
database queries, Redis calls, Claude calls (`llm.chat`, tokens and estimated cost) and
Telegram requests (bot token redacted) inside.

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
| `english_agent_learners_paused_total{reason="inactive"}` | learners the course paused after `INACTIVITY_PAUSE_DAYS` silent days: the daily churn |
| `english_agent_llm_errors_total`, `english_agent_llm_cost_usd_total` | Claude outages and spend |
| `english_agent_llm_budget_refusals_total{scope}` | calls not made because the day's budget was reached: `background` first, `interactive` at the full budget |
| `english_agent_feedback_total{about, value}` | what learners say: a rising share of `quiz`/`hard`, steps called `unclear` |
| `english_agent_digests_sent_total`, `english_agent_learners_erased_total` | Sunday digests delivered; learners who deleted their data |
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
| `JobsFailing`, `LessonsNotWritten` | a job failed more than 5 times in 15 minutes; a learner got reviews instead of a topic that could not be written |
| `ClaudeErrors`, `ClaudeSpendHigh` | more than 20 failed calls in 15 minutes; more than $150 in 24 hours (set it to your scale) |
| `ClaudeBudgetReached` | a model call was refused in the last 15 minutes: the day's `LLM_DAILY_BUDGET_USD` is reached for background work, or for everything |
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

**Ask an assistant (MCP).** [ops_mcp.py](src/english_agent/ops_mcp.py) is a
[Model Context Protocol](https://modelcontextprotocol.io/) server with the operator's read-only
views, so an assistant on your machine answers "why did learner 17 get a review day on Tuesday?"
or "which topics would not write?" from the database instead of you writing SQL:

| Tool | Answers |
| --- | --- |
| `overview` | who is studying (by state and level), the last three days of lessons and plans by status, content and ordered lessons by status, gradings waiting |
| `learner` | one learner by row id or chat id: level, state, schedule, ability, the step sent last, topics by status, due reviews, what keeps going wrong, the latest days |
| `learner_day` | one day of one learner: the plan with its reason and cited evidence, the Mentor's session trajectory, what went out and what came back |
| `content_runs` | shared topic content that failed, is being written or is ready, each with its run report (calls, cost, rewrites, blocking issues) |
| `feedback` | what learners said with the buttons in the last N days: how hard the quizzes felt, the steps most often called unclear (candidates for a rewrite), the topics the most learners asked the tutor about |
| `product` | whether the course works, over the last N days: steps sent; quizzes and translation tasks sent, answered, finished; the days planned by type; due reviews answered right (against `FSRS_DESIRED_RETENTION`); sentences graded, disputed, overturned; learners still answering 7 and 30 days in |

The tools only read, none takes SQL, and the connection is opened read-only, so PostgreSQL
itself refuses a write. Their answers name a learner by row id (a chat id finds a learner but
is never sent back); they do contain what learners wrote, such as their interests or a sentence
quoted in a Mentor's trajectory, so point the server only at an assistant you would show the
database to. The server speaks stdio and reads `DATABASE_URL` from
`.env`, so it runs on your machine against the tunnel (`ssh -N -L 5432:localhost:5432 vpn`);
Claude Code starts it from [.mcp.json](.mcp.json). It starts without the database too: a tool
called with no `DATABASE_URL` or with the tunnel closed answers with what is missing. `mcp` is a development dependency: the server
image does not ship it. The agents themselves use no MCP: their tools are functions in the same
process, over the same database, checked by the same code.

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
ORM objects stay inside the package. Every write that could happen twice (a job delivered
again, a repeated update from Telegram) is made idempotent by a unique key or a claim row.

Content, shared by all learners:

- `lesson_contents` — a topic's content (every step, each step's re-teach, the cheat sheet),
  written once per topic, level and *recipe* and sent to every learner who reaches that topic
  ([content.py](src/english_agent/content.py)): a content run costs tens of Claude calls, so it
  runs once per topic and level, not once per learner. The recipe key combines the content schema
  version, the fingerprints of every prompt of the run and the models (the Critic's too);
  changing any of them makes new content. A claim row makes sure one worker writes it while the
  others wait; a dead worker's claim is taken over after `CONTENT_GENERATION_STALE_MINUTES`,
  a failed attempt is retried after the same cool-down, and a topic whose
  `JOB_MAX_ATTEMPTS` attempts all failed is skipped. A run the model's absence ended before
  its first call (an outage, the day's budget) is not an attempt.
- `content_orders` — a remedial or contrast lesson the Mentor ordered, written in the background
  and shared per brief; `exercise_bank` — exercises composed to order: those without a personal
  theme join the item's shared bank.
- `items` — one per taught step, `<topic_id>:<slug>` ([items.py](src/english_agent/items.py); a
  day in the old single-lesson format has `<topic_id>:core`): the unit that reviews and errors
  attach to. `question_stats` — each bank question's difficulty, calibrated on every learner's answers.

One learner's course:

- `learners` — the level, the schedule, the goal and interests, the Sunday whose digest went out.
- `day_plans` — the plan for each day and how it was made: committed once, then only executed.
  A Mentor session's trajectory (its tool calls, their results, the rules that refused a draft)
  is stored with it.
- `lessons` — one per learner and day: status, Telegram message ids and the `content_id` that
  was sent (the step's JSON is copied into `payload` too, so what a learner saw is on record).
- `practice_deliveries`, `quiz_polls`, `quiz_answers`, `translation_answers` — the day's quiz and
  translation task: claimed before they are sent, with every answer and grade.
- `exams`, `exam_polls` — an exam or a placement test as it runs: its pool, the answers, the
  running ability estimate.

What is known about the learner:

- `evidence` — one row per event that tells something about the learner (a quiz answer, a graded
  sentence, an exam answer, the answer to a probe question, a question to the tutor, a day left
  unanswered, a dispute, a word of feedback).
  Every decision of an agent cites these ids, and code refuses a citation that does not exist.
- `cards`, `review_logs` — FSRS-6 state per learner and item
  ([srs.py](src/english_agent/srs.py), the `fsrs` package with learning steps off).
  Every quiz answer and every graded translation sentence is one rating (correct ->
  good, wrong -> again), applied in the same transaction as the answer; `source_ref`
  makes a replayed event a no-op.
- `learner_abilities` — an overall rating and an offset per tag group (tenses, articles, …);
  `topic_marks` — topics credited by the placement test or confirmed by an exam.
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

LangGraph's own tables, created by `python -m english_agent.storage setup-graphs`
([storage/graphs.py](src/english_agent/storage/graphs.py)):

- `store` — the Mentor's memory, one document per record: its journal (decisions with the expectations
  code scores when they come due), its hypotheses about the learner, and the dossiers the journal is
  folded into.
- `checkpoints`, `checkpoint_blobs`, `checkpoint_writes` — the saved state of graphs: content runs that
  have not finished, exams under way, the day's questions to the tutor.

No foreign key reaches these tables, so `/forget` erases them itself, before the learner's row.

Migrations are managed by [Alembic](migrations/):

```bash
uv run python -m english_agent.storage setup-graphs      # LangGraph's own tables, first (DATABASE_URL from .env)
uv run alembic upgrade head                              # apply
uv run alembic revision --autogenerate -m "add a table"  # then review the generated file
```

### Backups

[scripts/pg_backup.sh](scripts/pg_backup.sh) writes a `pg_dump -Fc` into
`~/backups/english_agent/`, checks that the archive's table of contents can be read (a dump
that failed or came out empty never replaces a good one) and keeps the 14 newest. With `BACKUP_REMOTE` set to an
[rclone](https://rclone.org/) remote (`s3:my-bucket/english_agent`, configured on the server)
each dump is also copied off the server: its own disk is no backup of it. Every backup that
went through records its time, and the bot alerts `ADMIN_CHAT_ID` (at its start and every six
hours) when the newest one is older than `BACKUP_STALE_HOURS` or none was ever made, so a backup
that silently stopped is not found on the day it is needed. A learner who used `/forget` is
still in the dumps made before: the local ones rotate out by themselves, the copies on the
remote are yours to expire (a lifecycle rule on the bucket). The systemd user units in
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

CI runs the same four, and in a second job checks what only the server would otherwise
find broken: the alert rules and their unit tests (`promtool`), the compose file against
`.env.example`, and that the image builds and its processes import.

See [CONTRIBUTING.md](CONTRIBUTING.md) for the full development workflow
(branching, commit conventions, linting) and [CHANGELOG.md](CHANGELOG.md) for the
release history.

## Project layout

```
src/english_agent/
  bot/              # the bot process: aiogram dispatcher, update handlers, polling or webhook
  jobs/             # TaskIQ broker (three streams), the scheduler tick, job bodies, de-duplication keys
  llm/              # the Claude client, the tool loop with its budget, token-cost estimate, the day's spend ceiling
  models/           # pydantic models: every data shape that is stored or crosses a model call
  prompts/          # system prompts (their fingerprints are part of each output's provenance)
  research/         # research agent, its tools, sitemaps, the allowed sites
  storage/          # PostgreSQL: SQLAlchemy mappings, repositories; LangGraph's tables and the Mentor's memory in them
  telegram/         # HTML rendering, the aiogram sender, outgoing rate limits

  # content, written once per topic and level
  session_runner.py # research -> topic plan -> steps -> Critic -> cheat sheet (TopicContent), budget, report
  topic_planner.py  # research notes -> the topic's 1-4 steps (LLM)
  step_writer.py    # one step and its re-teach variant (LLM); summary_writer.py: the cheat sheet
  critic.py         # second-model review of steps and cheat sheets
  composer.py       # exercises written to order for one gap, checked by the Critic
  content.py        # shared content: recipe key, claim owner

  # one learner's day
  day_plan.py       # the deterministic plan of a day, rule days included; progression.py: which step comes next
  mentor.py         # the agent that plans the days needing judgement; mentor_triggers.py: which days
  mentor_memory.py  # journal expectations and hypotheses, scored and aged by code
  policies.py       # rules every day plan must pass, and the plan dry-run
  diagnostician.py  # why a mistake keeps happening (the Mentor's subagent)
  pipeline.py       # the morning: execute the plan, send the step, the cheat sheet
  practice.py       # the quiz and the translation task: what is due, sending
  planner.py        # what a day's practice reviews, from the learner's cards (pure rules)
  practice_select.py # which questions and sentences, from the step banks
  grader.py         # a translation -> validated TranslationGrade; grading.py: store and show it
  arbiter.py        # the independent second opinion on a disputed grade
  examiner.py       # exams; placement.py: the placement test; adaptive.py: their question choice
  interlocutor.py   # /ask: answers from the checked content
  feedback.py       # the learner's word on a quiz or a step, and what code does with it
  progress.py       # /progress and the Sunday digest: where a learner stands, counted from the tables

  # the learner model
  items.py          # a taught step -> its item in the `items` table
  srs.py            # spaced repetition (FSRS-6 via py-fsrs): ratings, scheduling
  knowledge.py      # ability and question difficulty (an Elo step per answer), topic statuses
  topic_graph.py    # prerequisites between topics, the learner's frontier
  profile.py        # learner profile: computed from answers, errors and cards; versioned
  reflector.py      # a learner's recurring mistakes, from their new errors (LLM, in the profile refresh)

  # evaluation
  scenarios.py      # decision scenarios; simulator.py: synthetic learners; mentor_eval.py: the Mentor on both
  grader_eval.py    # the translation grader on a labelled set: right answers rejected, wrong ones accepted

  # the process
  ops.py            # the operator's read-only views; ops_mcp.py: an MCP server over them
  config.py         # runtime settings (env / .env)
  planning.py       # when is what due (pure rules the scheduler applies)
  logs.py           # logging setup: text or JSON, bound context fields, trace ids
  tracing.py        # OpenTelemetry setup (opt-in OTLP export)
  metrics.py        # Prometheus metrics; alerts.py: operational alerts to ADMIN_CHAT_ID
  health.py         # heartbeat file for container healthchecks; watchdog.py: is the tick alive, is the backup fresh
  versions.py       # schema versions, prompt fingerprints, provenance
  paths.py          # repo-relative paths
migrations/         # Alembic migrations
deploy/             # Prometheus scrape config and alert rules, Alertmanager, Grafana; systemd backup units
scripts/            # pg_backup.sh, fake_telegram.py and soak.py (load test)
curriculum/         # topics of A2, B1, B2 and C1, and the prerequisites between them
evals/datasets/     # the golden set, the Mentor's decision scenarios, the labelled translations
tests/              # test suite
```

## License

Released under the [MIT License](LICENSE).
