"""The translation grader against a labelled set: how often it marks a right answer wrong.

Each case is a task of three sentences, one learner's answer and the verdict a careful teacher
gives each sentence (`evals/datasets/translations-v1.yaml`). The run grades every case with the
real prompt and model and counts the two failures that matter:

- a false rejection: a right sentence graded "fixed" or "missing". The one that costs trust: the
  learner did it right and was told otherwise;
- a false acceptance: a sentence with an error graded "correct".

Run it before and after every change to the grader's prompt or model. It spends real money, under
one `--max-cost` cap:

    uv run python -m english_agent.grader_eval --max-cost 1
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import get_args

import yaml
from pydantic import BaseModel, Field, model_validator

from english_agent.config import get_settings
from english_agent.grader import grade_translation
from english_agent.llm import AnthropicLLM, LLMError, LLMWriteError, make_client
from english_agent.llm.agent_loop import Budget, BudgetExceeded, MeteredLLM
from english_agent.models.cefr import Cefr
from english_agent.models.practice import TRANSLATION_SIZE, TranslationGrade, TranslationTask, TranslationVerdict
from english_agent.models.storage import GradingInput, GradingSentence
from english_agent.paths import repo_root

VERDICTS = frozenset(get_args(TranslationVerdict))


class GradingCase(BaseModel):
    id: str
    why: str  # what the case is there to catch
    topic_id: str
    title_en: str
    title_ru: str
    cefr: Cefr
    sentences: list[TranslationTask] = Field(min_length=TRANSLATION_SIZE, max_length=TRANSLATION_SIZE)
    answer: str
    # Per sentence, the verdict a careful teacher gives; "fixed|missing" allows either.
    expected: list[str] = Field(min_length=TRANSLATION_SIZE, max_length=TRANSLATION_SIZE)

    @model_validator(mode="after")
    def known_verdicts(self) -> GradingCase:
        unknown = sorted({verdict for allowed in self.allowed for verdict in allowed} - VERDICTS)
        if unknown:
            raise ValueError(f"{self.id}: unknown verdicts {unknown}")
        return self

    @property
    def allowed(self) -> list[frozenset[str]]:
        return [frozenset(part.strip() for part in verdicts.split("|")) for verdicts in self.expected]

    def task(self) -> GradingInput:
        """The case as the grader gets a real task."""
        sentences = [
            GradingSentence(n=number, ru=s.ru, reference_en=s.reference_en, focus_ru=s.focus_ru)
            for number, s in enumerate(self.sentences, start=1)
        ]
        return GradingInput(
            title_en=self.title_en, title_ru=self.title_ru, cefr=self.cefr, topic_id=self.topic_id, sentences=sentences
        )


class GradingSet(BaseModel):
    version: int
    cases: list[GradingCase]

    @model_validator(mode="after")
    def unique_ids(self) -> GradingSet:
        ids = [case.id for case in self.cases]
        if len(ids) != len(set(ids)):
            raise ValueError("case ids must be unique")
        return self


def cases_path() -> Path:
    return repo_root() / "evals" / "datasets" / "translations-v1.yaml"


def load_cases(path: Path | None = None) -> GradingSet:
    return GradingSet.model_validate(yaml.safe_load((path or cases_path()).read_text(encoding="utf-8")))


@dataclass(frozen=True)
class Miss:
    """One sentence graded outside what the label allows."""

    case_id: str
    n: int
    graded: str  # the grader's verdict, or "error" when the case could not be graded at all
    expected: str


@dataclass
class Tally:
    sentences: int = 0
    agreed: int = 0
    right: int = 0  # labelled "correct" and nothing else
    false_rejections: int = 0  # of them, graded otherwise
    wrong: int = 0  # labels that do not allow "correct"
    false_acceptances: int = 0  # of them, graded "correct"
    misses: list[Miss] = field(default_factory=list)

    def count(self, case: GradingCase, verdicts: list[str] | None) -> None:
        """Add one case; `verdicts` are the grader's per sentence, None when grading failed."""
        for number, (expected, allowed) in enumerate(zip(case.expected, case.allowed, strict=True), start=1):
            graded = verdicts[number - 1] if verdicts is not None else "error"
            only_right, may_be_right = allowed == {"correct"}, "correct" in allowed
            self.sentences += 1
            self.agreed += graded in allowed
            self.right += only_right
            self.false_rejections += only_right and graded != "correct"
            self.wrong += not may_be_right
            self.false_acceptances += not may_be_right and graded == "correct"
            if graded not in allowed:
                self.misses.append(Miss(case.id, number, graded, expected))

    def render(self) -> str:
        def share(part: int, whole: int) -> str:
            return f"{part}/{whole}" + (f" ({part / whole:.0%})" if whole else "")

        lines = [f"NO  {m.case_id} #{m.n}: graded {m.graded}, expected {m.expected}" for m in self.misses]
        lines.append(
            f"agreement {share(self.agreed, self.sentences)}; "
            f"false rejections {share(self.false_rejections, self.right)}; "
            f"false acceptances {share(self.false_acceptances, self.wrong)}"
        )
        return "\n".join(lines)


Grade = Callable[[GradingInput, str], Awaitable[TranslationGrade]]


async def evaluate(grade: Grade, cases: list[GradingCase]) -> Tally:
    """Grade every case and count; a case the grader could not grade counts against it."""
    tally = Tally()
    for case in cases:
        try:
            graded = await grade(case.task(), case.answer)
        except BudgetExceeded:
            raise
        except (LLMError, LLMWriteError):
            tally.count(case, None)
            continue
        by_number = {sentence.n: sentence.verdict for sentence in graded.sentences}
        tally.count(case, [by_number[number] for number in range(1, TRANSLATION_SIZE + 1)])
    return tally


async def _run(args: argparse.Namespace) -> int:
    settings = get_settings()
    budget = Budget(max_calls=args.max_calls, max_cost_usd=args.max_cost, subject="the eval")
    async with make_client(settings) as client:
        llm = MeteredLLM(
            AnthropicLLM(settings, model=settings.grader_model, effort=settings.grader_effort, client=client), budget
        )

        async def grade(task: GradingInput, answer: str) -> TranslationGrade:
            return await grade_translation(llm, task, answer)

        try:
            tally = await evaluate(grade, load_cases().cases)
        except BudgetExceeded as error:
            print(f"stopped: {error} (calls {budget.calls}, ${budget.cost_usd:.2f})")
            return 2
    print(tally.render())
    print(f"{settings.grader_model}: model calls {budget.calls}, cost ${budget.cost_usd:.2f}")
    return 0 if tally.false_rejections <= args.max_false_rejections else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Grade the labelled translations (spends real money).")
    parser.add_argument("--max-cost", type=float, required=True, help="stop the eval past this many USD")
    parser.add_argument("--max-calls", type=int, default=200)
    parser.add_argument(
        "--max-false-rejections", type=int, default=0, help="right sentences marked wrong that still pass the run"
    )
    return asyncio.run(_run(parser.parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
