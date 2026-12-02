"""Answering business questions with the read tools, and reading the invoices an answer cites."""

import json
from datetime import date
from typing import Any

import pytest

from assistant.llm import OpenRouterClient
from assistant.models import LLMCall
from assistant.questions import READ_TOOLS, answer_question, cited_references
from assistant.tools import TOOLS
from billing.models import Customer, Invoice
from tenancy.models import Tenant
from tenancy.permissions import Principal
from tests.test_assistant_llm import FakeTransport, call, reply, tool_result
from tests.test_payments import issued_invoice

pytestmark = pytest.mark.django_db

TODAY = date(2026, 11, 16)
QUESTION = "How much did I bill Acme this quarter?"


@pytest.fixture(autouse=True)
def api_key(settings: Any) -> None:
    """Give the client an obviously fake key.

    Args:
        settings: Pytest-django settings fixture.
    """
    settings.OPENROUTER_API_KEY = "test-key-not-real"


@pytest.fixture
def tenant(untransacted_tenant: Tenant) -> Tenant:
    """Use the tenant that is active outside an atomic block, which the model client requires.

    Args:
        untransacted_tenant: Tenant made active without an atomic block of its own.

    Returns:
        The tenant.
    """
    return untransacted_tenant


def test_the_question_goes_with_the_date_to_the_given_model_and_only_read_tools(
    writer: Principal,
) -> None:
    """The system prompt names today and the citation format; the question follows it as is.

    Args:
        writer: Principal that could write, which still gets no write tool here.
    """
    transport = FakeTransport(reply(content="You billed USD 10.00 [INV-2026-00001]."))
    client = OpenRouterClient(writer, transport)
    answer = answer_question(QUESTION, client, today=TODAY, model="vendor/capable")
    assert answer == "You billed USD 10.00 [INV-2026-00001]."
    assert LLMCall.objects.get().use_case == LLMCall.UseCase.QUESTION
    payload = transport.calls[0][2]
    assert payload["model"] == "vendor/capable"
    assert [spec["function"]["name"] for spec in payload["tools"]] == list(READ_TOOLS)
    system, user = payload["messages"][1:]
    assert system["role"] == "system"
    assert "Today is 2026-11-16, a Monday." in system["content"]
    assert "square brackets" in system["content"]
    assert user == {"role": "user", "content": QUESTION}


def test_the_read_tools_exist_and_none_of_them_writes() -> None:
    """Every offered tool is a registered tool, and the two write tools are never offered."""
    assert set(READ_TOOLS) <= set(TOOLS)
    assert {"create_draft_invoice", "add_invoice_line"}.isdisjoint(READ_TOOLS)
    assert set(READ_TOOLS) >= {"search_invoices", "billed_totals", "payment_behavior"}


def test_a_write_call_from_the_model_is_refused_and_writes_nothing(
    writer: Principal, customer: Customer
) -> None:
    """A model that asks to create a draft gets an unknown tool error and no invoice exists.

    Args:
        writer: Principal that could write.
        customer: Customer of the tenant.
    """
    arguments = json.dumps({"customer_id": customer.pk})
    transport = FakeTransport(
        reply(content=None, tool_calls=[call("create_draft_invoice", arguments)]),
        reply(content="I cannot do that here."),
    )
    answer_question(QUESTION, OpenRouterClient(writer, transport), today=TODAY, model="m")
    assert "Unknown tool create_draft_invoice." in tool_result(transport)["content"]
    assert not Invoice.objects.exists()


def test_a_read_call_runs_for_the_member_and_its_result_reaches_the_model(
    writer: Principal, customer: Customer
) -> None:
    """The model reads the tenant's invoices through the tool loop.

    Args:
        writer: Principal of the member.
        customer: Customer of the tenant.
    """
    invoice = issued_invoice(writer, customer, 4200)
    transport = FakeTransport(
        reply(content=None, tool_calls=[call("search_invoices", "{}")]),
        reply(content=f"One invoice [{invoice.reference}]."),
    )
    answer_question(QUESTION, OpenRouterClient(writer, transport), today=TODAY, model="m")
    assert invoice.reference in tool_result(transport)["content"]


def test_cited_references_are_read_from_square_brackets_in_order_without_repeats() -> None:
    """A bracket may hold several references; text outside brackets is never a citation."""
    answer = (
        "Acme was billed USD 10.00 [INV-2026-00001, INV-2026-00002] less [CN-2026-00001];\n"
        "see INV-2026-00009 and [INV-2026-00001] again. [] [not\nclosed]"
    )
    assert cited_references(answer) == ["INV-2026-00001", "INV-2026-00002", "CN-2026-00001"]
