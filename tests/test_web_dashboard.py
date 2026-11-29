"""The tenant dashboard and the base layout it renders in."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from billing.models import Customer
from reconciliation.models import ReconciliationRun
from tenancy.context import tenant_context
from tenancy.models import Membership, Tenant
from tenancy.permissions import Permission, Principal
from tests.test_payments import issued_invoice
from tests.test_reconciliation_apply import due_invoice
from tests.test_tenant_selection import PASSWORD, join, make_user, text

pytestmark = pytest.mark.django_db(transaction=True)

PAGE = "/"


def owner_principal(tenant: Tenant, user_id: int) -> Principal:
    """Build a principal holding every permission, for writing the fixtures of a tenant.

    Args:
        tenant: Tenant the principal acts in.
        user_id: Primary key of the user behind it.

    Returns:
        The principal.
    """
    return Principal(tenant.pk, frozenset(Permission), user_id=user_id)


def signed_in(client: Client, name: str = "Acme") -> tuple[Tenant, Any]:
    """Sign a user in as the owner of a company that is the active tenant.

    Args:
        client: Test client to sign in.
        name: Name of the company.

    Returns:
        The tenant and the user.
    """
    user = make_user()
    tenant = join(user, name, Membership.Role.OWNER)
    tenant.legal_name = "Acme Inc."
    tenant.address_line1 = "1 Main St"
    tenant.city = "Austin"
    tenant.state = "TX"
    tenant.postal_code = "78701"
    tenant.save()
    client.force_login(user)
    client.post(f"/tenants/{tenant.pk}/select/")
    return tenant, user


def test_the_dashboard_is_the_site_root() -> None:
    """The web namespace owns the root of the site."""
    assert reverse("web:dashboard") == PAGE


def test_anonymous_visitors_are_sent_to_the_login(client: Client) -> None:
    """The dashboard needs a signed-in user.

    Args:
        client: Django test client fixture.
    """
    response = client.get(PAGE)
    assert response.status_code == 302
    assert response.headers["Location"] == "/accounts/login/?next=/"


def test_a_user_without_an_active_tenant_is_sent_to_the_picker(client: Client) -> None:
    """The picker comes back to the dashboard once a company is chosen.

    Args:
        client: Django test client fixture.
    """
    user = make_user()
    join(user, "Acme")
    join(user, "Globex")
    client.force_login(user)
    response = client.get(PAGE)
    assert response.status_code == 302
    assert response.headers["Location"] == "/tenants/?next=/"


def test_the_layout_has_a_skip_link_landmarks_and_the_assets(client: Client) -> None:
    """The page is semantic, skippable, and loads the compiled CSS and HTMX.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    body = text(client.get(PAGE))
    assert '<html lang="en"' in body
    assert 'href="#main"' in body
    assert '<main id="main"' in body
    assert "<header" in body
    assert '<nav aria-label="Primary"' in body
    assert 'aria-current="page"' in body
    assert "/static/css/app.css" in body
    assert "/static/vendor/htmx.min.js" in body
    assert '<meta name="viewport" content="width=device-width, initial-scale=1"' in body


def test_htmx_requests_carry_the_csrf_token(client: Client) -> None:
    """The body sends the CSRF token header on every HTMX request.

    Args:
        client: Django test client fixture.
    """
    signed_in(client)
    response = client.get(PAGE)
    token = response.context["csrf_token"]
    assert f'hx-headers=\'{{"X-CSRFToken": "{token}"}}\'' in text(response)


def test_the_header_names_the_tenant_and_offers_switching_and_sign_out(client: Client) -> None:
    """The active company, a link to the picker and a POST sign out form are in the header.

    Args:
        client: Django test client fixture.
    """
    signed_in(client, "Acme Corp")
    body = text(client.get(PAGE))
    assert "Acme Corp" in body
    assert 'href="/tenants/?next=/"' in body
    assert 'action="/accounts/logout/"' in body
    assert "ann@example.com" in body


def test_messages_are_rendered_in_the_layout(client: Client) -> None:
    """The sign-in message of allauth shows in a status region of the dashboard.

    Args:
        client: Django test client fixture.
    """
    user = make_user()
    join(user, "Acme")
    response = client.post(
        "/accounts/login/", {"login": user.email, "password": PASSWORD}, follow=True
    )
    body = text(response)
    assert response.redirect_chain[-1][0] == PAGE
    assert 'role="status"' in body
    assert "Successfully signed in" in body


def test_the_dashboard_shows_open_and_overdue_invoices(client: Client) -> None:
    """The open and overdue cards add up what is still owed, formatted from cents.

    Args:
        client: Django test client fixture.
    """
    tenant, user = signed_in(client)
    principal = owner_principal(tenant, user.pk)
    with tenant_context(tenant.pk):
        customer = Customer.objects.create(name="Bolt")
        issued_invoice(principal, customer, 123456)
        due_invoice(principal, customer, 1000, 3)
    body = text(client.get(PAGE))
    assert "Open invoices" in body
    assert "1,244.56 USD" in body
    assert "Overdue invoices" in body
    assert "Nothing overdue" in body


def test_the_dashboard_shows_the_review_queue_and_the_last_run(client: Client) -> None:
    """The proposal count and the status of the last run are shown.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    body = text(client.get(PAGE))
    assert "No reconciliation run yet" in body
    with tenant_context(tenant.pk):
        ReconciliationRun.objects.create(
            config={}, status=ReconciliationRun.Status.COMPLETED, completed_at=timezone.now()
        )
    body = text(client.get(PAGE))
    assert "Waiting for review" in body
    assert "Completed" in body


def test_the_last_run_time_is_shown_in_the_tenant_timezone(client: Client) -> None:
    """A run at 00:13 UTC on November 26 reads 19:13 EST on November 25 in New York.

    Args:
        client: Django test client fixture.
    """
    tenant, _ = signed_in(client)
    tenant.timezone = "America/New_York"
    tenant.save()
    with tenant_context(tenant.pk):
        run = ReconciliationRun.objects.create(config={})
        ReconciliationRun.objects.filter(pk=run.pk).update(
            created_at=datetime(2026, 11, 26, 0, 13, tzinfo=UTC)
        )
    body = text(client.get(PAGE))
    assert "Nov 25, 2026 19:13 EST" in body


def test_a_viewer_can_open_the_dashboard(client: Client) -> None:
    """Reading needs only invoices:read, which every role holds.

    Args:
        client: Django test client fixture.
    """
    user = make_user()
    tenant = join(user, "Acme", Membership.Role.VIEWER)
    client.force_login(user)
    client.post(f"/tenants/{tenant.pk}/select/")
    assert client.get(PAGE).status_code == 200


def test_the_overdue_card_shows_what_is_past_due(
    client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An invoice past its due date shows in the overdue card in red text with its amount.

    Args:
        client: Django test client fixture.
        monkeypatch: Pytest monkeypatch fixture, used to move the clock ahead.
    """
    tenant, user = signed_in(client)
    with tenant_context(tenant.pk):
        due_invoice(owner_principal(tenant, user.pk), Customer.objects.create(name="B"), 2500, 3)
    later = timezone.now() + timedelta(days=5)
    monkeypatch.setattr("billing.services.timezone.now", lambda: later)
    body = text(client.get(PAGE))
    assert "25.00 USD" in body
    assert "1 invoice past due" in body
