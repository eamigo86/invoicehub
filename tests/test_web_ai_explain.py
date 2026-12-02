"""Explaining an ambiguous match in the tenant UI: the button, the notices and the explanation."""

import json
import uuid
from typing import Any

import pytest
from django.test import Client
from django.urls import reverse

from assistant.llm import BudgetExceeded, LLMError, OpenRouterClient
from billing.models import AuditEvent
from reconciliation.models import MatchProposal
from tenancy.context import tenant_context
from tenancy.models import Tenant
from tests.test_assistant_llm import FakeTransport, usage_reply
from tests.test_tenant_selection import text
from tests.test_web_customers import HTMX, viewer_signed_in
from tests.test_web_dashboard import signed_in
from tests.test_web_review import QUEUE, make_proposal
from web.ai import EXPLAIN_BUDGET_SPENT, EXPLAIN_FAILED, EXPLAIN_NOT_SET_UP

pytestmark = pytest.mark.django_db(transaction=True)

BUTTON = "Explain with AI"
TEXT = "The reference and the amount agree, but the payer name is weak."


def explain_url(proposal: MatchProposal) -> str:
    """Build the URL that explains a proposal.

    Args:
        proposal: Proposal to explain.

    Returns:
        The URL path.
    """
    return f"{QUEUE}{proposal.pk}/explain/"


def text_of(message: str) -> str:
    """Escape a message the way the template does, for a comparison with a page.

    Args:
        message: Plain message.

    Returns:
        The message with the apostrophe escaped.
    """
    return message.replace("'", "&#x27;")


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


def answer(explanation: str = TEXT) -> dict[str, Any]:
    """Build the answer of the model for an explanation.

    Args:
        explanation: Text the model writes.

    Returns:
        The response a transport gives back.
    """
    return usage_reply(json.dumps({"text": explanation}), cost="0.000123")


def events(tenant: Tenant) -> list[AuditEvent]:
    """List the explanation audit events of a tenant.

    Args:
        tenant: Tenant to read.

    Returns:
        The events.
    """
    with tenant_context(tenant.pk):
        return list(AuditEvent.objects.filter(action="reconciliation.proposal_explained"))


def test_the_route_is_named() -> None:
    """The explain route sits under the proposal."""
    key = uuid.uuid4()
    assert reverse("web:ai_explain_match", args=[key]) == f"{QUEUE}{key}/explain/"


def test_get_is_not_allowed(client: Client) -> None:
    """Explaining calls a model, so only a POST can start it.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    proposal = make_proposal(tenant, status="ambiguous")
    assert client.get(explain_url(proposal)).status_code == 405


def test_anonymous_visitors_are_sent_to_the_login(client: Client) -> None:
    """The route needs a signed-in user.

    Args:
        client: Django test client fixture.
    """
    url = f"{QUEUE}{uuid.uuid4()}/explain/"
    response = client.post(url)
    assert response.status_code == 302
    assert response.headers["Location"] == f"/accounts/login/?next={url}"


def test_an_ambiguous_proposal_page_offers_the_button(client: Client, model: FakeTransport) -> None:
    """The button posts to the explain route; nothing calls the model on a GET.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
    """
    tenant, _ = signed_in(client)
    proposal = make_proposal(tenant, status="ambiguous")
    body = text(client.get(f"{QUEUE}{proposal.pk}/"))
    assert "Why is this match ambiguous?" in body
    assert BUTTON in body
    assert f'action="{explain_url(proposal)}"' in body
    assert f'hx-post="{explain_url(proposal)}"' in body
    assert model.calls == []


def test_a_suggested_proposal_page_has_no_button(client: Client, model: FakeTransport) -> None:
    """Only an ambiguous match can be explained.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
    """
    tenant, _ = signed_in(client)
    proposal = make_proposal(tenant, status="suggested")
    body = text(client.get(f"{QUEUE}{proposal.pk}/"))
    assert BUTTON not in body
    assert "ai-explanation" not in body


def test_the_queue_links_ambiguous_rows_only(client: Client, model: FakeTransport) -> None:
    """Ask AI why points at the explanation of the ambiguous proposal.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
    """
    tenant, _ = signed_in(client)
    ambiguous = make_proposal(tenant, status="ambiguous")
    make_proposal(tenant, status="suggested")
    body = text(client.get(QUEUE))
    assert body.count("Ask AI why") == 1
    assert f'href="{QUEUE}{ambiguous.pk}/#ai-explanation"' in body


def test_without_a_key_the_page_says_so_instead_of_the_button(
    client: Client, model: FakeTransport, settings: Any
) -> None:
    """With no key the proposal page shows the notice and no button.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
        settings: Pytest-django settings fixture.
    """
    tenant, _ = signed_in(client)
    proposal = make_proposal(tenant, status="ambiguous")
    settings.OPENROUTER_API_KEY = ""
    body = text(client.get(f"{QUEUE}{proposal.pk}/"))
    assert text_of(EXPLAIN_NOT_SET_UP) in body
    assert BUTTON not in body


def test_a_spent_budget_replaces_the_button(
    client: Client, model: FakeTransport, settings: Any
) -> None:
    """A spent monthly budget shows the notice on the proposal page.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
        settings: Pytest-django settings fixture.
    """
    tenant, _ = signed_in(client)
    proposal = make_proposal(tenant, status="ambiguous")
    settings.LLM_TENANT_MONTHLY_BUDGET_MICROS = 0
    body = text(client.get(f"{QUEUE}{proposal.pk}/"))
    assert text_of(EXPLAIN_BUDGET_SPENT) in body
    assert BUTTON not in body


def test_an_htmx_post_returns_the_escaped_explanation_and_audits_it(
    client: Client, model: FakeTransport
) -> None:
    """The fragment shows the text escaped; one audit event names the assistant and the user.

    The test runs with no transaction open, as the view does, so a read that Row-Level Security
    hides outside a transaction fails here.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
    """
    tenant, user = signed_in(client)
    proposal = make_proposal(tenant, status="ambiguous")
    model.responses.append(answer("Check <b>INV-1</b> first."))
    response = client.post(explain_url(proposal), headers=HTMX)
    body = text(response)
    assert response.status_code == 200
    assert "Check &lt;b&gt;INV-1&lt;/b&gt; first." in body
    assert "<b>INV-1</b>" not in body
    assert "<html" not in body
    assert "Nothing was applied" in body
    assert BUTTON not in body
    [event] = events(tenant)
    assert (event.actor_kind, event.actor_user_id) == (AuditEvent.ActorKind.AI, user.pk)
    assert len(model.calls) == 1


def test_a_plain_post_renders_the_page_with_the_way_back(
    client: Client, model: FakeTransport
) -> None:
    """Without HTMX the whole page comes back, with a link to the proposal.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
    """
    tenant, _ = signed_in(client)
    proposal = make_proposal(tenant, status="ambiguous")
    model.responses.append(answer())
    body = text(client.post(explain_url(proposal)))
    assert "<html" in body
    assert TEXT in body
    assert f'href="{QUEUE}{proposal.pk}/"' in body


@pytest.mark.parametrize("key", ["", "set"])
def test_the_post_shows_a_notice_and_never_calls_the_model(
    client: Client, model: FakeTransport, settings: Any, key: str
) -> None:
    """With no key or a spent budget, a post shows the notice and calls no model.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
        settings: Pytest-django settings fixture.
        key: Empty for no key; anything else spends the budget instead.
    """
    tenant, _ = signed_in(client)
    proposal = make_proposal(tenant, status="ambiguous")
    if key:
        settings.LLM_TENANT_MONTHLY_BUDGET_MICROS = 0
    else:
        settings.OPENROUTER_API_KEY = ""
    response = client.post(explain_url(proposal), headers=HTMX)
    assert response.status_code == 200
    assert text_of(EXPLAIN_BUDGET_SPENT if key else EXPLAIN_NOT_SET_UP) in text(response)
    assert BUTTON not in text(response)
    assert model.calls == []
    assert events(tenant) == []


def test_a_budget_spent_during_the_call_shows_the_notice(
    client: Client, model: FakeTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A BudgetExceeded from the client is the same notice.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
        monkeypatch: Pytest monkeypatch fixture.
    """
    tenant, _ = signed_in(client)
    proposal = make_proposal(tenant, status="ambiguous")

    def spent(*args: Any) -> None:
        raise BudgetExceeded("spent")

    monkeypatch.setattr("web.ai.explain_ambiguous_match", spent)
    response = client.post(explain_url(proposal), headers=HTMX)
    assert response.status_code == 200
    assert text_of(EXPLAIN_BUDGET_SPENT) in text(response)
    assert events(tenant) == []


def test_a_failing_model_shows_the_error_and_the_button_again(
    client: Client, model: FakeTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An LLMError gives a 422 with a retry message, the button and no audit event.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
        monkeypatch: Pytest monkeypatch fixture.
    """
    tenant, _ = signed_in(client)
    proposal = make_proposal(tenant, status="ambiguous")

    def broken(*args: Any) -> None:
        raise LLMError("down")

    monkeypatch.setattr("web.ai.explain_ambiguous_match", broken)
    response = client.post(explain_url(proposal), headers=HTMX)
    body = text(response)
    assert response.status_code == 422
    assert 'role="alert"' in body
    assert EXPLAIN_FAILED in body
    assert BUTTON in body
    assert events(tenant) == []


def test_a_suggested_proposal_gets_a_422_and_no_model_call(
    client: Client, model: FakeTransport
) -> None:
    """Only an ambiguous match can be explained; a post for another one is refused.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
    """
    tenant, _ = signed_in(client)
    proposal = make_proposal(tenant, status="suggested")
    response = client.post(explain_url(proposal), headers=HTMX)
    assert response.status_code == 422
    assert "Only an ambiguous match can be explained." in text(response)
    assert model.calls == []
    assert events(tenant) == []


def test_a_viewer_can_explain(client: Client, model: FakeTransport) -> None:
    """Explaining is read-only, so invoices:read is enough.

    Args:
        client: Django test client fixture.
        model: Transport behind the model client.
    """
    tenant = viewer_signed_in(client)
    proposal = make_proposal(tenant, status="ambiguous")
    model.responses.append(answer())
    response = client.post(explain_url(proposal), headers=HTMX)
    assert response.status_code == 200
    assert TEXT in text(response)
