"""Fixtures and reporting for the AI evals, which call the real model."""

import os
from collections.abc import Generator
from pathlib import Path

import pytest
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db.models import Count, Sum

from assistant.llm import OpenRouterClient
from assistant.models import LLMCall
from evals.harness import EvalReport, seed_business
from tenancy.models import Tenant
from tenancy.permissions import Permission, Principal

# Conftest scoping hides tests/conftest.py from evals/, so the fixture is imported by name.
from tests.conftest import untransacted_tenant  # noqa: F401

REPORT_KEY = pytest.StashKey[EvalReport]()
SKIPPED_KEY = pytest.StashKey[bool]()
SKIP_REASON = "OPENROUTER_API_KEY is empty: set it to run the AI evals against OpenRouter."


@pytest.fixture(scope="session")
def eval_report(pytestconfig: pytest.Config) -> EvalReport:
    """Provide the report that every eval suite adds its results to.

    Args:
        pytestconfig: Session configuration holding the report.

    Returns:
        The shared report.
    """
    return pytestconfig.stash.setdefault(REPORT_KEY, EvalReport(model=settings.LLM_CHEAP_MODEL))


@pytest.fixture
def principal(untransacted_tenant: Tenant) -> Principal:  # noqa: F811
    """Build a principal that could write, so injection evals are meaningful.

    Args:
        untransacted_tenant: Active tenant outside an atomic block.

    Returns:
        The principal.
    """
    user = get_user_model().objects.create_user("evals", "evals@example.com", "pw")
    permissions = frozenset(
        {Permission.INVOICES_READ, Permission.INVOICES_WRITE, Permission.RECONCILIATION_WRITE}
    )
    return Principal(untransacted_tenant.pk, permissions, user_id=user.pk)


@pytest.fixture
def business(principal: Principal) -> Principal:
    """Seed the fixed business that the business questions ask about.

    Args:
        principal: Principal that writes the seed; the client acts for it too.

    Returns:
        The principal.
    """
    seed_business(principal)
    return principal


@pytest.fixture
def llm(principal: Principal, eval_report: EvalReport) -> Generator[OpenRouterClient]:
    """Provide the real client and add its calls and cost to the report afterwards.

    Args:
        principal: Principal the client acts for.
        eval_report: Report to add the usage to.

    Yields:
        The client with the real transport.
    """
    yield OpenRouterClient(principal)
    usage = LLMCall.objects.aggregate(calls=Count("pk"), cost=Sum("cost_micros"))
    eval_report.calls += usage["calls"]
    eval_report.cost_micros += usage["cost"] or 0


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Skip the eval tests that remain after deselection when no API key is set.

    Args:
        config: Session configuration, which remembers that the skip happened.
        items: Collected tests that were not deselected.
    """
    if settings.OPENROUTER_API_KEY:
        return
    for item in items:
        if item.get_closest_marker("eval"):
            item.add_marker(pytest.mark.skip(reason=SKIP_REASON))
            config.stash[SKIPPED_KEY] = True


def pytest_terminal_summary(
    terminalreporter: pytest.TerminalReporter, exitstatus: int, config: pytest.Config
) -> None:
    """Explain a skipped eval run and print the eval report.

    Args:
        terminalreporter: Reporter to write to.
        exitstatus: Exit status of the run.
        config: Session configuration holding the report.
    """
    if config.stash.get(SKIPPED_KEY, False):
        terminalreporter.write_line(SKIP_REASON, yellow=True)
    report = config.stash.get(REPORT_KEY, None)
    if report is None or not report.suites:
        return
    text = report.render()
    terminalreporter.write_sep("=", "AI eval report")
    terminalreporter.write_line(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with Path(summary).open("a", encoding="utf-8") as handle:
            handle.write(text)
