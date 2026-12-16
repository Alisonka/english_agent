# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.3](https://github.com/Alisonka/english_agent/compare/v0.1.2...v0.1.3) (2026-12-16)


### Added

* **bot:** /forget deletes everything recorded about a learner ([d1e03d3](https://github.com/Alisonka/english_agent/commit/d1e03d3af339c2c122bbb06071adb2600da40d41))
* **bot:** Interlocutor answers questions on studied material ([114d873](https://github.com/Alisonka/english_agent/commit/114d873daa8e90fe091f5ea1fd8a7011316a9898))
* **bot:** learner goal and interests commands ([c56dd16](https://github.com/Alisonka/english_agent/commit/c56dd16292dbc18b80d86ead31935eeba8c87b6a))
* **bot:** open the step with the plan's reason, answer /why ([36d7128](https://github.com/Alisonka/english_agent/commit/36d712896aa23ecb205a5f23b1ecacd44f9733f9))
* **content:** write a topic with a LangGraph graph that resumes where it failed ([2376112](https://github.com/Alisonka/english_agent/commit/23761127e12f38451d302cf35405ca860d7610fe))
* **course:** record missed days and pause a learner who stopped answering ([56be5a3](https://github.com/Alisonka/english_agent/commit/56be5a3728cd4dab39998ddb401ed59cbeba4b68))
* Critic, review Planner and Reflector ([4a3b569](https://github.com/Alisonka/english_agent/commit/4a3b569de0a7a5edeed059ae201b68d76545104d))
* **critic:** starting difficulty estimate for every bank question ([1f88876](https://github.com/Alisonka/english_agent/commit/1f88876a484f139e711c04c2774dcb3695c3a4b0))
* **curriculum:** prerequisite graph with load-time validation and the learner's frontier ([21bb07c](https://github.com/Alisonka/english_agent/commit/21bb07cc69a88cee23a3c97c6d40830f11d9b74b))
* **evals:** a labelled set and a run for the translation grader ([937bdc1](https://github.com/Alisonka/english_agent/commit/937bdc1b24c4443ced74783985327f3d98e5d379))
* **evals:** compare the Mentor with the rules offline ([123a8ee](https://github.com/Alisonka/english_agent/commit/123a8ee081059b07165edd846e398512448f5e3c))
* **evals:** synthetic learners with a hidden knowledge map ([5a24013](https://github.com/Alisonka/english_agent/commit/5a240133c545856f341237904ef77ee07a9bbde4))
* **exam:** Examiner blueprint, adaptive delivery by code, report ([dd578f7](https://github.com/Alisonka/english_agent/commit/dd578f7d5bc93e6b94339b21e883385b0346a2c3))
* **feedback:** learners say how hard a quiz was and whether a step was clear ([7bd3ae6](https://github.com/Alisonka/english_agent/commit/7bd3ae64e1a61274e56a736ab331925aff80d4a1))
* **generation:** a Critic checks every step and cheat sheet; one runner owns the content run ([ff212ac](https://github.com/Alisonka/english_agent/commit/ff212ac8d3f26af541f9504b2ed04a6d2389ee08))
* **generation:** Exercise composer for probes, contrast pairs and drills ([ccaca9e](https://github.com/Alisonka/english_agent/commit/ccaca9ee90629c83f0a599d0adca572728461462))
* **generation:** remedial and contrast briefs with shared keys, ordered as background jobs ([045032a](https://github.com/Alisonka/english_agent/commit/045032a37e0b5fe7ee69d0a63a0a693179b96fba))
* **grading:** Arbiter re-grades disputes independently and compensates ([b843a7e](https://github.com/Alisonka/english_agent/commit/b843a7edf11840b717a42d82e6fa6c621bc73e70))
* **jobs:** run learner-facing jobs on their own stream and worker ([aceb8d2](https://github.com/Alisonka/english_agent/commit/aceb8d259d2884302f7f780f7da1818c3a53e108))
* **learner:** ability and question difficulty (Elo) moved by every graded answer ([1f716d2](https://github.com/Alisonka/english_agent/commit/1f716d22d0a781f2645ce53bf8e6b016dc4bb60c))
* **learner:** element and topic status from memory, mastery and marks ([9e7ecae](https://github.com/Alisonka/english_agent/commit/9e7ecae20f4b1c00c3a7c5adc3f6517e9d179060))
* **llm:** a daily ceiling on model spend that degrades the day instead of breaking it ([46d66a3](https://github.com/Alisonka/english_agent/commit/46d66a3baae381b0477bdb718d130f4df7aaea80))
* **mentor:** execute the plan's quiz size and focus in practice ([9493d8e](https://github.com/Alisonka/english_agent/commit/9493d8e997dd293d3c6d7a59f826db952a9e260f))
* **mentor:** journal with checkable expectations, hypotheses, weekly dossier ([ac4b81e](https://github.com/Alisonka/english_agent/commit/ac4b81edbd7a02cb4fdb05b0507aee181245573f))
* **mentor:** keep the Mentor's long-term memory in LangGraph's Store ([6d7b63b](https://github.com/Alisonka/english_agent/commit/6d7b63bbf9a45a5eb2fb712fde05f4fdbde2fbbe))
* **mentor:** orchestrator session with tools, limits, shadow mode and fallback ([f6e1454](https://github.com/Alisonka/english_agent/commit/f6e1454399564b3576483d952df77022db7a3cfb))
* **mentor:** start sessions only on events that need judgement ([fffafb9](https://github.com/Alisonka/english_agent/commit/fffafb99f0f6b1262ec662504841328825d5b6d1))
* **observability:** a dashboard row for what learners say, who leaves and the day's budget ([b1e8bbe](https://github.com/Alisonka/english_agent/commit/b1e8bbe9aa9a5969f098ead8a9c5c5a6fd878586))
* **observability:** one trace per job, sampled routine traces, model I/O backends can read ([9a9d192](https://github.com/Alisonka/english_agent/commit/9a9d1924d1c26007b551bdd9ebec6a1146011d57))
* **observability:** queue wait, learner on traces, Prometheus stack ([5901995](https://github.com/Alisonka/english_agent/commit/5901995516ba3a966c0e1bf0b67c13895e97e649))
* **onboarding:** adaptive placement test that builds the knowledge map ([baab3f9](https://github.com/Alisonka/english_agent/commit/baab3f962c376bed41c57025f2ed556690611c2b))
* **ops:** a product view: do learners answer, stay, remember and accept their grades ([e632ae8](https://github.com/Alisonka/english_agent/commit/e632ae88b4fe841069c8126188ec66690c09151a))
* **ops:** alert when the scheduler tick stops ([cc69305](https://github.com/Alisonka/english_agent/commit/cc693059dbbc56b64bec3e400d11ad00ef50716c))
* **ops:** check each backup, copy it off the server, alert when backups stop ([653c604](https://github.com/Alisonka/english_agent/commit/653c6047a2a3fa4bc77914935f4364305650fabf))
* **ops:** read-only MCP server with the operator's views ([22ebeb1](https://github.com/Alisonka/english_agent/commit/22ebeb12e53e965b973c215f96a0c8f61ea991d8))
* **planning:** day plan as a document, deterministic fallback policy, morning executes the plan ([869dee0](https://github.com/Alisonka/english_agent/commit/869dee059dfcb598d15c255f54c8b21e5b17a851))
* **planning:** policy layer and plan dry-run ([ce2693b](https://github.com/Alisonka/english_agent/commit/ce2693b8f228265fdcf22405a1f8d88c74c5655d))
* **planning:** the rules plan light days, review days and checkpoint exams ([c7968a1](https://github.com/Alisonka/english_agent/commit/c7968a13c3954df75847313efdad8697f4f5fd5b))
* **practice:** a Planner picks the day's reviews from the learner's own cards ([069acac](https://github.com/Alisonka/english_agent/commit/069acac579aaaf42dbaa29775990f2ecef7b2cfa))
* **practice:** choose quiz questions by the learner's chance of a right answer ([ba649a3](https://github.com/Alisonka/english_agent/commit/ba649a37de7b65abb145a87045eb72720040c2c6))
* **profile:** a Reflector reads each learner's new errors and steers practice and feedback ([6b34c1e](https://github.com/Alisonka/english_agent/commit/6b34c1ee8db4a31b40cc9948a624befff4801b05))
* **profile:** Diagnostician with read tools replaces the one-shot Reflector ([09ebb2d](https://github.com/Alisonka/english_agent/commit/09ebb2d75bf02d4bfa2db419ebc0d39d6d526bce))
* **progress:** /progress and a Sunday digest of the week ([cc292be](https://github.com/Alisonka/english_agent/commit/cc292bededba18190c9ecc3003f5c5fbdb25d76d))
* **storage:** one evidence table every agent decision must cite ([94b4d3d](https://github.com/Alisonka/english_agent/commit/94b4d3de6cacc87009385cbf688d7ab85f7a70e4))
* **tutor:** /ask remembers the day's earlier questions ([e10f439](https://github.com/Alisonka/english_agent/commit/e10f4392135c5436810cbf3d935edd1f7eb096e1))


### Fixed

* **bot:** count quiz questions in Russian, promise a translation only on step days ([7125a2d](https://github.com/Alisonka/english_agent/commit/7125a2d561d55f6d4919f1a52e824e99ca7bb14f))
* **bot:** use a gender-neutral dispute button ([eb226b3](https://github.com/Alisonka/english_agent/commit/eb226b3ad82283b9e488ef1e24d4c59454796e4c))
* **ci:** green the gate on SQLAlchemy 2.1, fsrs 6.3 and aiogram 3.31 typing ([6890498](https://github.com/Alisonka/english_agent/commit/6890498a3e36ce8b1c967145043de51ea5f90461))
* **course:** tell a resuming learner when the next lesson comes, never lose the pause note ([d352762](https://github.com/Alisonka/english_agent/commit/d352762761a39a982f21c92a81ba4280eaea1568))
* **evidence:** record a probe's answer as probe evidence ([4ae42db](https://github.com/Alisonka/english_agent/commit/4ae42dbedd8da7f554be523b3d18c2aa173edaba))
* **exam:** an exam whose opening send failed is opened again, a blocked chat is deactivated ([530b21a](https://github.com/Alisonka/english_agent/commit/530b21a249316344f8de1868cca27e40e7be8016))
* **forget:** erase what a job saved for a learner who used /forget while it ran ([515c700](https://github.com/Alisonka/english_agent/commit/515c70064131d7a25fdaa43609b7a4879667029d))
* **jobs:** give scheduled sends their own stream ([de165bd](https://github.com/Alisonka/english_agent/commit/de165bd3adb1dd20b2c5fbff4b17922c51082a90))
* **jobs:** prewarm the topic the morning will actually send ([3392c49](https://github.com/Alisonka/english_agent/commit/3392c49860013df48aaf6b5a2bf2b4b0c601d7a6))
* **llm:** price Opus 5.5 and stop budgets on unpriced models ([d86c496](https://github.com/Alisonka/english_agent/commit/d86c496362f0b4a9ce25223a51c3c23ab3821a85))
* **llm:** treat max_tokens and refusal stops as billed failures ([e9b354e](https://github.com/Alisonka/english_agent/commit/e9b354ee43963a91b48f3b2959c8d8cdfbd0585f))
* **mentor:** deliver review days and close days without a step ([607be99](https://github.com/Alisonka/english_agent/commit/607be99adb24e030da68f14b663ea3a759eebb9d))
* **mentor:** keep shadow sessions free of side effects ([cc724c9](https://github.com/Alisonka/english_agent/commit/cc724c942435b893f9c3f1d3d3d84f6e654c21c0))
* **mentor:** make code own step details and refuse unsendable plans ([cfe9e9f](https://github.com/Alisonka/english_agent/commit/cfe9e9f692aac43b18585029dc20bb9ec83bc50b))
* **mentor:** plan only after the day's lesson and leave failed sessions to the morning ([fba8688](https://github.com/Alisonka/english_agent/commit/fba868858a22dd6a80472661b36156f241cc8b6e))
* **mentor:** return bad tool arguments to the model and move upkeep to a job ([0d3120c](https://github.com/Alisonka/english_agent/commit/0d3120c8d58d085b7d2441021c8507991da0e211))
* **observability:** keep the trace of a content run a sampled-out send had to do ([c0d3396](https://github.com/Alisonka/english_agent/commit/c0d33965c476a7632c4017b02bf6b81444130cb7))
* **observability:** trace SQL on SQLAlchemy 2.1, log once, bound Jaeger ([081f3fb](https://github.com/Alisonka/english_agent/commit/081f3fb51cfc4628d771707f8f80697b260a9999))
* **ops:** clean up a failed dump, check backups when the bot starts ([75cd7f8](https://github.com/Alisonka/english_agent/commit/75cd7f895175a92626fc350290b41e61541ab56e))
* **ops:** keep Telegram chat ids out of the MCP views' answers ([572571c](https://github.com/Alisonka/english_agent/commit/572571cab4c3b4e4e5ef268938c6dd479ceea4c6))
* **ops:** the MCP server starts without a database and says what is missing ([365df10](https://github.com/Alisonka/english_agent/commit/365df1050cf27a289e6b0d7381014bd30c0f52bd))
* **pipeline:** send reviews when the day's topic could not be written ([cac0fd6](https://github.com/Alisonka/english_agent/commit/cac0fd64b04467bec2a25da10f71dd62bc96bd92))
* **practice:** keep two messages from saying what is not so ([f31b232](https://github.com/Alisonka/english_agent/commit/f31b232411c5a7be6057282f883e91da5c46dee2))
* **progression:** finish the topic in progress before an earlier untouched one ([347c12a](https://github.com/Alisonka/english_agent/commit/347c12ab48598f0b9f84bb709d4fd7f08b064127))
* **research:** check every redirect hop against the allowlist ([1ab459a](https://github.com/Alisonka/english_agent/commit/1ab459ab3716e6ed2bb388df0a4694625cce3006))
* **soak:** seed step content, cover the quiz, never call the model ([09228a3](https://github.com/Alisonka/english_agent/commit/09228a388a4b86715db08702a6c43b02d9680160))
* **srs:** keep the pre-rating card state in every review log ([f98c942](https://github.com/Alisonka/english_agent/commit/f98c94283f7e8529656496d0d9828bfb53124f6c))


### Changed

* **evals:** keep the golden set in one file ([60ffd6c](https://github.com/Alisonka/english_agent/commit/60ffd6cad76eeb709079f3e2ea8ddcb380789b1f))
* **exam:** run exams and the placement test as a LangGraph graph that waits for answers ([aaf54b7](https://github.com/Alisonka/english_agent/commit/aaf54b7a05ae24871e342fc21448d53ffdb9290a))
* **grading:** grade and arbitrate translations with LangGraph graphs ([85174d2](https://github.com/Alisonka/english_agent/commit/85174d2119305eabaccab5761eb4a0ee073f20f0))
* **llm:** cache the shared system prefix, not a one-off tail ([39cdf81](https://github.com/Alisonka/english_agent/commit/39cdf81163709eab878b38bc9080c4f19452630a))
* **llm:** one tool loop and one budget meter for every agent ([b060e80](https://github.com/Alisonka/english_agent/commit/b060e801b0f709530232f56ca3a6dd4760ee10d1))
* **llm:** run the agent loop and the forced call as LangGraph graphs ([79cef4e](https://github.com/Alisonka/english_agent/commit/79cef4ea59c637eb5eb6f11c385184f69904b364))
* **mentor:** drop the due_reviews tool ([d991184](https://github.com/Alisonka/english_agent/commit/d9911849e886266143e8456e3d873e3858d3372c))
* **mentor:** reuse a current diagnosis and store new ones ([856381b](https://github.com/Alisonka/english_agent/commit/856381b9fb074ea905d5cfccde4b2cf3147a8ff8))
* **mentor:** run the evening session and the exercise composer as LangGraph graphs ([9d7444d](https://github.com/Alisonka/english_agent/commit/9d7444dd55dcb9e67ed8545e5d509ab7f255cf6f))
* one execution path, no one-off tools ([80bd5b4](https://github.com/Alisonka/english_agent/commit/80bd5b4b10beebb4268d34454562944738164026))
* **pipeline:** remove the legacy single-lesson writer ([dee2d11](https://github.com/Alisonka/english_agent/commit/dee2d1156da071bdb66505c3d5c0265abde2abda))
* remove code nothing runs ([f8ac46c](https://github.com/Alisonka/english_agent/commit/f8ac46c751fc5d004c4851210788f59737934e04))

## [0.1.2](https://github.com/Alisonka/english_agent/compare/v0.1.1...v0.1.2) (2026-11-15)


### Added

* **generation:** planner, step writer and summary writer ([1e212f6](https://github.com/Alisonka/english_agent/commit/1e212f6665e9a9c2be1ff337c139babe4f689a98))
* **models:** topic plan, steps, summary and topic content ([8da7d50](https://github.com/Alisonka/english_agent/commit/8da7d5055abd0648dda7bf109a19b4afd7617165))
* **pipeline:** teach topics in steps, with cumulative practice and a cheat sheet ([366c719](https://github.com/Alisonka/english_agent/commit/366c719a9f5669b8635b8ab65e0afadad8687428))
* **practice:** cumulative quiz and translation selection from step banks ([401c2c5](https://github.com/Alisonka/english_agent/commit/401c2c55e88a3ce3be98dedffc210210e3a02033))
* **progression:** step ordering, re-teach, step rendering and topic weak points ([a55c03d](https://github.com/Alisonka/english_agent/commit/a55c03dd4bf330c301fcaec344158365cc31815e))
* **storage:** step columns, practice payload, progress and accuracy queries ([c92ead3](https://github.com/Alisonka/english_agent/commit/c92ead383369095be974b86c2eca02236e8b34aa))

## [0.1.1](https://github.com/Alisonka/english_agent/compare/v0.1.0...v0.1.1) (2026-11-13)


### Added

* **content:** write each lesson once per topic and level, share it with every learner ([aca8f20](https://github.com/Alisonka/english_agent/commit/aca8f202031ac86a4681c34617e355a81e903a82))
* **jobs:** TaskIQ worker and scheduler over Redis; bot, worker, scheduler services ([49546b8](https://github.com/Alisonka/english_agent/commit/49546b8a44435b4981eb0bf2a6a03c762351f918))
* **observability:** job traces, Prometheus metrics, admin alerts, load test ([00d45fa](https://github.com/Alisonka/english_agent/commit/00d45fa906c219b96639b405ea237ccc6ec59940))
* **schedule:** per-learner schedule and next-unsent-topic progression ([67b0862](https://github.com/Alisonka/english_agent/commit/67b0862ac572dffc71f9d1ff89a915814d687963))
* **storage:** learner model with core items, FSRS reviews and a vers… ([967ff8e](https://github.com/Alisonka/english_agent/commit/967ff8edede20e03ba4dbb8dbba1b062bea3f773))
* **storage:** learner model with core items, FSRS reviews and a versioned profile ([548a4cf](https://github.com/Alisonka/english_agent/commit/548a4cfe117f7d1bd4790378b547912c3bde141a))


### Changed

* **llm:** async Claude client, research, writer and grader ([a273b8e](https://github.com/Alisonka/english_agent/commit/a273b8e220e27b9ca931e49d6eed3fd43ebf0ba7))
* **runtime:** async storage and an aiogram bot on one event loop ([a70b1d8](https://github.com/Alisonka/english_agent/commit/a70b1d82c47174520b53ba2391ceed74e5f79c99))

## [0.1.0] - 2026-11-11

### Added

- Practice after the lesson. The writer now also returns `quiz` (3 Telegram quiz
  polls) and `translation` (3 RU->EN sentences) in the same call (lesson schema v3).
  The app sends the quiz `QUIZ_DELAY_MINUTES` after the lesson and the translation
  task at `TRANSLATION_SEND_TIME`, records poll answers and sends the result after
  the last one. A text reply to the translation task is graded by `GRADER_MODEL` at
  `GRADER_EFFORT` (`src/english_agent/grader.py`) and answered with corrections, an
  explanation and a "disagree" button. Wrong answers go to `errors`. Migration
  `0002_practice`: `practice_deliveries`, `quiz_polls`, `quiz_answers`,
  `translation_answers`. New settings: `QUIZ_DELAY_MINUTES`, `TRANSLATION_SEND_TIME`,
  `PRACTICE_GAP_MINUTES`, `PRACTICE_CUTOFF_TIME`, `GRADER_MODEL`, `GRADER_EFFORT`.
- PostgreSQL storage (`src/english_agent/storage/`): SQLAlchemy 2.0 (sync, psycopg 3)
  mappings and repositories that return pydantic records (`models/storage.py`), with
  Alembic migrations (`migrations/`, `0001_initial`: `learners`, `lessons`, `items`,
  `errors`, `cards`, `review_logs`). Sent and failed lessons are recorded, one per
  learner per day, so a restart or a manual run never sends a day twice. New
  settings: `DATABASE_URL`, `LESSON_SEND_TIME`, `TIMEZONE`.
- Server process `python -m english_agent.app`: the /level bot (long polling) and an
  APScheduler job that sends the daily lesson, with catch-up when started late.
  `Dockerfile` and compose services `postgres` (127.0.0.1 only), `migrate`, `app`.
- `python -m english_agent.storage import-learner-json` to move the old
  `.state/learner.json` level into the database.
- `scripts/pg_backup.sh` and systemd user units for a daily database backup.
- OpenTelemetry tracing (`src/english_agent/tracing.py`): one pipeline run becomes
  a trace of nested spans (`pipeline.run` -> `research.run` -> `llm.chat` /
  `tool.search_site` / `tool.fetch_page` / `tool.finish`, plus `writer.write_lesson`
  and `telegram.send_lesson`), with LLM model and token-usage attributes and HTTP
  child spans via `opentelemetry-instrumentation-httpx`. Each `llm.chat` span also
  records the model's own output (research notes and the lesson) as a
  `gen_ai.content.completion` event and an estimated `gen_ai.usage.cost_usd` derived
  from token counts via a local price table (`src/english_agent/llm/pricing.py`);
  prompts and fetched page text are never recorded, and the Telegram bot token is
  scrubbed from captured URLs. Tracing is
  opt-in: it is a no-op unless `OTEL_EXPORTER_OTLP_ENDPOINT` is set, so CI and normal
  runs are unaffected. A `docker-compose.yml` runs Jaeger locally for viewing traces
  (OTLP/HTTP on `:4318`, UI on `:16686`). New setting: `OTEL_EXPORTER_OTLP_ENDPOINT`.

- Telegram delivery (`src/english_agent/telegram/`): a `Lesson` is rendered as a
  scannable Telegram HTML message — emoji-anchored sections, an always-visible
  "суть" (key idea), the detailed theory in a collapsible `<blockquote expandable>`
  with bold paragraph labels, highlighted constructions in bold, compact one-line
  examples, and sources as links. Long lessons are packed into several messages on
  whole-section boundaries (keeping the theory quote intact) under the 4096-character
  limit, and sent through the Bot API. The pipeline sends by default; `--no-send`
  only prints the JSON. `python -m english_agent.telegram chats|ping` helps find the
  chat id and test delivery. New settings: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`.
- Daily schedule (`.github/workflows/daily-lesson.yml`, 15-minute timeout): without
  `--topic` the pipeline picks the topic of the day from `CURRICULUM_START_DATE`,
  announces the end of the course once, and reports failed lessons to the chat.
- Component versioning for the pipeline (`src/english_agent/versions.py`): a
  central registry of schema versions and prompt content fingerprints, plus a
  `Provenance` passport (pipeline version, component, schema version, LLM model,
  prompt fingerprints, curriculum version, timestamp).
- `Lesson` and `ResearchResult` now carry an optional `provenance` field recording
  exactly how each artifact was produced, for reproducibility and traceability.
- Developer tooling: `ruff` (lint + format) and `mypy` (type checking) with
  configuration in `pyproject.toml`, plus a `.python-version` file.
- Pre-commit hooks (`.pre-commit-config.yaml`): ruff lint + format and basic file
  hygiene checks, run automatically before each commit.

### Changed

- `LLM_MAX_TOKENS` default raised from 4096 to 8192: the writer now also writes the
  practice, and adaptive thinking counts against the limit.
- `Lesson` schema reshaped for readable messenger delivery (schema version 1 -> 2):
  new required `key_idea_ru` (one-sentence core idea, shown first and never hidden),
  `rule_ru` shortened (max 1200) and written as short labelled paragraphs, and
  `nuances_ru` trimmed to 3-4 short items (max 200 chars each). The
  `write_lesson_system` prompt was updated to match.
- Formatted the codebase with `ruff format` and fixed lint / type findings.

- The learner's level is stored in the `learners` table instead of
  `.state/learner.json` (`LEARNER_STATE_PATH` is gone); sending a lesson now needs
  `DATABASE_URL` (or `--no-store`).
- Jaeger ports are published on 127.0.0.1 only.

### Deprecated

### Removed

- `.github/workflows/daily-lesson.yml`: the daily lesson is sent by the server app.

### Fixed

### Security

## [0.1.0] - 2026-10-22

### Added

- Research agent that gathers A2 English grammar material from curated sites
  (`src/english_agent/research/`).
- Lesson writer that turns research into daily A2 grammar lessons
  (`src/english_agent/writer.py`).
- Pipeline tying research and writing together (`src/english_agent/pipeline.py`).
- Anthropic (Claude) LLM client (`src/english_agent/llm/`).
- Runtime configuration via environment variables / `.env`
  (`src/english_agent/config.py`), with `.env.example` template.
- Curriculum topic files for A2 and B1 levels (`curriculum/`).
- Evaluation datasets (`evals/datasets/`).
- Test suite covering the client, writer, research agent, sitemaps, and stage-1 spec
  (`tests/`).

[Unreleased]: https://github.com/Alisonka/english_agent/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/Alisonka/english_agent/releases/tag/v0.1.0
