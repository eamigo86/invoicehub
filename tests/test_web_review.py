"""The review queue pages of the tenant UI: list, proposal page, accept and reject."""

import itertools
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from django.core.exceptions import ValidationError
from django.test import Client
from django.urls import reverse

from billing.models import Customer, Invoice
from reconciliation.models import MatchProposal
from tenancy.context import tenant_context
from tenancy.models import Tenant
from tenancy.permissions import Permission, Principal
from tests.test_payments import issued_invoice
from tests.test_reconciliation_apply import propose
from tests.test_reconciliation_engine import make_tx
from tests.test_reconciliation_models import make_account
from tests.test_tenant_selection import text
from tests.test_web_bank_runs import make_run
from tests.test_web_customers import HTMX, viewer_signed_in
from tests.test_web_dashboard import signed_in

pytestmark = pytest.mark.django_db(transaction=True)

QUEUE = "/bank/review/"
TAGS = itertools.count()


def make_proposal(
    tenant: Tenant,
    *,
    cents: int = 1000,
    status: str = "suggested",
    state: str = MatchProposal.State.PENDING,
    payer: str = "Bolt Ltd",
    description: str = "Payment for the bolts",
    breakdown: dict[str, float] | None = None,
) -> MatchProposal:
    """Create a proposal that links one transaction to one issued invoice of a tenant.

    Args:
        tenant: Tenant that owns the rows.
        cents: Amount of the invoice and of the transaction.
        status: Engine status of the proposal.
        state: Review state of the proposal.
        payer: Payer of the transaction.
        description: Description of the transaction.
        breakdown: Score per signal, the engine default when omitted.

    Returns:
        The proposal.
    """
    Tenant.objects.filter(pk=tenant.pk).update(
        legal_name="Acme Inc.",
        address_line1="1 Main St",
        city="Austin",
        state="TX",
        postal_code="78701",
    )
    with tenant_context(tenant.pk):
        principal = Principal(tenant.pk, frozenset(Permission))
        customer = Customer.objects.create(name="Bolt")
        invoice = issued_invoice(principal, customer, cents)
        account = make_account(f"Chase {uuid.uuid4().hex[:6]}")
        tx = make_tx(account, cents, description, payer, format(next(TAGS) % 16, "x"))
        proposal = propose("1:1", [tx], [invoice], breakdown, status)
        MatchProposal.objects.filter(pk=proposal.pk).update(state=state)
    return proposal


def stored(tenant: Tenant, proposal: MatchProposal) -> MatchProposal:
    """Read a proposal again.

    Args:
        tenant: Tenant that owns it.
        proposal: Proposal to reload.

    Returns:
        The stored proposal.
    """
    with tenant_context(tenant.pk):
        row: MatchProposal = MatchProposal.objects.select_related("decided_by").get(pk=proposal.pk)
    return row


def test_the_urls_sit_under_bank_review() -> None:
    """The review routes have stable names and paths."""
    key = uuid.uuid4()
    assert reverse("web:review_queue") == QUEUE
    assert reverse("web:review_proposal", args=[key]) == f"{QUEUE}{key}/"
    assert reverse("web:review_accept", args=[key]) == f"{QUEUE}{key}/accept/"
    assert reverse("web:review_reject", args=[key]) == f"{QUEUE}{key}/reject/"


def test_anonymous_visitors_are_sent_to_the_login(client: Client) -> None:
    """The queue needs a signed-in user.

    Args:
        client: Django test client fixture.
    """
    response = client.get(QUEUE)
    assert response.status_code == 302
    assert response.headers["Location"] == f"/accounts/login/?next={QUEUE}"


def test_the_bank_pages_link_to_the_queue(client: Client) -> None:
    """The queue is one click from the bank, runs and run pages.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    run = make_run(tenant, "completed")
    for url in ("/bank/", "/bank/runs/", f"/bank/runs/{run.pk}/"):
        assert f'href="{QUEUE}"' in text(client.get(url)), url
    assert f'href="{QUEUE}" aria-current="page"' not in text(client.get("/bank/"))
    assert 'href="/bank/" aria-current="page"' in text(client.get(QUEUE))


def test_the_queue_says_so_when_nothing_waits(client: Client) -> None:
    """An empty queue is explained.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    make_proposal(tenant, state=MatchProposal.State.REJECTED)
    assert "Nothing is waiting for review" in text(client.get(QUEUE))


def test_the_queue_lists_pending_proposals_with_their_rows(client: Client) -> None:
    """Each pending proposal shows score, engine status, transaction and invoice.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    waiting = make_proposal(tenant, cents=123456, status="ambiguous")
    done = make_proposal(tenant, state=MatchProposal.State.APPLIED, payer="Done Payer")
    body = text(client.get(QUEUE))
    assert f'href="{QUEUE}{waiting.pk}/"' in body
    assert str(done.pk) not in body
    assert "0.90" in body
    assert "Ambiguous" in body
    assert "Bolt Ltd" in body
    assert "Payment for the bolts" in body
    assert "1,234.56 USD" in body
    assert "Done Payer" not in body
    with tenant_context(tenant.pk):
        reference = waiting.invoices.get().reference
    assert reference in body


def test_the_queue_filters_by_engine_status_and_htmx_gets_the_fragment(client: Client) -> None:
    """A status narrows the list; an unknown status is ignored; HTMX gets no page frame.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    suggested = make_proposal(tenant, status="suggested")
    ambiguous = make_proposal(tenant, status="ambiguous")
    page = text(client.get(f"{QUEUE}?status=ambiguous"))
    assert str(ambiguous.pk) in page and str(suggested.pk) not in page
    fragment = text(client.get(f"{QUEUE}?status=suggested", headers=HTMX))
    assert str(suggested.pk) in fragment and str(ambiguous.pk) not in fragment
    assert "<html" in page and "<html" not in fragment
    both = text(client.get(f"{QUEUE}?status=bogus"))
    assert str(suggested.pk) in both and str(ambiguous.pk) in both


def test_the_proposal_page_explains_the_score_in_labelled_parts(client: Client) -> None:
    """The breakdown is a list of labelled values, not JSON.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    proposal = make_proposal(tenant, breakdown={"reference": 0.5, "amount": 1.0})
    body = text(client.get(f"{QUEUE}{proposal.pk}/"))
    assert "Reference" in body and "0.50" in body
    assert "Amount" in body and "1.00" in body
    assert "{" not in body.split("<main")[1]
    assert "Bolt Ltd" in body and "Pending" in body
    assert "No decision yet" in body


def test_a_decision_shows_who_decided_and_when_in_the_tenant_timezone(client: Client) -> None:
    """The decider and the time, in the tenant timezone, are shown.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    proposal = make_proposal(tenant, state=MatchProposal.State.REJECTED)
    moment = datetime(2026, 1, 15, 23, 30, tzinfo=UTC)
    with tenant_context(tenant.pk):
        MatchProposal.objects.filter(pk=proposal.pk).update(decided_by=user, decided_at=moment)
    body = text(client.get(f"{QUEUE}{proposal.pk}/"))
    assert "Rejected" in body
    assert user.email in body
    assert "Jan 15, 2026 18:30 EST" in body
    with tenant_context(tenant.pk):
        MatchProposal.objects.filter(pk=proposal.pk).update(decided_by=None)
    assert "System" in text(client.get(f"{QUEUE}{proposal.pk}/"))


def test_an_unknown_proposal_id_is_a_404(client: Client) -> None:
    """An id that matches no proposal of the tenant is not found.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    assert client.get(f"{QUEUE}{uuid.uuid4()}/").status_code == 404
    assert client.post(f"{QUEUE}{uuid.uuid4()}/accept/").status_code == 404
    assert client.post(f"{QUEUE}{uuid.uuid4()}/reject/").status_code == 404


def test_the_actions_take_post_only(client: Client) -> None:
    """A GET to an action URL is a 405.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    proposal = make_proposal(tenant)
    assert client.get(f"{QUEUE}{proposal.pk}/accept/").status_code == 405
    assert client.get(f"{QUEUE}{proposal.pk}/reject/").status_code == 405


def test_accepting_pays_the_invoice_and_returns_to_the_proposal(client: Client) -> None:
    """The POST applies the proposal for the member and redirects to its page.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    proposal = make_proposal(tenant)
    response = client.post(f"{QUEUE}{proposal.pk}/accept/")
    assert response.status_code == 302
    assert response.headers["Location"] == f"{QUEUE}{proposal.pk}/"
    done = stored(tenant, proposal)
    assert done.state == MatchProposal.State.APPLIED
    assert done.decided_by_id == user.pk
    with tenant_context(tenant.pk):
        assert Invoice.objects.get().status == Invoice.Status.PAID
    assert "was accepted" in text(client.get(response.headers["Location"]))


def test_rejecting_records_the_decision_and_no_payment(client: Client) -> None:
    """The POST rejects the proposal and leaves the invoice open.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    proposal = make_proposal(tenant)
    response = client.post(f"{QUEUE}{proposal.pk}/reject/", follow=True)
    assert "was rejected" in text(response)
    done = stored(tenant, proposal)
    assert done.state == MatchProposal.State.REJECTED
    assert done.decided_by_id == user.pk
    with tenant_context(tenant.pk):
        assert Invoice.objects.get().status == Invoice.Status.ISSUED


@pytest.mark.parametrize("action", ["accept", "reject"])
def test_htmx_actions_answer_with_the_updated_queue(client: Client, action: str) -> None:
    """From the queue, the answer is the queue fragment without the decided proposal.

    Args:
        client: Django test client fixture.
        action: Action to post.
    """
    tenant, _ = signed_in(client)
    first = make_proposal(tenant, status="suggested")
    second = make_proposal(tenant, status="ambiguous")
    response = client.post(f"{QUEUE}{first.pk}/{action}/", {"status": "suggested"}, headers=HTMX)
    body = text(response)
    assert response.status_code == 200
    assert "<html" not in body
    assert str(first.pk) not in body
    assert str(second.pk) not in body  # the filter is kept
    assert f"was {action}ed" in body
    assert "Nothing is waiting for review" in body
    full = text(client.get(QUEUE))
    assert str(second.pk) in full


@pytest.mark.parametrize("action", ["accept", "reject"])
def test_a_decided_proposal_is_refused_with_a_message(client: Client, action: str) -> None:
    """Deciding twice is a message, never a 500, and nothing changes.

    Args:
        client: Django test client fixture.
        action: Action to post.
    """
    tenant, _ = signed_in(client)
    proposal = make_proposal(tenant, state=MatchProposal.State.REJECTED)
    response = client.post(f"{QUEUE}{proposal.pk}/{action}/", follow=True)
    assert response.status_code == 200
    assert "could not be" in text(response)
    assert "it cannot be" in text(response)
    assert stored(tenant, proposal).state == MatchProposal.State.REJECTED
    htmx = client.post(f"{QUEUE}{proposal.pk}/{action}/", headers=HTMX)
    assert htmx.status_code == 200
    assert "it cannot be" in text(htmx)


@pytest.mark.parametrize("action", ["accept", "reject"])
def test_a_service_validation_error_is_shown_as_a_message(
    client: Client, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """A currency mismatch or similar refusal is reported on the page.

    Args:
        client: Django test client fixture.
        monkeypatch: Pytest monkeypatch fixture.
        action: Action to post.
    """
    tenant, _ = signed_in(client)
    proposal = make_proposal(tenant)

    def refuse(*args: Any) -> None:
        raise ValidationError("The currencies differ.")

    monkeypatch.setattr("web.review.accept_proposal", refuse)
    monkeypatch.setattr("web.review.reject_proposal", refuse)
    response = client.post(f"{QUEUE}{proposal.pk}/{action}/", follow=True)
    assert "The currencies differ." in text(response)
    assert stored(tenant, proposal).state == MatchProposal.State.PENDING


@pytest.mark.parametrize("action", ["accept", "reject"])
def test_a_proposal_that_vanishes_during_the_action_is_a_404(
    client: Client, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """When the locked read inside the service finds nothing, the answer is a 404.

    Args:
        client: Django test client fixture.
        monkeypatch: Pytest monkeypatch fixture.
        action: Action to post.
    """
    tenant, _ = signed_in(client)
    proposal = make_proposal(tenant)

    def gone(*args: Any) -> None:
        raise MatchProposal.DoesNotExist

    monkeypatch.setattr("web.review.accept_proposal", gone)
    monkeypatch.setattr("web.review.reject_proposal", gone)
    assert client.post(f"{QUEUE}{proposal.pk}/{action}/").status_code == 404


def test_a_viewer_reads_the_queue_and_sees_no_controls(client: Client) -> None:
    """A read-only member sees the queue and the page without buttons; actions are a 403.

    Args:
        client: Django test client fixture.
    """
    tenant = viewer_signed_in(client)
    proposal = make_proposal(tenant)
    for url in (QUEUE, f"{QUEUE}{proposal.pk}/"):
        response = client.get(url)
        assert response.status_code == 200, url
        assert "/accept/" not in text(response), url
        assert "/reject/" not in text(response), url
    for action in ("accept", "reject"):
        assert client.post(f"{QUEUE}{proposal.pk}/{action}/").status_code == 403
        assert client.post(f"{QUEUE}{proposal.pk}/{action}/", headers=HTMX).status_code == 403
    assert stored(tenant, proposal).state == MatchProposal.State.PENDING


def test_the_owner_sees_the_controls_of_a_pending_proposal_only(client: Client) -> None:
    """Accept and reject appear on pending proposals, on the queue and the page.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    waiting = make_proposal(tenant)
    done = make_proposal(tenant, state=MatchProposal.State.REJECTED)
    queue = text(client.get(QUEUE))
    assert f"{QUEUE}{waiting.pk}/accept/" in queue
    assert f"{QUEUE}{waiting.pk}/reject/" in queue
    assert f"{QUEUE}{done.pk}/accept/" not in text(client.get(f"{QUEUE}{done.pk}/"))
    assert f"{QUEUE}{waiting.pk}/accept/" in text(client.get(f"{QUEUE}{waiting.pk}/"))
