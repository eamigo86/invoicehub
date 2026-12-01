"""Business questions eval: correct tool calls and figures over a fixed seed, cheap model."""

from pathlib import Path

import pytest

from assistant.llm import LLMClient, LLMError
from evals.harness import (
    EvalReport,
    QuestionCase,
    SuiteResult,
    ask,
    load_eval_cases,
    score_question,
)
from tenancy.permissions import Principal

pytestmark = [pytest.mark.eval, pytest.mark.django_db]

CASES = load_eval_cases(Path(__file__).with_name("business_questions.yaml"), QuestionCase)
THRESHOLD = 0.90


def test_business_questions(llm: LLMClient, business: Principal, eval_report: EvalReport) -> None:
    """Fail when the share of passed tool, figure, wording and citation checks drops too low.

    Args:
        llm: Client under evaluation, acting for the seeded tenant.
        business: Principal of the seeded business.
        eval_report: Report that collects this suite's scores.
    """
    suite = SuiteResult("Business questions", THRESHOLD)
    eval_report.suites.append(suite)
    answers: dict[str, str] = {}
    for case in CASES:
        try:
            answers[case.id], called = ask(case.question, llm)
        except LLMError as exc:
            answers[case.id], called = f"no answer: {exc}", []
        suite.scores[case.id] = score_question(case, answers[case.id], called)
    failing = {cid: answers[cid] for cid, score in suite.scores.items() if score < 1}
    assert suite.passed, f"Accuracy {suite.accuracy:.1%} is below {THRESHOLD:.0%}: {failing}"
