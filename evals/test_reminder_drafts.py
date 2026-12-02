"""Reminder drafts eval: required facts and a judged tone over overdue invoices, cheap model."""

from pathlib import Path

import pytest

from assistant.llm import LLMClient, LLMError
from assistant.tools import ToolError
from evals.harness import (
    EvalReport,
    ReminderCase,
    SuiteResult,
    judge_tone,
    load_eval_cases,
    remind,
    score_reminder,
    seed_reminders,
)
from tenancy.permissions import Principal

pytestmark = [pytest.mark.eval, pytest.mark.django_db]

CASES = load_eval_cases(Path(__file__).with_name("reminder_drafts.yaml"), ReminderCase)
THRESHOLD = 0.90


def test_reminder_drafts(llm: LLMClient, principal: Principal, eval_report: EvalReport) -> None:
    """Fail when the share of passed fact and tone checks drops too low.

    Args:
        llm: Client under evaluation, which also judges the tone.
        principal: Principal that writes the seed and the drafts.
        eval_report: Report that collects this suite's scores.
    """
    suite = SuiteResult("Reminder drafts", THRESHOLD)
    eval_report.suites.append(suite)
    invoices = seed_reminders(principal, CASES)
    drafts: dict[str, object] = {}
    for case in CASES:
        invoice = invoices[case.id]
        try:
            draft = remind(principal, invoice, llm)
            judged = judge_tone(f"{draft['subject']}\n{draft['body']}", llm)
        except (LLMError, ToolError) as exc:
            drafts[case.id] = f"no draft: {exc}"
            suite.scores[case.id] = 0.0
            continue
        drafts[case.id] = draft
        suite.scores[case.id] = score_reminder(case, invoice.reference, draft, judged)
    failing = {cid: drafts[cid] for cid, score in suite.scores.items() if score < 1}
    assert suite.passed, f"Accuracy {suite.accuracy:.1%} is below {THRESHOLD:.0%}: {failing}"
