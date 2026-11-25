"""The dashboard never shows a member the numbers or the name of a tenant that is not active."""

import pytest
from django.test import Client

from accounts.models import User
from billing.models import Customer
from reconciliation.models import ReconciliationRun
from tenancy.context import tenant_context
from tenancy.models import Membership, Tenant
from tenancy.permissions import Permission, Principal
from tenancy.tokens import issue_token
from tests.test_payments import issued_invoice

pytestmark = [pytest.mark.isolation, pytest.mark.django_db(transaction=True)]

PAGE = "/"
A_CENTS = 111100
B_CENTS = 777700


class World:
    """Ann owns tenant A, Bob owns tenant B, and each tenant has an invoice and a run.

    Attributes:
        client: Test client signed in as ann with A active.
        ann: Member of A only.
        a: Tenant of ann, with an invoice of 1,111.00.
        b: Tenant of bob, with an invoice of 7,777.00 and a run.
    """

    def __init__(self, client: Client) -> None:
        """Create both tenants with their rows and sign ann in on A.

        Args:
            client: Test client to sign in.
        """
        self.client = client
        self.ann = User.objects.create_user("ann", "ann@example.com", "pw")
        bob = User.objects.create_user("bob", "bob@example.com", "pw")
        self.a = Tenant.objects.create(name="Alpha Ltd")
        self.b = Tenant.objects.create(name="Secret Corp")
        for tenant, user, cents in ((self.a, self.ann, A_CENTS), (self.b, bob, B_CENTS)):
            tenant.legal_name = tenant.name
            tenant.address_line1 = "1 Main St"
            tenant.city = "Austin"
            tenant.state = "TX"
            tenant.postal_code = "78701"
            tenant.save()
            Membership.objects.create(user=user, tenant=tenant, role=Membership.Role.OWNER)
            with tenant_context(tenant.pk):
                principal = Principal(tenant.pk, frozenset(Permission), user_id=user.pk)
                issued_invoice(principal, Customer.objects.create(name="Client"), cents)
                if tenant is self.b:
                    ReconciliationRun.objects.create(config={}, status="failed")
        client.force_login(self.ann)
        client.post(f"/tenants/{self.a.pk}/select/")

    def page(self) -> str:
        """Fetch the dashboard.

        Returns:
            The response body, or an empty string for a redirect.
        """
        return self.client.get(PAGE).content.decode()


@pytest.fixture
def world(client: Client) -> World:
    """Create the two-tenant world.

    Args:
        client: Django test client fixture.

    Returns:
        The prepared world.
    """
    return World(client)


def test_a_member_sees_only_the_numbers_of_the_active_tenant(world: World) -> None:
    """Ann sees A's amount and name, and nothing of B, including its failed run.

    Args:
        world: Two-tenant world.
    """
    body = world.page()
    assert "1,111.00 USD" in body
    assert "Alpha Ltd" in body
    assert "7,777.00" not in body
    assert "Secret Corp" not in body
    assert "No reconciliation run yet" in body
    assert "Failed" not in body


def test_a_session_naming_a_foreign_tenant_gets_the_picker_and_no_numbers(world: World) -> None:
    """A tampered session tenant is dropped by the middleware and the dashboard refuses to render.

    Args:
        world: Two-tenant world.
    """
    session = world.client.session
    session["tenant_id"] = str(world.b.pk)
    session.save()
    response = world.client.get(PAGE)
    assert response.status_code == 302
    assert response.headers["Location"] == "/tenants/?next=/"
    assert "7,777.00" not in response.content.decode()
    assert "tenant_id" not in world.client.session


def test_a_superuser_gets_no_bypass_on_the_dashboard(world: World) -> None:
    """A superuser who is not a member of B sees nothing of B even with B in the session.

    Args:
        world: Two-tenant world.
    """
    staff = User.objects.create_superuser("root", "root@example.com", "pw")
    world.client.force_login(staff)
    session = world.client.session
    session["tenant_id"] = str(world.b.pk)
    session.save()
    response = world.client.get(PAGE)
    assert response.status_code == 302
    assert "7,777.00" not in response.content.decode()


def test_switching_to_a_foreign_tenant_is_refused_and_the_dashboard_stays_on_a(
    world: World,
) -> None:
    """The existing selection refusal keeps ann on A, so the dashboard still shows A.

    Args:
        world: Two-tenant world.
    """
    assert world.client.post(f"/tenants/{world.b.pk}/select/").status_code == 404
    body = world.page()
    assert "1,111.00 USD" in body
    assert "7,777.00" not in body


def test_an_api_token_does_not_open_the_dashboard(world: World) -> None:
    """A token of B sent to the page is not a session: anonymous visitors go to the login.

    Args:
        world: Two-tenant world.
    """
    with tenant_context(world.b.pk):
        owner = Principal(world.b.pk, frozenset(Permission))
        _, raw = issue_token(owner, "web", [Permission.INVOICES_READ])
    anonymous = Client()
    response = anonymous.get(PAGE, headers={"Authorization": f"Bearer {raw}"})
    assert response.status_code == 302
    assert response.headers["Location"].startswith("/accounts/login/")
    assert "7,777.00" not in response.content.decode()
