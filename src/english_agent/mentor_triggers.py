"""When a day is worth a Mentor session: the rules plan an ordinary day, the model the unusual ones.

Pure functions over the learner's fresh evidence, so the triggers are tested without a database:

- `repeated_failure`: at least two wrong answers on a topic, and under 60 % right on it;
- `suspected_gap`: at least two wrong answers on a topic with a prerequisite not known yet;
- `returned`: the latest lesson came after a pause, or the learner answers again after days of silence;
- `open_hypothesis`: a hypothesis is waiting for evidence;
- `found_it_hard`: the learner said a quiz was too hard (the rules already aim the next ones easier;
  why it was hard is the Mentor's question).
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from datetime import date, timedelta

from english_agent.models.storage import EvidenceRecord
from english_agent.policies import PAUSE_GAP, return_day
from english_agent.topic_graph import TopicGraph

MIN_WRONG = 2
FAILING_BELOW = 0.6
_ANSWERS = frozenset({"quiz_answer", "translation_sentence", "exam_answer", "probe"})


def is_correct(row: EvidenceRecord) -> bool | None:
    """Whether a graded answer was right; None for other events and for cancelled answers."""
    if row.kind not in _ANSWERS or row.cancelled_at is not None:
        return None
    if "is_correct" in row.payload:
        return bool(row.payload["is_correct"])
    verdict = row.payload.get("verdict")
    return None if verdict is None else verdict == "correct"


def evidence_outcome(row: EvidenceRecord) -> object:
    """What an evidence row says in one value: a verdict, right or wrong, or the learner's own word."""
    payload = row.payload
    if row.kind == "feedback":
        return f"{payload.get('about')}: {payload.get('value')}"
    return payload.get("verdict", payload.get("is_correct"))


def session_reasons(
    evidence: Iterable[EvidenceRecord],
    *,
    known: Collection[str],
    graph: TopicGraph,
    lesson_dates: Iterable[date],
    open_hypotheses: int,
    day: date,
) -> list[str]:
    """Why the learner's `day` needs the Mentor, in a stable order; empty when the rules can plan it."""
    answers: dict[str, list[bool]] = {}
    silence = 0  # the longest run of unanswered days that ended in this evidence
    said_hard = False
    for row in evidence:
        if row.kind == "missed_day":
            silence = max(silence, int(row.payload.get("streak", 1)))
        if row.kind == "feedback" and row.cancelled_at is None:
            said_hard |= (row.payload.get("about"), row.payload.get("value")) == ("quiz", "hard")
        correct = is_correct(row)
        if correct is not None and row.topic_id is not None:
            answers.setdefault(row.topic_id, []).append(correct)
    struggling = {topic: marks for topic, marks in answers.items() if marks.count(False) >= MIN_WRONG}
    reasons: list[str] = []
    if any(sum(marks) / len(marks) < FAILING_BELOW for marks in struggling.values()):
        reasons.append("repeated_failure")
    if any(
        prerequisite not in known
        for topic in struggling
        if topic in graph.nodes
        for prerequisite in graph.prerequisites(topic)
    ):
        reasons.append("suspected_gap")
    back_to_answering = silence >= PAUSE_GAP.days and bool(answers)
    if return_day(lesson_dates) == day - timedelta(days=1) or back_to_answering:
        reasons.append("returned")
    if open_hypotheses:
        reasons.append("open_hypothesis")
    if said_hard:
        reasons.append("found_it_hard")
    return reasons
