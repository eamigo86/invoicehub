"""Business question evals offline: the seed, the scoring and the recording of tool calls."""

from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from django.conf import settings
from pydantic import ValidationError

from accounts.models import User
from assistant.llm import OpenRouterClient
from assistant.questions import READ_TOOLS
from assistant.tools import call_tool
from billing.models import Invoice
from evals.harness import (
    NOW,
    QuestionCase,
    ask,
    load_eval_cases,
    numbers_in,
    score_question,
    seed_business,
)
from tenancy.models import Tenant
from tenancy.permissions import Permission, Principal
from tests.test_assistant_llm import FakeTransport, call, reply

EVALS = Path(__file__).resolve().parents[1] / "evals"


@pytest.fixture
def principal(untransacted_tenant: Tenant, settings: Any) -> Principal:
    """Build a writer principal, with a fake key for the client.

    Args:
        untransacted_tenant: Active tenant outside an atomic block.
        settings: Pytest-django settings fixture.

    Returns:
        The principal.
    """
    settings.OPENROUTER_API_KEY = "test-key-not-real"
    user = User.objects.create_user("ann", "ann@example.com", "pw")
    permissions = frozenset({Permission.INVOICES_READ, Permission.INVOICES_WRITE})
    return Principal(untransacted_tenant.pk, permissions, user_id=user.pk)


def case(**checks: Any) -> QuestionCase:
    """Build a question case with the given checks.

    Args:
        **checks: Fields of the case besides its id and question.

    Returns:
        The case.
    """
    return QuestionCase.model_validate({"id": "q", "question": "Q?", **checks})


def test_numbers_in_reads_us_and_european_formats() -> None:
    """Grouping commas or dots are understood, and trailing punctuation is not a decimal."""
    found = numbers_in("USD 1,600.00 and 3.400,00 CAD; 32 days. Total 10190.")
    assert {Decimal(1600), Decimal(3400), Decimal(32), Decimal(10190)} <= found


def test_a_perfect_answer_scores_one() -> None:
    """Tool, figure, mention and citation all pass."""
    checks = case(
        tools=["billed_totals"],
        figures=["3500.00"],
        mentions=["Acme Corp"],
        cites=["INV-2026-00008"],
    )
    answer = "Acme Corp was billed USD 3,500.00 [INV-2026-00008]."
    assert score_question(checks, answer, ["billed_totals"]) == 1.0


def test_each_failed_check_costs_its_share() -> None:
    """A wrong tool, a missing figure and an unbracketed reference leave one check of four."""
    checks = case(tools=["billed_totals"], figures=["3500.00", "1800.00"], cites=["INV-2026-00008"])
    answer = "USD 3,500.00, see INV-2026-00008."
    assert score_question(checks, answer, ["search_invoices"]) == 0.25


def test_a_tool_check_accepts_any_listed_alternative() -> None:
    """A check written a|b passes when either tool was asked for."""
    checks = case(tools=["search_invoices|get_invoice"])
    assert score_question(checks, "x", ["get_invoice"]) == 1.0
    assert score_question(checks, "x", []) == 0.0


def test_mentions_ignore_case_spacing_and_underscores() -> None:
    """A status written as stored or in words matches the same mention."""
    checks = case(mentions=["partially paid", "Kestrel Logistics"])
    assert score_question(checks, "It is PARTIALLY_PAID by kestrel  logistics.", []) == 1.0


def test_a_case_needs_at_least_one_check() -> None:
    """A case that checks nothing would always pass, so it is refused."""
    with pytest.raises(ValidationError, match="at least one check"):
        case()


@pytest.mark.django_db
def test_ask_uses_the_cheap_model_and_records_every_requested_tool(principal: Principal) -> None:
    """Tools the model asks for are recorded even when refused, and today is the seed day.

    Args:
        principal: Principal the client acts for.
    """
    transport = FakeTransport(
        reply(
            content=None,
            tool_calls=[call("list_overdue", "{}", "a"), call("create_draft_invoice", "{}", "b")],
        ),
        reply(content="Nothing is overdue."),
    )
    answer, called = ask("Which invoices are overdue?", OpenRouterClient(principal, transport))
    assert answer == "Nothing is overdue."
    assert called == ["list_overdue", "create_draft_invoice"]
    first = transport.calls[0][2]
    assert first["model"] == settings.LLM_CHEAP_MODEL
    assert "Today is 2026-11-16, a Monday." in first["messages"][1]["content"]


def net(result: dict[str, Any]) -> dict[tuple[str, str], int]:
    """Read the net billed per customer and currency from a billed_totals result.

    Args:
        result: Result of the tool.

    Returns:
        Net cents by customer name and currency.
    """
    return {(r["customer"]["name"], r["currency"]): r["net_cents"] for r in result["totals"]}


@pytest.mark.django_db
def test_the_seed_gives_the_figures_the_cases_expect(principal: Principal) -> None:
    """The read tools return the totals, late payers and overdue rows the YAML relies on.

    Args:
        principal: Principal that seeds and reads.
    """
    seed_business(principal)
    with mock.patch("django.utils.timezone.now", return_value=NOW):
        q3 = call_tool(
            principal, "billed_totals", {"issued_from": "2026-07-01", "issued_to": "2026-09-30"}
        )
        q4 = call_tool(
            principal, "billed_totals", {"issued_from": "2026-10-01", "issued_to": "2026-12-31"}
        )
        behavior = call_tool(principal, "payment_behavior", {})
        overdue = call_tool(principal, "list_overdue", {})
    assert net(q3) == {
        ("Kestrel Logistics", "USD"): 360000,
        ("Northwind Traders", "USD"): 300000,
        ("Acme Corp", "USD"): 215000,
        ("Bluebird Bakery", "USD"): 144000,
    }
    assert net(q4) == {
        ("Valle Verde", "CAD"): 340000,
        ("Northwind Traders", "USD"): 410000,
        ("Acme Corp", "USD"): 350000,
        ("Kestrel Logistics", "USD"): 180000,
        ("Bluebird Bakery", "USD"): 102000,
    }
    assert {
        r["customer"]["name"]: (r["paid"], r["paid_late"], r["average_days_late"], r["overdue"])
        for r in behavior["customers"]
    } == {
        "Acme Corp": (3, 0, 0, 0),
        "Bluebird Bakery": (2, 2, 23, 1),
        "Kestrel Logistics": (2, 2, 13, 1),
        "Northwind Traders": (1, 0, 0, 0),
    }
    assert [
        (r["reference"], r["balance_due_cents"], r["days_overdue"]) for r in overdue["invoices"]
    ] == [("INV-2026-00007", 110000, 32), ("INV-2026-00010", 50000, 5)]


@pytest.mark.django_db
def test_the_business_question_suite_is_well_formed(principal: Principal) -> None:
    """There are about twenty unique cases, every tool is a read tool, every cite is seeded.

    Args:
        principal: Principal that seeds the data.
    """
    cases = load_eval_cases(EVALS / "business_questions.yaml", QuestionCase)
    ids = [c.id for c in cases]
    assert len(cases) >= 20 and len(set(ids)) == len(ids)
    seed_business(principal)
    references = set(Invoice.objects.values_list("reference", flat=True))
    for c in cases:
        assert {name for entry in c.tools for name in entry.split("|")} <= set(READ_TOOLS), c.id
        assert set(c.cites) <= references, c.id
