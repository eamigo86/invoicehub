"""Invoice draft eval: free-text requests against the cheap model, scored by field accuracy."""

from pathlib import Path

import pytest

from assistant.drafts import draft_from_text
from assistant.llm import LLMClient, LLMError
from evals.harness import DraftCase, EvalReport, SuiteResult, field_accuracy, load_eval_cases

pytestmark = [pytest.mark.eval, pytest.mark.django_db]

CASES = load_eval_cases(Path(__file__).with_name("draft_invoice.yaml"), DraftCase)
THRESHOLD = 0.90


def test_draft_accuracy(llm: LLMClient, eval_report: EvalReport) -> None:
    """Fail when field-level accuracy over the draft cases drops below the threshold.

    Args:
        llm: Client under evaluation.
        eval_report: Report that collects this suite's scores.
    """
    suite = SuiteResult("Invoice drafts", THRESHOLD)
    eval_report.suites.append(suite)
    for case in CASES:
        try:
            suite.scores[case.id] = field_accuracy(draft_from_text(case.text, llm), case.expected)
        except LLMError:
            suite.scores[case.id] = 0.0
    failing = [cid for cid, score in suite.scores.items() if score < 1]
    assert suite.passed, (
        f"Accuracy {suite.accuracy:.1%} is below {THRESHOLD:.0%}; below full: {failing}"
    )
