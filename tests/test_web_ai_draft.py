"""Drafting an invoice from free text in the tenant UI: the form, the review and the limits."""

import json
from decimal import Decimal
from typing import Any

import pytest
from django.test import Client
from django.urls import reverse

from assistant.llm import LLMError, OpenRouterClient
from assistant.models import LLMCall
from tenancy.context import tenant_context
from tests.test_assistant_llm import FakeTransport, usage_reply
from tests.test_tenant_selection import text
from tests.test_web_customers import make_customer, viewer_signed_in
from tests.test_web_dashboard import signed_in
from tests.test_web_invoices import HTMX

pytestmark = pytest.mark.django_db(transaction=True)

PAGE = "/ai/draft/"
TEXT = "Bill Acme for March: 3 licenses at $49 and the setup, $300"
NOT_SET_UP = "AI drafting is not set up."
BUDGET = "This month&#x27;s AI budget is spent."
FAILED = "The assistant could not draft this invoice."


def model_reply(customer: str = "Acme", review: tuple[str, ...] = ()) -> dict[str, Any]:
    """Build the answer of the model for a draft of two lines.

    Args:
        customer: Customer name as the model read it.
        review: Fields the model was unsure about.

    Returns:
        The response a transport gives back.
    """
    draft = {
        "customer_name": customer,
        "lines": [
            {"description": "License <b>March</b>", "quantity": "3", "unit_price_minor": 4900},
            {"description": "Setup", "quantity": "1", "unit_price_minor": 30000},
        ],
        "needs_review": list(review),
    }
    return usage_reply(json.dumps(draft), cost=Decimal("0.000123"))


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


def test_the_route_is_named_and_sits_under_ai() -> None:
    """The draft page has a stable name and path."""
    assert reverse("web:ai_draft") == PAGE


def test_the_form_asks_for_the_text(client: Client, model: FakeTransport) -> None:
    """A GET shows one required textarea that posts with HTMX and works without it.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
    """
    signed_in(client)
    body = text(client.get(PAGE))
    assert "<textarea" in body
    assert 'name="text"' in body
    assert 'hx-post="/ai/draft/"' in body
    assert 'method="post"' in body
    assert "Describe the invoice" in body
    assert model.calls == []


def test_without_a_key_the_page_says_so_and_sends_nothing(
    client: Client, model: FakeTransport, settings: Any
) -> None:
    """With no key there is no form, and the invoice list hides the link.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
        settings: Pytest-django settings fixture.
    """
    signed_in(client)
    settings.OPENROUTER_API_KEY = ""
    for response in (client.get(PAGE), client.post(PAGE, {"text": TEXT})):
        body = text(response)
        assert response.status_code == 200
        assert NOT_SET_UP in body
        assert "<textarea" not in body
    assert model.calls == []
    assert "Draft with AI" not in text(client.get("/invoices/"))


def test_the_invoice_list_links_to_the_page_when_a_key_is_set(
    client: Client, model: FakeTransport
) -> None:
    """A writer sees the link; a viewer does not.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
    """
    signed_in(client)
    assert 'href="/ai/draft/"' in text(client.get("/invoices/"))
    viewer = Client()
    viewer_signed_in(viewer)
    assert "Draft with AI" not in text(viewer.get("/invoices/"))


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
    for response in (client.get(PAGE), client.post(PAGE, {"text": TEXT})):
        body = text(response)
        assert response.status_code == 200
        assert BUDGET in body
        assert "<textarea" not in body
    assert model.calls == []
    assert client.get("/invoices/").status_code == 200


def test_a_post_reviews_the_draft_with_the_matched_customer(
    client: Client, model: FakeTransport
) -> None:
    """The review shows the customer, the escaped lines and the points to check, as a fragment.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
    """
    tenant, _ = signed_in(client)
    make_customer(tenant, "Acme")
    model.responses.append(model_reply(review=("due date",)))
    response = client.post(PAGE, {"text": TEXT}, headers=HTMX)
    body = text(response)
    assert response.status_code == 200
    assert "<html" not in body
    assert "Acme" in body
    assert "License &lt;b&gt;March&lt;/b&gt;" in body
    assert "<b>March</b>" not in body
    assert "49.00 USD" in body
    assert "300.00 USD" in body
    assert "Check these before confirming" in body
    assert "due date" in body
    assert "No customer matched" not in body
    assert len(model.calls) == 1


def test_a_post_without_htmx_renders_the_whole_page(client: Client, model: FakeTransport) -> None:
    """The same review comes back inside the page shell.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
    """
    tenant, _ = signed_in(client)
    make_customer(tenant, "Acme")
    model.responses.append(model_reply())
    body = text(client.post(PAGE, {"text": TEXT}))
    assert "<html" in body
    assert "Setup" in body
    assert "Check these before confirming" not in body


def test_a_name_that_is_part_of_one_customer_matches_it(
    client: Client, model: FakeTransport
) -> None:
    """A single customer whose name contains the drafted one is the match, however it is cased.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
    """
    tenant, _ = signed_in(client)
    make_customer(tenant, "Acme Corporation")
    make_customer(tenant, "Globex")
    model.responses.append(model_reply(customer=" acme "))
    assert "No customer matched" not in text(client.post(PAGE, {"text": TEXT}))


def test_no_match_asks_the_user_to_pick_a_customer(client: Client, model: FakeTransport) -> None:
    """Without a match the review says that a customer must be picked.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
    """
    tenant, _ = signed_in(client)
    make_customer(tenant, "Globex")
    model.responses.append(model_reply())
    body = text(client.post(PAGE, {"text": TEXT}))
    assert "No customer matched" in body
    assert "pick one" in body


def test_the_draft_waits_in_the_session_for_its_tenant(
    client: Client, model: FakeTransport
) -> None:
    """A reviewed draft is kept for the active tenant and a newer one replaces it.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
    """
    tenant, _ = signed_in(client)
    model.responses.extend([model_reply("Acme"), model_reply("Globex")])
    client.post(PAGE, {"text": TEXT})
    client.post(PAGE, {"text": TEXT})
    pending = client.session["ai_draft"]
    assert pending["tenant_id"] == str(tenant.pk)
    assert pending["draft"]["customer_name"] == "Globex"


def test_a_failed_model_call_keeps_the_text_and_answers_422(
    client: Client, model: FakeTransport
) -> None:
    """Two invalid answers give a form error and a 422 that HTMX swaps.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
    """
    signed_in(client)
    model.responses.extend([usage_reply("nonsense"), usage_reply("still nonsense")])
    response = client.post(PAGE, {"text": TEXT}, headers=HTMX)
    body = text(response)
    assert response.status_code == 422
    assert FAILED in body
    assert TEXT in body
    assert "ai_draft" not in client.session


def test_a_provider_error_is_the_same_422(
    client: Client, model: FakeTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An LLMError from the transport is shown like an unusable answer.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
        monkeypatch: Pytest monkeypatch fixture.
    """
    signed_in(client)

    def broken(*args: Any) -> dict[str, Any]:
        raise LLMError("down")

    monkeypatch.setattr(
        "web.ai.OpenRouterClient", lambda principal: OpenRouterClient(principal, broken)
    )
    response = client.post(PAGE, {"text": TEXT})
    assert response.status_code == 422
    assert FAILED in text(response)


def test_text_over_the_limit_is_refused_without_a_request(
    client: Client, model: FakeTransport
) -> None:
    """More than 4000 characters answers 422 and never reaches the model.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
    """
    signed_in(client)
    assert client.post(PAGE, {"text": "x" * 4001}).status_code == 422
    assert client.post(PAGE, {"text": "  "}).status_code == 422
    assert model.calls == []


def test_a_viewer_gets_403_and_nothing_is_sent(client: Client, model: FakeTransport) -> None:
    """A member who cannot write invoices cannot reach the model.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
    """
    viewer_signed_in(client)
    model.responses.append(model_reply())
    assert client.get(PAGE).status_code == 403
    assert client.post(PAGE, {"text": TEXT}).status_code == 403
    assert model.calls == []


def test_the_usage_of_the_call_is_recorded_for_the_tenant(
    client: Client, model: FakeTransport
) -> None:
    """The view runs outside the request transaction, so the usage row is kept.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
    """
    tenant, _ = signed_in(client)
    model.responses.append(model_reply())
    client.post(PAGE, {"text": TEXT})
    with tenant_context(tenant.pk):
        row = LLMCall.objects.get()
    assert (row.tenant_id, row.cost_micros) == (tenant.pk, 123)


def test_anonymous_visitors_go_to_the_login(client: Client, model: FakeTransport) -> None:
    """The page needs a signed-in member.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
    """
    assert client.get(PAGE).status_code == 302
    assert model.calls == []
