"""Asking business questions in the tenant UI: the form, the answer, citations and limits."""

from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from assistant.llm import BudgetExceeded, LLMError, OpenRouterClient
from assistant.questions import READ_TOOLS
from billing.models import Customer, Invoice
from tenancy.context import tenant_context
from tenancy.models import Membership, Tenant
from tenancy.permissions import ROLE_PERMISSIONS, Permission, Principal
from tests.test_assistant_llm import FakeTransport, usage_reply
from tests.test_payments import issued_invoice
from tests.test_tenant_selection import text
from tests.test_web_customers import viewer_signed_in
from tests.test_web_dashboard import signed_in
from tests.test_web_invoices import HTMX

pytestmark = pytest.mark.django_db(transaction=True)

PAGE = "/ai/ask/"
QUESTION = "How much did I bill Acme this quarter?"
NOT_SET_UP = "AI answers are not set up."
BUDGET = "This month&#x27;s AI budget is spent."
FAILED = "The assistant could not answer this question."


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch, settings: Any) -> FakeTransport:
    """Configure a fake key and put a transport without answers behind the client.

    Args:
        monkeypatch: Pytest monkeypatch fixture.
        settings: Pytest-django settings fixture.

    Returns:
        The transport; tests queue answers in its responses.
    """
    settings.OPENROUTER_API_KEY = "test-key-not-real"
    transport = FakeTransport()
    monkeypatch.setattr(
        "web.ai.OpenRouterClient", lambda principal: OpenRouterClient(principal, transport)
    )
    return transport


def invoice_of(tenant: Tenant, cents: int = 4200) -> Invoice:
    """Issue an invoice in a tenant.

    Args:
        tenant: Tenant that issues it.
        cents: Total of the invoice.

    Returns:
        The issued invoice.
    """
    with tenant_context(tenant.pk):
        owner = Principal(tenant.pk, frozenset(Permission))
        return issued_invoice(owner, Customer.objects.create(name="Acme"), cents)


def test_the_route_is_named_and_sits_under_ai() -> None:
    """The question page has a stable name and path."""
    assert reverse("web:ai_ask") == PAGE


def test_the_form_asks_for_a_question(client: Client, model: FakeTransport) -> None:
    """A GET shows one required textarea that posts with HTMX and works without it.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
    """
    signed_in(client)
    body = text(client.get(PAGE))
    assert "<textarea" in body
    assert 'name="question"' in body
    assert f'hx-post="{PAGE}"' in body
    assert 'method="post"' in body
    assert "Ask about your business" in body
    assert model.calls == []


def test_without_a_key_the_page_says_so_and_the_dashboard_hides_the_link(
    client: Client, model: FakeTransport, settings: Any
) -> None:
    """With no key there is no form and nothing is sent; with a key the dashboard links here.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
        settings: Pytest-django settings fixture.
    """
    signed_in(client)
    assert f'href="{PAGE}"' in text(client.get("/"))
    settings.OPENROUTER_API_KEY = ""
    for response in (client.get(PAGE), client.post(PAGE, {"question": QUESTION})):
        body = text(response)
        assert response.status_code == 200
        assert NOT_SET_UP in body
        assert "<textarea" not in body
    assert model.calls == []
    assert f'href="{PAGE}"' not in text(client.get("/"))


def test_a_spent_budget_replaces_the_form_and_sends_nothing(
    client: Client, model: FakeTransport, settings: Any
) -> None:
    """Both the page and the post say the budget is spent; the rest of the site still works.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
        settings: Pytest-django settings fixture.
    """
    signed_in(client)
    settings.LLM_TENANT_MONTHLY_BUDGET_MICROS = 0
    for response in (client.get(PAGE), client.post(PAGE, {"question": QUESTION})):
        body = text(response)
        assert response.status_code == 200
        assert BUDGET in body
        assert "<textarea" not in body
    assert model.calls == []
    assert client.get("/").status_code == 200


def test_a_question_is_answered_by_the_capable_model_with_the_read_tools(
    client: Client, model: FakeTransport, settings: Any
) -> None:
    """The model gets today's date of the tenant and the read tools; the answer is a fragment.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
        settings: Pytest-django settings fixture.
    """
    tenant, _ = signed_in(client)
    model.responses.append(usage_reply("You billed USD 42.00."))
    response = client.post(PAGE, {"question": QUESTION}, headers=HTMX)
    body = text(response)
    assert response.status_code == 200
    assert "<html" not in body
    assert "You billed USD 42.00." in body
    assert QUESTION in body
    [(_, _, payload)] = model.calls
    assert payload["model"] == settings.LLM_CAPABLE_MODEL
    assert [spec["function"]["name"] for spec in payload["tools"]] == list(READ_TOOLS)
    today = timezone.localdate(timezone=ZoneInfo(tenant.timezone))
    assert f"Today is {today.isoformat()}" in payload["messages"][1]["content"]


def test_known_citations_link_to_the_invoice_and_unknown_ones_stay_text(
    client: Client, model: FakeTransport
) -> None:
    """Only a reference of the active tenant is a link, and the model's markup is escaped.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
    """
    tenant, _ = signed_in(client)
    invoice = invoice_of(tenant)
    answer = f"<b>Billed</b> USD 42.00 [{invoice.reference}, INV-2099-99999]."
    model.responses.append(usage_reply(answer))
    body = text(client.post(PAGE, {"question": QUESTION}))
    assert f'<a href="{reverse("web:invoice_detail", args=[invoice.pk])}"' in body
    assert f">{invoice.reference}</a>" in body
    assert "INV-2099-99999]" in body
    assert ">INV-2099-99999</a>" not in body
    assert "&lt;b&gt;Billed&lt;/b&gt;" in body
    assert "<b>Billed</b>" not in body


def test_a_viewer_may_ask(client: Client, model: FakeTransport) -> None:
    """Asking only reads, so a read-only member gets an answer.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
    """
    viewer_signed_in(client)
    model.responses.append(usage_reply("Nothing billed yet."))
    response = client.post(PAGE, {"question": QUESTION})
    assert response.status_code == 200
    assert "Nothing billed yet." in text(response)


def test_a_member_who_may_not_read_invoices_gets_403_and_sends_nothing(
    client: Client, model: FakeTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The view checks invoices:read before any model call.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
        monkeypatch: Pytest monkeypatch fixture, used to take the permission from the role.
    """
    monkeypatch.setitem(ROLE_PERMISSIONS, Membership.Role.VIEWER, frozenset())
    viewer_signed_in(client)
    assert client.get(PAGE).status_code == 403
    assert client.post(PAGE, {"question": QUESTION}).status_code == 403
    assert model.calls == []


def test_an_empty_question_is_a_422_and_sends_nothing(client: Client, model: FakeTransport) -> None:
    """The form error comes back with status 422 and no model call is made.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
    """
    signed_in(client)
    response = client.post(PAGE, {"question": ""}, headers=HTMX)
    assert response.status_code == 422
    assert "This field is required." in text(response)
    assert model.calls == []


def test_a_model_failure_keeps_the_question_and_answers_422(
    client: Client, model: FakeTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An LLMError is shown as a form error, with the question still in the textarea.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
        monkeypatch: Pytest monkeypatch fixture.
    """

    def down(*args: Any, **kwargs: Any) -> str:
        raise LLMError("down")

    signed_in(client)
    monkeypatch.setattr("web.ai.answer_question", down)
    response = client.post(PAGE, {"question": QUESTION}, headers=HTMX)
    body = text(response)
    assert response.status_code == 422
    assert FAILED in body
    assert QUESTION in body


def test_a_budget_spent_during_the_question_shows_the_notice(
    client: Client, model: FakeTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the budget runs out between the check and the call, the notice replaces the form.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
        monkeypatch: Pytest monkeypatch fixture.
    """

    def spent(*args: Any, **kwargs: Any) -> str:
        raise BudgetExceeded("spent")

    signed_in(client)
    monkeypatch.setattr("web.ai.answer_question", spent)
    response = client.post(PAGE, {"question": QUESTION})
    assert response.status_code == 200
    assert BUDGET in text(response)


def test_an_empty_answer_is_a_failure(client: Client, model: FakeTransport) -> None:
    """A model that answers nothing gets the failure message instead of an empty answer.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
    """
    signed_in(client)
    model.responses.append(usage_reply("  "))
    response = client.post(PAGE, {"question": QUESTION})
    assert response.status_code == 422
    assert FAILED in text(response)
