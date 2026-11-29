"""The dashboard never shows a member the numbers or the name of a tenant that is not active."""

import pytest
from django.test import Client

from accounts.models import User
from billing.models import Customer, Invoice, Product
from billing.tasks import render_invoice_pdf
from reconciliation.models import ReconciliationRun
from tenancy.context import tenant_context
from tenancy.models import Membership, Tenant, TenantModel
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


class Kind:
    """What the isolation cases need to know about one catalog page family.

    Attributes:
        path: URL prefix of the pages.
        model: Model of the rows.
        post: Valid form data that creates or replaces a row.
        extra: Field values besides the name that a row needs.
    """

    def __init__(
        self,
        path: str,
        model: type[TenantModel],
        post: dict[str, str],
        extra: dict[str, int] | None = None,
    ) -> None:
        """Describe a family of pages.

        Args:
            path: URL prefix of the pages.
            model: Model of the rows.
            post: Valid form data that creates or replaces a row.
            extra: Field values besides the name that a row needs.
        """
        self.path = path
        self.model = model
        self.post = post
        self.extra = extra or {}

    def make(self, tenant: Tenant, name: str) -> int:
        """Create a row in a tenant.

        Args:
            tenant: Tenant that owns the row.
            name: Name of the row.

        Returns:
            The primary key of the row.
        """
        with tenant_context(tenant.pk):
            return self.model.objects.create(name=name, **self.extra).pk  # type: ignore[no-any-return]

    def names(self, tenant: Tenant) -> list[str]:
        """List the names of the rows of a tenant, leaving out the seed customer of the world.

        Args:
            tenant: Tenant to read.

        Returns:
            The names, sorted.
        """
        with tenant_context(tenant.pk):
            rows = self.model.objects.exclude(name="Client")
            return sorted(rows.values_list("name", flat=True))


KINDS = {
    "customer": Kind("/customers/", Customer, {"name": "Renamed", "country": "US"}),
    "product": Kind(
        "/products/", Product, {"name": "Renamed", "price": "1.00"}, {"unit_price": 100}
    ),
}


@pytest.fixture(params=sorted(KINDS))
def kind(request: pytest.FixtureRequest) -> Kind:
    """Run a case once for each family of catalog pages.

    Args:
        request: Pytest request carrying the family key.

    Returns:
        The family.
    """
    return KINDS[request.param]


@pytest.fixture
def rows(world: World, kind: Kind) -> tuple[int, int]:
    """Create a row in A and one in B.

    Args:
        world: Two-tenant world.
        kind: Page family under test.

    Returns:
        The primary keys of A's row and B's row.
    """
    return kind.make(world.a, "Alpha Row"), kind.make(world.b, "Hidden Row")


def test_the_list_shows_only_the_active_tenants_rows(
    world: World, kind: Kind, rows: tuple[int, int]
) -> None:
    """Ann sees A's row on the list and nothing of B's.

    Args:
        world: Two-tenant world.
        kind: Page family under test.
        rows: Row of A and row of B.
    """
    body = world.client.get(kind.path).content.decode()
    assert "Alpha Row" in body
    assert "Hidden Row" not in body


def test_a_guessed_id_of_another_tenant_is_a_404_for_every_action(
    world: World, kind: Kind, rows: tuple[int, int]
) -> None:
    """Ann cannot open, edit or delete B's row by its id, and the row is left alone.

    Args:
        world: Two-tenant world.
        kind: Page family under test.
        rows: Row of A and row of B.
    """
    _, foreign = rows
    edit = f"{kind.path}{foreign}/edit/"
    assert world.client.get(edit).status_code == 404
    assert world.client.get(edit, headers={"HX-Request": "true"}).status_code == 404
    assert world.client.post(edit, kind.post).status_code == 404
    assert world.client.post(f"{kind.path}{foreign}/delete/").status_code == 404
    assert kind.names(world.b) == ["Hidden Row"]


def test_a_posted_tenant_field_does_not_move_a_row_to_another_tenant(
    world: World, kind: Kind
) -> None:
    """Creating while A is active stores the row in A, whatever tenant the form names.

    Args:
        world: Two-tenant world.
        kind: Page family under test.
    """
    data = {**kind.post, "tenant": str(world.b.pk), "tenant_id": str(world.b.pk)}
    assert world.client.post(f"{kind.path}new/", data).status_code == 302
    assert kind.names(world.a) == ["Renamed"]
    assert kind.names(world.b) == []


def test_a_tampered_session_tenant_reaches_no_catalog_page(
    world: World, kind: Kind, rows: tuple[int, int]
) -> None:
    """With B in the session, every page sends ann to the picker and shows nothing of B.

    Args:
        world: Two-tenant world.
        kind: Page family under test.
        rows: Row of A and row of B.
    """
    _, foreign = rows
    session = world.client.session
    session["tenant_id"] = str(world.b.pk)
    session.save()
    for method, url in (
        ("get", kind.path),
        ("get", f"{kind.path}new/"),
        ("get", f"{kind.path}{foreign}/edit/"),
        ("post", f"{kind.path}new/"),
        ("post", f"{kind.path}{foreign}/edit/"),
        ("post", f"{kind.path}{foreign}/delete/"),
    ):
        response = getattr(world.client, method)(url, kind.post)
        assert response.status_code == 302, url
        assert response.headers["Location"].startswith("/tenants/?next="), url
        assert "Hidden Row" not in response.content.decode()
    assert kind.names(world.b) == ["Hidden Row"]


def test_a_superuser_who_is_not_a_member_gets_no_bypass_on_the_catalog(
    world: World, kind: Kind, rows: tuple[int, int]
) -> None:
    """A superuser with B in the session still cannot read or change B's rows.

    Args:
        world: Two-tenant world.
        kind: Page family under test.
        rows: Row of A and row of B.
    """
    _, foreign = rows
    staff = User.objects.create_superuser("root", "root@example.com", "pw")
    world.client.force_login(staff)
    session = world.client.session
    session["tenant_id"] = str(world.b.pk)
    session.save()
    assert world.client.get(kind.path).status_code == 302
    assert world.client.post(f"{kind.path}{foreign}/delete/").status_code == 302
    assert kind.names(world.b) == ["Hidden Row"]


def test_a_member_of_both_tenants_only_writes_to_the_active_one(
    world: World, kind: Kind, rows: tuple[int, int]
) -> None:
    """A user in A and B who is active in A cannot reach B's row until switching to B.

    Args:
        world: Two-tenant world.
        kind: Page family under test.
        rows: Row of A and row of B.
    """
    _, foreign = rows
    Membership.objects.create(user=world.ann, tenant=world.b, role=Membership.Role.OWNER)
    assert world.client.post(f"{kind.path}{foreign}/delete/").status_code == 404
    world.client.post(f"/tenants/{world.b.pk}/select/")
    assert world.client.post(f"{kind.path}{foreign}/delete/").status_code == 302
    assert kind.names(world.b) == []
    assert kind.names(world.a) == ["Alpha Row"]


def test_a_viewer_of_the_active_tenant_cannot_write(world: World, kind: Kind) -> None:
    """A read-only member of A reads A's rows but every write is a 403.

    Args:
        world: Two-tenant world.
        kind: Page family under test.
    """
    row = kind.make(world.a, "Alpha Row")
    viewer = User.objects.create_user("vera", "vera@example.com", "pw")
    Membership.objects.create(user=viewer, tenant=world.a, role=Membership.Role.VIEWER)
    world.client.force_login(viewer)
    world.client.post(f"/tenants/{world.a.pk}/select/")
    assert world.client.get(kind.path).status_code == 200
    assert world.client.post(f"{kind.path}new/", kind.post).status_code == 403
    assert world.client.post(f"{kind.path}{row}/edit/", kind.post).status_code == 403
    assert world.client.post(f"{kind.path}{row}/delete/").status_code == 403
    assert kind.names(world.a) == ["Alpha Row"]


def test_an_api_token_does_not_open_the_catalog(world: World, kind: Kind) -> None:
    """A token of B sent to a catalog page is not a session.

    Args:
        world: Two-tenant world.
        kind: Page family under test.
    """
    with tenant_context(world.b.pk):
        owner = Principal(world.b.pk, frozenset(Permission))
        _, raw = issue_token(owner, "web", [Permission.INVOICES_WRITE])
    response = Client().post(
        f"{kind.path}new/", kind.post, headers={"Authorization": f"Bearer {raw}"}
    )
    assert response.status_code == 302
    assert response.headers["Location"].startswith("/accounts/login/")
    assert kind.names(world.b) == []


def foreign_customer(world: World) -> int:
    """Find the id of the customer of tenant B, who owns the invoice that must stay hidden.

    Args:
        world: Two-tenant world.

    Returns:
        The primary key of the customer.
    """
    with tenant_context(world.b.pk):
        return Customer.objects.get(name="Client").pk  # type: ignore[no-any-return]


def test_the_invoice_list_shows_only_the_active_tenants_invoices(world: World) -> None:
    """Ann sees A's invoice on the list, in the page and in the fragment, and nothing of B's.

    Args:
        world: Two-tenant world.
    """
    for headers in ({}, {"HX-Request": "true"}):
        body = world.client.get("/invoices/", headers=headers).content.decode()
        assert "1,111.00 USD" in body
        assert "7,777.00" not in body


def test_a_foreign_customer_filter_is_refused_and_lists_nothing(world: World) -> None:
    """Filtering by B's customer id is an invalid choice: 422, no rows, and no leak.

    Args:
        world: Two-tenant world.
    """
    response = world.client.get("/invoices/", {"customer": foreign_customer(world)})
    assert response.status_code == 422
    assert "7,777.00" not in response.content.decode()
    assert "1,111.00" not in response.content.decode()


def test_a_tampered_session_tenant_reaches_no_invoice_page(world: World) -> None:
    """With B in the session, the list sends ann to the picker and shows nothing of B.

    Args:
        world: Two-tenant world.
    """
    session = world.client.session
    session["tenant_id"] = str(world.b.pk)
    session.save()
    response = world.client.get("/invoices/")
    assert response.status_code == 302
    assert response.headers["Location"].startswith("/tenants/?next=")
    assert "7,777.00" not in response.content.decode()


def test_a_superuser_who_is_not_a_member_gets_no_bypass_on_the_invoice_list(world: World) -> None:
    """A superuser with B in the session still cannot read B's invoices.

    Args:
        world: Two-tenant world.
    """
    staff = User.objects.create_superuser("root", "root@example.com", "pw")
    world.client.force_login(staff)
    session = world.client.session
    session["tenant_id"] = str(world.b.pk)
    session.save()
    response = world.client.get("/invoices/")
    assert response.status_code == 302
    assert "7,777.00" not in response.content.decode()


def test_a_member_of_both_tenants_lists_only_the_active_one(world: World) -> None:
    """A user in A and B sees B's invoices only after switching to B, and then not A's.

    Args:
        world: Two-tenant world.
    """
    Membership.objects.create(user=world.ann, tenant=world.b, role=Membership.Role.OWNER)
    assert "7,777.00" not in world.client.get("/invoices/").content.decode()
    world.client.post(f"/tenants/{world.b.pk}/select/")
    body = world.client.get("/invoices/").content.decode()
    assert "7,777.00" in body
    assert "1,111.00" not in body


def test_a_viewer_lists_the_invoices_of_the_active_tenant_only(world: World) -> None:
    """A read-only member of A lists A's invoices and never B's.

    Args:
        world: Two-tenant world.
    """
    viewer = User.objects.create_user("vera", "vera@example.com", "pw")
    Membership.objects.create(user=viewer, tenant=world.a, role=Membership.Role.VIEWER)
    world.client.force_login(viewer)
    world.client.post(f"/tenants/{world.a.pk}/select/")
    body = world.client.get("/invoices/").content.decode()
    assert "1,111.00 USD" in body
    assert "7,777.00" not in body


def test_an_api_token_does_not_open_the_invoice_list(world: World) -> None:
    """A token of B sent to the list is not a session.

    Args:
        world: Two-tenant world.
    """
    with tenant_context(world.b.pk):
        owner = Principal(world.b.pk, frozenset(Permission))
        _, raw = issue_token(owner, "web", [Permission.INVOICES_READ])
    response = Client().get("/invoices/", headers={"Authorization": f"Bearer {raw}"})
    assert response.status_code == 302
    assert response.headers["Location"].startswith("/accounts/login/")
    assert "7,777.00" not in response.content.decode()


def invoice_pages(world: World) -> tuple[list[str], list[str]]:
    """Build the detail and PDF URLs of each tenant's invoice, rendering both PDFs.

    Args:
        world: Two-tenant world.

    Returns:
        The URLs of A's invoice and the URLs of B's invoice.
    """
    urls: list[list[str]] = []
    for tenant in (world.a, world.b):
        with tenant_context(tenant.pk):
            invoice = Invoice.objects.get()
            render_invoice_pdf(str(tenant.pk), str(invoice.pk))
        urls.append([f"/invoices/{invoice.pk}/", f"/invoices/{invoice.pk}/pdf/"])
    return urls[0], urls[1]


def test_a_guessed_invoice_id_of_another_tenant_is_a_404_on_both_pages(world: World) -> None:
    """Ann opens her own detail and PDF, but B's ids are 404 and leak nothing.

    Args:
        world: Two-tenant world.
    """
    own, foreign = invoice_pages(world)
    assert [world.client.get(url).status_code for url in own] == [200, 200]
    for url in foreign:
        response = world.client.get(url)
        assert response.status_code == 404, url
        assert "7,777.00" not in response.content.decode()
        assert b"%PDF" not in response.content


def test_a_tampered_session_tenant_reaches_no_invoice_detail_or_pdf(world: World) -> None:
    """With B in the session, both pages send ann to the picker and serve nothing of B.

    Args:
        world: Two-tenant world.
    """
    _, foreign = invoice_pages(world)
    session = world.client.session
    session["tenant_id"] = str(world.b.pk)
    session.save()
    for url in foreign:
        response = world.client.get(url)
        assert response.status_code == 302, url
        assert response.headers["Location"].startswith("/tenants/?next="), url


def test_a_superuser_who_is_not_a_member_gets_no_bypass_on_invoice_pages(world: World) -> None:
    """A superuser with B in the session cannot open or download B's invoice.

    Args:
        world: Two-tenant world.
    """
    _, foreign = invoice_pages(world)
    staff = User.objects.create_superuser("root", "root@example.com", "pw")
    world.client.force_login(staff)
    session = world.client.session
    session["tenant_id"] = str(world.b.pk)
    session.save()
    for url in foreign:
        response = world.client.get(url)
        assert response.status_code == 302, url
        assert b"%PDF" not in response.content


def test_a_member_of_both_tenants_opens_only_the_active_tenants_invoice(world: World) -> None:
    """A user in A and B reaches B's invoice and PDF only once B is active.

    Args:
        world: Two-tenant world.
    """
    _, foreign = invoice_pages(world)
    Membership.objects.create(user=world.ann, tenant=world.b, role=Membership.Role.OWNER)
    assert world.client.get(foreign[0]).status_code == 404
    assert world.client.get(foreign[1]).status_code == 404
    world.client.post(f"/tenants/{world.b.pk}/select/")
    assert world.client.get(foreign[0]).status_code == 200
    assert world.client.get(foreign[1]).status_code == 200


def test_a_viewer_cannot_reach_another_tenants_invoice_pages(world: World) -> None:
    """A read-only member of A opens A's invoice but gets 404 for B's.

    Args:
        world: Two-tenant world.
    """
    own, foreign = invoice_pages(world)
    viewer = User.objects.create_user("vera", "vera@example.com", "pw")
    Membership.objects.create(user=viewer, tenant=world.a, role=Membership.Role.VIEWER)
    world.client.force_login(viewer)
    world.client.post(f"/tenants/{world.a.pk}/select/")
    assert [world.client.get(url).status_code for url in own] == [200, 200]
    assert [world.client.get(url).status_code for url in foreign] == [404, 404]


def test_an_api_token_does_not_open_the_invoice_pages(world: World) -> None:
    """A token of B sent to the detail or the PDF is not a session.

    Args:
        world: Two-tenant world.
    """
    _, foreign = invoice_pages(world)
    with tenant_context(world.b.pk):
        owner = Principal(world.b.pk, frozenset(Permission))
        _, raw = issue_token(owner, "web", [Permission.INVOICES_READ])
    for url in foreign:
        response = Client().get(url, headers={"Authorization": f"Bearer {raw}"})
        assert response.status_code == 302, url
        assert response.headers["Location"].startswith("/accounts/login/"), url
        assert b"%PDF" not in response.content
