"""Reassigning and undoing proposals in the review queue of the tenant UI."""

import uuid
from typing import Any

import pytest
from django.test import Client
from django.urls import reverse

from billing.models import Customer, Invoice
from billing.services import InvalidTransition
from reconciliation.models import MatchProposal
from reconciliation.services import accept_proposal
from tenancy.context import tenant_context
from tenancy.models import Tenant
from tenancy.permissions import Permission, Principal
from tests.test_payments import issued_invoice
from tests.test_tenant_selection import text
from tests.test_web_customers import HTMX, viewer_signed_in
from tests.test_web_dashboard import signed_in
from tests.test_web_review import QUEUE, make_proposal, stored

pytestmark = pytest.mark.django_db(transaction=True)


def make_invoice(tenant: Tenant, cents: int = 1000) -> Invoice:
    """Issue one more invoice in a tenant.

    Args:
        tenant: Tenant that owns the invoice.
        cents: Amount of the invoice.

    Returns:
        The issued invoice.
    """
    with tenant_context(tenant.pk):
        principal = Principal(tenant.pk, frozenset(Permission))
        return issued_invoice(principal, Customer.objects.create(name="Other Client"), cents)


def decide(tenant: Tenant, user: Any, proposal: MatchProposal) -> None:
    """Accept a proposal through the service, as the member would.

    Args:
        tenant: Tenant that owns the proposal.
        user: User who accepts.
        proposal: Proposal to accept.
    """
    with tenant_context(tenant.pk):
        accept_proposal(Principal(tenant.pk, frozenset(Permission), user_id=user.pk), proposal)


def status_of(tenant: Tenant, invoice: Invoice) -> str:
    """Read the stored status of an invoice.

    Args:
        tenant: Tenant that owns the invoice.
        invoice: Invoice to reload.

    Returns:
        Its status.
    """
    with tenant_context(tenant.pk):
        return str(Invoice.objects.get(pk=invoice.pk).status)


def test_the_urls_sit_under_the_proposal() -> None:
    """The reassign and undo routes have stable names and paths."""
    key = uuid.uuid4()
    assert reverse("web:review_reassign", args=[key]) == f"{QUEUE}{key}/reassign/"
    assert reverse("web:review_undo", args=[key]) == f"{QUEUE}{key}/undo/"


def test_a_pending_proposal_offers_reassign_and_a_decided_one_offers_undo(
    client: Client,
) -> None:
    """The controls follow the state: reassign while pending, undo once applied or reassigned.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    pending = make_proposal(tenant)
    applied = make_proposal(tenant)
    decide(tenant, user, applied)
    rejected = make_proposal(tenant, state=MatchProposal.State.REJECTED)
    page = text(client.get(f"{QUEUE}{pending.pk}/"))
    assert f"{QUEUE}{pending.pk}/reassign/" in page
    assert "/undo/" not in page
    assert f"{QUEUE}{pending.pk}/reassign/" in text(client.get(QUEUE))
    done = text(client.get(f"{QUEUE}{applied.pk}/"))
    assert f"{QUEUE}{applied.pk}/undo/" in done
    assert "/reassign/" not in done
    other = text(client.get(f"{QUEUE}{rejected.pk}/"))
    assert "/undo/" not in other and "/reassign/" not in other


def test_the_reassign_page_offers_only_open_invoices_of_the_tenant(client: Client) -> None:
    """Paid invoices and invoices of another tenant are not choices.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    pending = make_proposal(tenant, cents=1000)
    paid = make_proposal(tenant, cents=2000)
    decide(tenant, user, paid)
    open_one = make_invoice(tenant, 3000)
    with tenant_context(tenant.pk):
        paid_invoice = paid.invoices.get()
    body = text(client.get(f"{QUEUE}{pending.pk}/reassign/"))
    assert str(open_one.pk) in body
    assert f"{open_one.reference} - Other Client - 30.00 USD due" in body
    assert str(paid_invoice.pk) not in body
    assert f'action="{QUEUE}{pending.pk}/reassign/"' in body


def test_reassigning_pays_the_chosen_invoice_and_returns_to_the_proposal(
    client: Client,
) -> None:
    """The POST pays the other invoice with the proposal's transaction.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    proposal = make_proposal(tenant, cents=1000)
    other = make_invoice(tenant, 1000)
    url = f"{QUEUE}{proposal.pk}/reassign/"
    response = client.post(url, {"invoices": [str(other.pk)]})
    assert response.status_code == 302
    assert response.headers["Location"] == f"{QUEUE}{proposal.pk}/"
    done = stored(tenant, proposal)
    assert done.state == MatchProposal.State.REASSIGNED
    assert done.decided_by_id == user.pk
    assert status_of(tenant, other) == Invoice.Status.PAID
    assert "was reassigned" in text(client.get(response.headers["Location"]))


def test_a_decided_proposal_cannot_be_reassigned(client: Client) -> None:
    """Page and POST send a decided proposal back with a message.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    proposal = make_proposal(tenant, state=MatchProposal.State.REJECTED)
    other = make_invoice(tenant)
    url = f"{QUEUE}{proposal.pk}/reassign/"
    for response in (
        client.get(url, follow=True),
        client.post(url, {"invoices": [str(other.pk)]}, follow=True),
    ):
        assert "Only a pending proposal can be reassigned." in text(response)
    assert stored(tenant, proposal).state == MatchProposal.State.REJECTED
    assert status_of(tenant, other) == Invoice.Status.ISSUED


@pytest.mark.parametrize(
    "data", [{}, {"invoices": [str(uuid.uuid4())]}, {"invoices": ["not-a-key"]}]
)
def test_an_empty_or_unknown_choice_is_a_form_error(client: Client, data: dict[str, Any]) -> None:
    """Nothing chosen, or an id that is not a choice, is a 422 with the reason.

    Args:
        client: Django test client fixture.
        data: Posted data.
    """
    tenant, _ = signed_in(client)
    proposal = make_proposal(tenant)
    response = client.post(f"{QUEUE}{proposal.pk}/reassign/", data)
    assert response.status_code == 422
    assert 'role="alert"' in text(response)
    assert stored(tenant, proposal).state == MatchProposal.State.PENDING


def test_a_service_refusal_is_shown_on_the_form(client: Client) -> None:
    """An invoice held by another pending proposal is refused with the service's words.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    proposal = make_proposal(tenant)
    holder = make_proposal(tenant)
    with tenant_context(tenant.pk):
        held = holder.invoices.get()
    response = client.post(f"{QUEUE}{proposal.pk}/reassign/", {"invoices": [str(held.pk)]})
    assert response.status_code == 422
    assert "An invoice is already held by another pending proposal." in text(response)
    assert stored(tenant, proposal).state == MatchProposal.State.PENDING


def test_races_during_a_reassign_are_answered_without_a_500(
    client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A proposal decided meanwhile, an invoice or a proposal that vanished.

    Args:
        client: Django test client fixture.
        monkeypatch: Pytest monkeypatch fixture.
    """
    tenant, _ = signed_in(client)
    proposal = make_proposal(tenant)
    other = make_invoice(tenant)
    url = f"{QUEUE}{proposal.pk}/reassign/"
    data = {"invoices": [str(other.pk)]}

    def raiser(error: Exception) -> Any:
        def fail(*args: Any) -> None:
            raise error

        return fail

    monkeypatch.setattr("web.review.reassign_proposal", raiser(InvalidTransition("it moved")))
    response = client.post(url, data, follow=True)
    assert "The proposal could not be reassigned: it moved." in text(response)
    monkeypatch.setattr("web.review.reassign_proposal", raiser(Invoice.DoesNotExist("gone")))
    response = client.post(url, data)
    assert response.status_code == 422
    assert "An invoice was not found." in text(response)
    monkeypatch.setattr("web.review.reassign_proposal", raiser(MatchProposal.DoesNotExist()))
    assert client.post(url, data).status_code == 404


def test_a_viewer_cannot_reach_the_reassign_page(client: Client) -> None:
    """Both the form and the POST are a 403 for a read-only member.

    Args:
        client: Django test client fixture.
    """
    tenant = viewer_signed_in(client)
    proposal = make_proposal(tenant)
    other = make_invoice(tenant)
    url = f"{QUEUE}{proposal.pk}/reassign/"
    assert client.get(url).status_code == 403
    assert client.post(url, {"invoices": [str(other.pk)]}).status_code == 403
    assert client.post(f"{QUEUE}{proposal.pk}/undo/").status_code == 403
    assert client.post(f"{QUEUE}{proposal.pk}/undo/", headers=HTMX).status_code == 403
    assert stored(tenant, proposal).state == MatchProposal.State.PENDING


def test_an_unknown_proposal_is_a_404_for_reassign_and_undo(client: Client) -> None:
    """An id that matches no proposal of the tenant is not found.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    missing = uuid.uuid4()
    assert client.get(f"{QUEUE}{missing}/reassign/").status_code == 404
    assert client.post(f"{QUEUE}{missing}/reassign/").status_code == 404
    assert client.post(f"{QUEUE}{missing}/undo/").status_code == 404


def test_undo_takes_post_only(client: Client) -> None:
    """A GET to the undo URL is a 405.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    proposal = make_proposal(tenant)
    assert client.get(f"{QUEUE}{proposal.pk}/undo/").status_code == 405


def test_undoing_an_applied_proposal_reopens_the_invoice(client: Client) -> None:
    """The POST reverses the payment and shows who undid it.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    proposal = make_proposal(tenant)
    decide(tenant, user, proposal)
    with tenant_context(tenant.pk):
        invoice = proposal.invoices.get()
    assert status_of(tenant, invoice) == Invoice.Status.PAID
    response = client.post(f"{QUEUE}{proposal.pk}/undo/", follow=True)
    assert "was undone" in text(response)
    assert stored(tenant, proposal).state == MatchProposal.State.UNDONE
    assert status_of(tenant, invoice) == Invoice.Status.ISSUED
    assert "Undone" in text(client.get(f"{QUEUE}{proposal.pk}/"))


def test_a_reassigned_proposal_can_be_undone(client: Client) -> None:
    """Undo also reverses a reassignment.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    proposal = make_proposal(tenant)
    other = make_invoice(tenant)
    client.post(f"{QUEUE}{proposal.pk}/reassign/", {"invoices": [str(other.pk)]})
    assert status_of(tenant, other) == Invoice.Status.PAID
    client.post(f"{QUEUE}{proposal.pk}/undo/")
    assert stored(tenant, proposal).state == MatchProposal.State.UNDONE
    assert status_of(tenant, other) == Invoice.Status.ISSUED


def test_undoing_a_pending_proposal_is_refused_with_a_message(client: Client) -> None:
    """Only applied or reassigned proposals can be undone.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    proposal = make_proposal(tenant)
    response = client.post(f"{QUEUE}{proposal.pk}/undo/", follow=True)
    assert "The proposal could not be undone" in text(response)
    assert stored(tenant, proposal).state == MatchProposal.State.PENDING
