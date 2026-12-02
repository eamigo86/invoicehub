"""Suggesting a product and tax rates while typing an invoice line, and applying the suggestion."""

import json
import re
from typing import Any

import pytest
from django.test import Client
from django.urls import reverse

from assistant.llm import LLMError, OpenRouterClient
from assistant.models import LLMCall
from billing.models import AuditEvent, Customer, Invoice, Product, TaxRate
from tenancy.context import tenant_context
from tenancy.models import Tenant
from tests.test_assistant_llm import FakeTransport, usage_reply
from tests.test_tenant_selection import text
from tests.test_web_ai_reminders import viewer_of
from tests.test_web_customers import make_customer
from tests.test_web_dashboard import signed_in
from tests.test_web_invoice_editor import ADD, NEW, line, make_product, make_rate, payload
from tests.test_web_invoices import HTMX, draft
from web.ai import SUGGEST_BUDGET_SPENT

pytestmark = pytest.mark.django_db(transaction=True)

SUGGEST = "/invoices/lines/{}/suggest/"
FIELD = "line-0-description"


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


def answer(product: Product | None, *rates: TaxRate) -> dict[str, Any]:
    """Build the answer of the model for a suggestion.

    Args:
        product: Product the model picks, or None.
        *rates: Tax rates the model picks.

    Returns:
        The response a transport gives back.
    """
    body = {"product_id": product.pk if product else None, "tax_rate_ids": [r.pk for r in rates]}
    return usage_reply(json.dumps(body))


def usage_rows(tenant: Tenant) -> int:
    """Count the model calls recorded for a tenant.

    Args:
        tenant: Tenant to read.

    Returns:
        The number of LLMCall rows.
    """
    with tenant_context(tenant.pk):
        return LLMCall.objects.count()


def audit_rows(tenant: Tenant) -> int:
    """Count the audit events of a tenant.

    Args:
        tenant: Tenant to read.

    Returns:
        The number of events.
    """
    with tenant_context(tenant.pk):
        return AuditEvent.objects.count()


def invoice_rows(tenant: Tenant) -> int:
    """Count the invoices of a tenant.

    Args:
        tenant: Tenant to read.

    Returns:
        The number of invoices.
    """
    with tenant_context(tenant.pk):
        return Invoice.objects.count()


def selected(body: str, product: Product, rate: TaxRate) -> tuple[bool, bool]:
    """Tell whether the first row shows a product selected and a rate checked.

    Args:
        body: Page or fragment of the editor.
        product: Product to look for.
        rate: Tax rate to look for.

    Returns:
        Whether the product is selected and whether the rate is checked.
    """
    select = re.search(r'<select name="line-0-product".*?</select>', body, re.DOTALL)
    option = rf'<option value="{product.pk}"[^>]*selected'
    chosen = select is not None and re.search(option, select.group()) is not None
    ticked = re.search(rf'name="line-0-tax_rates" value="{rate.pk}"[^>]*checked', body) is not None
    return chosen, ticked


def test_the_route_is_named() -> None:
    """The suggestion route has a stable name and path."""
    assert reverse("web:invoice_line_suggest", args=[3]) == SUGGEST.format(3)


def test_every_row_carries_its_own_suggest_trigger_and_slot(client: Client) -> None:
    """The new form, the edit form and an added row post to the URL of their own row.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    saved = draft(tenant, user.pk, make_customer(tenant))
    pages = [
        (client.get(NEW).content.decode(), 0),
        (client.get(f"/invoices/{saved.pk}/edit/").content.decode(), 0),
        (client.post(ADD, {"row": ["0", "1"]}, headers=HTMX).content.decode(), 2),
    ]
    for body, index in pages:
        assert f'hx-post="{SUGGEST.format(index)}"' in body
        assert f'id="line-{index}-suggestion"' in body
        assert 'aria-live="polite"' in body
        assert 'hx-trigger="input changed delay:800ms"' in body
        assert f'hx-target="#line-{index}-suggestion"' in body


def test_a_suggestion_names_the_product_and_rates_and_offers_apply(
    client: Client, model: FakeTransport
) -> None:
    """The fragment shows the names and an Apply button; one usage row and no audit event.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
    """
    tenant, _ = signed_in(client)
    product, rate = make_product(tenant, "Gadget"), make_rate(tenant, "Sales tax", 825)
    model.responses.append(answer(product, rate))
    before = audit_rows(tenant)
    response = client.post(SUGGEST.format(0), {FIELD: "two gadgets"}, headers=HTMX)
    body = text(response)
    assert response.status_code == 200
    assert "Gadget" in body and "Sales tax" in body and "8.25%" in body
    assert f'name="apply_suggestion" value="0:{product.pk}:{rate.pk}"' in body
    assert "Apply suggestion" in body
    assert len(model.calls) == 1
    assert usage_rows(tenant) == 1
    assert audit_rows(tenant) == before


def test_no_key_gives_an_empty_answer_and_no_call(
    client: Client, model: FakeTransport, settings: Any
) -> None:
    """Without a key nothing is asked.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
        settings: Pytest-django settings fixture.
    """
    tenant, _ = signed_in(client)
    make_product(tenant)
    settings.OPENROUTER_API_KEY = ""
    response = client.post(SUGGEST.format(0), {FIELD: "two gadgets"}, headers=HTMX)
    assert response.status_code == 200
    assert response.content == b""
    assert model.calls == []


def test_a_spent_budget_gives_the_notice_and_no_call(
    client: Client, model: FakeTransport, settings: Any
) -> None:
    """With the budget spent the fragment says so and nothing is asked.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
        settings: Pytest-django settings fixture.
    """
    tenant, _ = signed_in(client)
    make_product(tenant)
    settings.LLM_TENANT_MONTHLY_BUDGET_MICROS = 0
    response = client.post(SUGGEST.format(0), {FIELD: "two gadgets"}, headers=HTMX)
    assert response.status_code == 200
    assert SUGGEST_BUDGET_SPENT.replace("'", "&#x27;") in text(response)
    assert model.calls == []


def test_a_failing_transport_gives_an_empty_answer_and_the_editor_still_saves(
    client: Client, model: FakeTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A model error is silent; saving the draft afterwards works as always.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
        monkeypatch: Pytest monkeypatch fixture.
    """

    def down(url: str, headers: dict[str, str], payload: dict[str, Any]) -> dict[str, Any]:
        raise LLMError("down")

    monkeypatch.setattr(
        "web.ai.OpenRouterClient", lambda principal: OpenRouterClient(principal, down)
    )
    tenant, _ = signed_in(client)
    make_product(tenant)
    customer = make_customer(tenant)
    response = client.post(SUGGEST.format(0), {FIELD: "two gadgets"}, headers=HTMX)
    assert response.status_code == 200
    assert response.content == b""
    saved = client.post(
        NEW, payload(customer, line(0, description="Work", quantity="1", price="5"))
    )
    assert saved.status_code == 302
    assert invoice_rows(tenant) == 1


@pytest.mark.parametrize("typed", ["", "ab", "x" * 501])
def test_text_that_is_too_short_or_too_long_is_not_asked(
    client: Client, model: FakeTransport, typed: str
) -> None:
    """Short text and text over the form limit give an empty answer without a call.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
        typed: Text of the description.
    """
    tenant, _ = signed_in(client)
    make_product(tenant)
    response = client.post(SUGGEST.format(0), {FIELD: typed}, headers=HTMX)
    assert response.status_code == 200
    assert response.content == b""
    assert model.calls == []


def test_a_viewer_gets_403_and_no_call(client: Client, model: FakeTransport) -> None:
    """A read-only member cannot ask for suggestions.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
    """
    tenant, _ = signed_in(client)
    viewer = viewer_of(tenant)
    assert viewer.post(SUGGEST.format(0), {FIELD: "two gadgets"}, headers=HTMX).status_code == 403
    assert model.calls == []


def apply_post(client: Client, value: str, customer: Customer, htmx: bool, url: str = NEW) -> Any:
    """Post the editor with an Apply button pressed on an empty first row.

    Args:
        client: Signed-in client.
        customer: Customer of the form.
        value: Value of the apply_suggestion button.
        htmx: Whether to send the HTMX header.
        url: Editor URL to post to.

    Returns:
        The response.
    """
    data = payload(customer, line(0, description="two gadgets", quantity="1", price="5"))
    data["apply_suggestion"] = value
    return client.post(url, data, headers=HTMX if htmx else {})


@pytest.mark.parametrize("htmx", [True, False])
def test_apply_selects_the_product_and_rate_and_saves_nothing(client: Client, htmx: bool) -> None:
    """Applying re-renders the editor with the choices made; nothing is created.

    Args:
        client: Django test client fixture.
        htmx: Whether the post comes from HTMX.
    """
    tenant, _ = signed_in(client)
    product, rate = make_product(tenant), make_rate(tenant)
    customer = make_customer(tenant)
    before = audit_rows(tenant)
    response = apply_post(client, f"0:{product.pk}:{rate.pk}", customer, htmx)
    assert response.status_code == 200
    assert selected(text(response), product, rate) == (True, True)
    assert invoice_rows(tenant) == 0
    assert audit_rows(tenant) == before


def test_apply_on_an_existing_draft_leaves_the_stored_lines(client: Client) -> None:
    """The edit page re-renders with the choices while the stored draft is unchanged.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    product, rate = make_product(tenant), make_rate(tenant)
    customer = make_customer(tenant)
    saved = draft(tenant, user.pk, customer)
    with tenant_context(tenant.pk):
        stored = [(x.description, x.product_id, x.taxes.count()) for x in saved.lines.all()]
    response = apply_post(
        client, f"0:{product.pk}:{rate.pk}", customer, True, f"/invoices/{saved.pk}/edit/"
    )
    assert selected(text(response), product, rate) == (True, True)
    with tenant_context(tenant.pk):
        after = [(x.description, x.product_id, x.taxes.count()) for x in saved.lines.all()]
    assert after == stored


@pytest.mark.parametrize(
    "value", ["", "garbage", "0:x:y", "0:1", "a:1:2", "0::", f"0:{10**20}:{10**20}"]
)
def test_a_malformed_apply_changes_nothing(client: Client, value: str) -> None:
    """A malformed value re-renders the form as posted.

    Args:
        client: Django test client fixture.
        value: Value of the apply_suggestion button.
    """
    tenant, _ = signed_in(client)
    product, rate = make_product(tenant), make_rate(tenant)
    customer = make_customer(tenant)
    response = apply_post(client, value, customer, True)
    assert response.status_code == 200
    assert selected(text(response), product, rate) == (False, False)


def test_apply_ignores_ids_of_another_tenant(client: Client) -> None:
    """Ids that belong to another tenant select nothing.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    other = Tenant.objects.create(name="Other")
    foreign_product, foreign_rate = make_product(other, "Foreign"), make_rate(other, "Foreign tax")
    customer = make_customer(tenant)
    response = apply_post(client, f"0:{foreign_product.pk}:{foreign_rate.pk}", customer, True)
    body = text(response)
    assert selected(body, foreign_product, foreign_rate) == (False, False)
    assert "Foreign" not in body
