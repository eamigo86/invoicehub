"""The dashboard never shows a member the numbers or the name of a tenant that is not active."""

import json
from datetime import timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.utils import timezone

from accounts.models import User
from assistant.llm import OpenRouterClient
from assistant.models import LLMCall
from billing.models import (
    AuditEvent,
    Customer,
    Invoice,
    InvoiceEmail,
    InvoiceSeries,
    Payment,
    Product,
    Reminder,
    TaxRate,
)
from billing.services import DraftLine, save_draft, send_invoice
from billing.tasks import render_invoice_pdf
from reconciliation.models import (
    BankAccount,
    BankStatementImport,
    MatchProposal,
    ReconciliationRun,
)
from reconciliation.services import accept_proposal
from tenancy.context import tenant_context
from tenancy.models import ApiToken, Membership, Tenant, TenantModel
from tenancy.permissions import TOKEN_SCOPES, Permission, Principal
from tenancy.tokens import issue_token
from tests.test_assistant_llm import FakeTransport, call, reply, tool_result, usage_reply
from tests.test_payments import issued_invoice
from tests.test_reconciliation_apply import due_invoice, propose
from tests.test_reconciliation_engine import make_tx
from tests.test_reconciliation_models import make_account
from tests.test_web_invoice_editor import line, payload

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


def test_an_htmx_poll_of_another_tenants_invoice_is_a_404(world: World) -> None:
    """The fragment of the detail page is tenant scoped like the page: B's poll leaks nothing.

    Args:
        world: Two-tenant world.
    """
    own, foreign = invoice_pages(world)
    assert world.client.get(own[0], headers={"HX-Request": "true"}).status_code == 200
    response = world.client.get(foreign[0], headers={"HX-Request": "true"})
    assert response.status_code == 404
    assert "7,777.00" not in response.content.decode()
    assert b"invoice-pdf" not in response.content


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


NEW = "/invoices/new/"
ADD = "/invoices/lines/add/"
HTMX = {"HX-Request": "true"}


class Drafts:
    """A draft, a product and a tax rate in each tenant, and the pages that touch a draft.

    Attributes:
        world: Two-tenant world the rows belong to.
        a_draft: Primary key of A's draft.
        b_draft: Primary key of B's draft, which holds a line named Hidden Line.
        a_customer: Primary key of A's customer.
        b_customer: Primary key of B's customer.
        a_product: Primary key of A's product.
        b_product: Primary key of B's product.
        a_rate: Primary key of A's tax rate.
        b_rate: Primary key of B's tax rate.
    """

    def __init__(self, world: World) -> None:
        """Create the rows in both tenants.

        Args:
            world: Two-tenant world.
        """
        self.world = world
        made: dict[str, dict[str, Any]] = {}
        for tenant, label in ((world.a, "A"), (world.b, "B")):
            with tenant_context(tenant.pk):
                principal = Principal(tenant.pk, frozenset(Permission))
                customer = Customer.objects.get(name="Client")
                product = Product.objects.create(name=f"Product {label}", unit_price=100)
                rate = TaxRate.objects.create(name=f"Rate {label}", rate_bp=500)
                text = "Hidden Line" if label == "B" else "Own Line"
                invoice = save_draft(
                    principal,
                    Invoice(customer=customer, currency="USD"),
                    [DraftLine(text, Decimal(1), 100)],
                )
                made[label] = {
                    "draft": invoice.pk,
                    "customer": customer.pk,
                    "product": product.pk,
                    "rate": rate.pk,
                }
        self.a_draft, self.b_draft = made["A"]["draft"], made["B"]["draft"]
        self.a_customer, self.b_customer = made["A"]["customer"], made["B"]["customer"]
        self.a_product, self.b_product = made["A"]["product"], made["B"]["product"]
        self.a_rate, self.b_rate = made["A"]["rate"], made["B"]["rate"]

    def edit(self, pk: object) -> str:
        """Build the edit URL of a draft.

        Args:
            pk: Primary key of the draft.

        Returns:
            The URL path.
        """
        return f"/invoices/{pk}/edit/"

    def post(self, **fields: Any) -> dict[str, object]:
        """Build valid posted data for A's customer with one line, adding other fields.

        Args:
            **fields: Fields of the line, such as product or tax_rates, and header overrides.

        Returns:
            The data to post.
        """
        row = {"description": "Posted", "quantity": "1", "price": "1.00"}
        row.update({k: v for k, v in fields.items() if k in ("product", "tax_rates")})
        header = {k: v for k, v in fields.items() if k not in ("product", "tax_rates")}
        return payload(self.a_customer, line(0, **row), **header)

    def snapshot(self, pk: object) -> tuple[int, list[str]]:
        """Describe a draft in B as the total and its line descriptions.

        Args:
            pk: Primary key of the draft.

        Returns:
            The total in cents and the line descriptions.
        """
        with tenant_context(self.world.b.pk):
            invoice = Invoice.objects.get(pk=pk)
            return invoice.total, [row.description for row in invoice.lines.all()]


@pytest.fixture
def drafts(world: World) -> Drafts:
    """Create the drafts, products and tax rates of both tenants.

    Args:
        world: Two-tenant world.

    Returns:
        The prepared rows.
    """
    return Drafts(world)


def a_invoice_count(world: World) -> int:
    """Count the invoices of A.

    Args:
        world: Two-tenant world.

    Returns:
        The number of invoices, which is two once the seed invoice and the draft exist.
    """
    with tenant_context(world.a.pk):
        return Invoice.objects.count()


def test_a_guessed_draft_id_of_another_tenant_is_a_404_for_the_editor(
    world: World, drafts: Drafts
) -> None:
    """Ann cannot open or save B's draft by its id, and it is left alone.

    Args:
        world: Two-tenant world.
        drafts: Drafts of both tenants.
    """
    url = drafts.edit(drafts.b_draft)
    before = drafts.snapshot(drafts.b_draft)
    assert world.client.get(drafts.edit(drafts.a_draft)).status_code == 200
    for headers in ({}, HTMX):
        response = world.client.get(url, headers=headers)
        assert response.status_code == 404
        assert "Hidden Line" not in response.content.decode()
        assert world.client.post(url, drafts.post(), headers=headers).status_code == 404
    assert drafts.snapshot(drafts.b_draft) == before


@pytest.mark.parametrize("target", ["new", "own"])
@pytest.mark.parametrize("what", ["customer", "product", "tax_rate"])
def test_a_draft_never_takes_a_foreign_customer_product_or_tax_rate(
    world: World, drafts: Drafts, target: str, what: str
) -> None:
    """Posting B's id for a customer, product or tax rate is an invalid choice: 422, nothing saved.

    Args:
        world: Two-tenant world.
        drafts: Drafts of both tenants.
        target: Whether the draft is new or already A's.
        what: Which kind of foreign row is attached.
    """
    foreign = {
        "customer": {"customer": drafts.b_customer},
        "product": {"product": drafts.b_product},
        "tax_rate": {"tax_rates": [drafts.b_rate]},
    }[what]
    data = drafts.post(**foreign)
    url = NEW if target == "new" else drafts.edit(drafts.a_draft)
    count = a_invoice_count(world)
    for headers in ({}, HTMX):
        response = world.client.post(url, data, headers=headers)
        assert response.status_code == 422
        for name in ("Product B", "Rate B"):
            assert name not in response.content.decode()
    assert a_invoice_count(world) == count
    with tenant_context(world.a.pk):
        own = Invoice.objects.get(pk=drafts.a_draft)
        assert [row.description for row in own.lines.all()] == ["Own Line"]


def test_the_editor_offers_only_the_active_tenants_choices(world: World, drafts: Drafts) -> None:
    """The product and tax rate choices of the form and of a new row never name B's rows.

    Args:
        world: Two-tenant world.
        drafts: Drafts of both tenants.
    """
    pages = [
        world.client.get(NEW),
        world.client.get(drafts.edit(drafts.a_draft)),
        world.client.post(ADD, {"row": ["0"]}, headers=HTMX),
    ]
    for response in pages:
        body = response.content.decode()
        assert "Product A" in body and "Rate A" in body
        assert "Product B" not in body and "Rate B" not in body


def test_a_tampered_session_tenant_reaches_no_editor_page(world: World, drafts: Drafts) -> None:
    """With B in the session, every editor route sends ann to the picker.

    Args:
        world: Two-tenant world.
        drafts: Drafts of both tenants.
    """
    session = world.client.session
    session["tenant_id"] = str(world.b.pk)
    session.save()
    before = drafts.snapshot(drafts.b_draft)
    for method, url in (
        ("get", NEW),
        ("post", NEW),
        ("get", drafts.edit(drafts.b_draft)),
        ("post", drafts.edit(drafts.b_draft)),
        ("post", ADD),
    ):
        response = getattr(world.client, method)(url, drafts.post() if method == "post" else {})
        assert response.status_code == 302, url
        assert response.headers["Location"].startswith("/tenants/?next="), url
        assert "Hidden Line" not in response.content.decode()
    assert drafts.snapshot(drafts.b_draft) == before


def test_a_superuser_who_is_not_a_member_gets_no_bypass_in_the_editor(
    world: World, drafts: Drafts
) -> None:
    """A superuser with B in the session cannot open or change B's draft.

    Args:
        world: Two-tenant world.
        drafts: Drafts of both tenants.
    """
    staff = User.objects.create_superuser("root", "root@example.com", "pw")
    world.client.force_login(staff)
    session = world.client.session
    session["tenant_id"] = str(world.b.pk)
    session.save()
    before = drafts.snapshot(drafts.b_draft)
    assert world.client.get(drafts.edit(drafts.b_draft)).status_code == 302
    assert world.client.post(drafts.edit(drafts.b_draft), drafts.post()).status_code == 302
    assert world.client.post(NEW, drafts.post()).status_code == 302
    assert drafts.snapshot(drafts.b_draft) == before


def test_a_member_of_both_tenants_edits_only_the_active_tenants_draft(
    world: World, drafts: Drafts
) -> None:
    """A user in A and B reaches B's draft only once B is active.

    Args:
        world: Two-tenant world.
        drafts: Drafts of both tenants.
    """
    Membership.objects.create(user=world.ann, tenant=world.b, role=Membership.Role.OWNER)
    assert world.client.get(drafts.edit(drafts.b_draft)).status_code == 404
    world.client.post(f"/tenants/{world.b.pk}/select/")
    assert world.client.get(drafts.edit(drafts.b_draft)).status_code == 200
    assert world.client.get(drafts.edit(drafts.a_draft)).status_code == 404


def test_a_viewer_gets_403_on_every_editor_route(world: World, drafts: Drafts) -> None:
    """A read-only member of A cannot open the editor, save, or add a row, for any draft.

    Args:
        world: Two-tenant world.
        drafts: Drafts of both tenants.
    """
    viewer = User.objects.create_user("vera", "vera@example.com", "pw")
    Membership.objects.create(user=viewer, tenant=world.a, role=Membership.Role.VIEWER)
    world.client.force_login(viewer)
    world.client.post(f"/tenants/{world.a.pk}/select/")
    before = drafts.snapshot(drafts.b_draft)
    for draft in (drafts.a_draft, drafts.b_draft):
        assert world.client.get(drafts.edit(draft)).status_code == 403
        assert world.client.post(drafts.edit(draft), drafts.post()).status_code == 403
    assert world.client.get(NEW).status_code == 403
    assert world.client.post(NEW, drafts.post()).status_code == 403
    assert world.client.post(ADD, {"row": ["0"]}).status_code == 403
    assert drafts.snapshot(drafts.b_draft) == before


def test_an_api_token_does_not_open_the_editor(world: World, drafts: Drafts) -> None:
    """A token of B sent to the editor routes is not a session.

    Args:
        world: Two-tenant world.
        drafts: Drafts of both tenants.
    """
    with tenant_context(world.b.pk):
        owner = Principal(world.b.pk, frozenset(Permission))
        _, raw = issue_token(owner, "web", [Permission.INVOICES_WRITE])
    headers = {"Authorization": f"Bearer {raw}"}
    for method, url in (
        ("get", NEW),
        ("post", NEW),
        ("post", drafts.edit(drafts.b_draft)),
        ("post", ADD),
    ):
        response = getattr(Client(), method)(url, headers=headers)
        assert response.status_code == 302, url
        assert response.headers["Location"].startswith("/accounts/login/"), url


TOTALS = "/invoices/totals/"


def rate_post(drafts: Drafts, rate: int) -> dict[str, Any]:
    """Build valid posted data whose line carries a tax rate.

    Args:
        drafts: Drafts of both tenants.
        rate: Primary key of the tax rate to attach.

    Returns:
        The data to post.
    """
    return drafts.post(tax_rates=[rate])


def test_totals_never_use_a_tax_rate_of_another_tenant(world: World, drafts: Drafts) -> None:
    """Posting B's tax rate to the totals of A computes nothing and leaks no name or amount.

    Args:
        world: Two-tenant world.
        drafts: Drafts of both tenants.
    """
    response = world.client.post(TOTALS, rate_post(drafts, drafts.b_rate), headers=HTMX)
    body = response.content.decode()
    assert response.status_code == 200
    assert "Totals appear once every line is valid" in body
    assert "Rate B" not in body
    assert "0.05 USD" not in body
    own = world.client.post(TOTALS, rate_post(drafts, drafts.a_rate), headers=HTMX)
    assert "Rate A (5.00%)" in own.content.decode()


def test_totals_of_a_member_of_both_tenants_use_the_active_tenants_rates(
    world: World, drafts: Drafts
) -> None:
    """Once B is active, A's tax rate is the foreign one.

    Args:
        world: Two-tenant world.
        drafts: Drafts of both tenants.
    """
    Membership.objects.create(user=world.ann, tenant=world.b, role=Membership.Role.OWNER)
    world.client.post(f"/tenants/{world.b.pk}/select/")
    data = payload(drafts.b_customer, line(0, description="x", quantity="1", price="1"))
    data.update(line(0, tax_rates=[drafts.a_rate]))
    body = world.client.post(TOTALS, data, headers=HTMX).content.decode()
    assert "Totals appear once every line is valid" in body
    assert "Rate A" not in body


def test_a_tampered_session_superuser_and_token_reach_neither_totals_nor_delete(
    world: World, drafts: Drafts
) -> None:
    """Totals and delete refuse a tampered session, a superuser outside B and an API token.

    Args:
        world: Two-tenant world.
        drafts: Drafts of both tenants.
    """
    urls = [TOTALS, f"/invoices/{drafts.b_draft}/delete/"]
    before = drafts.snapshot(drafts.b_draft)
    session = world.client.session
    session["tenant_id"] = str(world.b.pk)
    session.save()
    for url in urls:
        response = world.client.post(url, drafts.post())
        assert response.status_code == 302, url
        assert response.headers["Location"].startswith("/tenants/?next="), url
    staff = User.objects.create_superuser("root", "root@example.com", "pw")
    world.client.force_login(staff)
    session = world.client.session
    session["tenant_id"] = str(world.b.pk)
    session.save()
    for url in urls:
        assert world.client.post(url, drafts.post()).status_code == 302, url
    with tenant_context(world.b.pk):
        owner = Principal(world.b.pk, frozenset(Permission))
        _, raw = issue_token(owner, "web", [Permission.INVOICES_WRITE])
    for url in urls:
        response = Client().post(url, headers={"Authorization": f"Bearer {raw}"})
        assert response.status_code == 302, url
        assert response.headers["Location"].startswith("/accounts/login/"), url
    assert drafts.snapshot(drafts.b_draft) == before


def test_a_guessed_draft_id_of_another_tenant_is_a_404_on_delete(
    world: World, drafts: Drafts
) -> None:
    """Ann cannot delete B's draft, with or without HTMX, and it stays.

    Args:
        world: Two-tenant world.
        drafts: Drafts of both tenants.
    """
    before = drafts.snapshot(drafts.b_draft)
    url = f"/invoices/{drafts.b_draft}/delete/"
    assert world.client.post(url).status_code == 404
    assert world.client.post(url, headers=HTMX).status_code == 404
    assert drafts.snapshot(drafts.b_draft) == before


def test_a_member_of_both_tenants_deletes_only_in_the_active_tenant(
    world: World, drafts: Drafts
) -> None:
    """A user in A and B deletes B's draft only after switching to B.

    Args:
        world: Two-tenant world.
        drafts: Drafts of both tenants.
    """
    Membership.objects.create(user=world.ann, tenant=world.b, role=Membership.Role.OWNER)
    url = f"/invoices/{drafts.b_draft}/delete/"
    assert world.client.post(url).status_code == 404
    world.client.post(f"/tenants/{world.b.pk}/select/")
    assert world.client.post(url).status_code == 302
    with tenant_context(world.b.pk):
        assert not Invoice.objects.filter(pk=drafts.b_draft).exists()
    with tenant_context(world.a.pk):
        assert Invoice.objects.filter(pk=drafts.a_draft).exists()


def test_a_viewer_gets_403_on_totals_and_delete(world: World, drafts: Drafts) -> None:
    """A read-only member of A cannot compute totals or delete any draft.

    Args:
        world: Two-tenant world.
        drafts: Drafts of both tenants.
    """
    viewer = User.objects.create_user("vera", "vera@example.com", "pw")
    Membership.objects.create(user=viewer, tenant=world.a, role=Membership.Role.VIEWER)
    world.client.force_login(viewer)
    world.client.post(f"/tenants/{world.a.pk}/select/")
    before = drafts.snapshot(drafts.b_draft)
    assert world.client.post(TOTALS, drafts.post()).status_code == 403
    for draft in (drafts.a_draft, drafts.b_draft):
        assert world.client.post(f"/invoices/{draft}/delete/").status_code == 403
    with tenant_context(world.a.pk):
        assert Invoice.objects.filter(pk=drafts.a_draft).exists()
    assert drafts.snapshot(drafts.b_draft) == before


class Actions:
    """The rows the invoice actions touch, and the requests that try to use them.

    Attributes:
        world: Two-tenant world.
        drafts: Draft of each tenant.
        issued: Primary key of the issued invoice of each tenant, by label.
    """

    def __init__(self, world: World, drafts: Drafts) -> None:
        """Find the issued invoice of each tenant.

        Args:
            world: Two-tenant world.
            drafts: Drafts of both tenants.
        """
        self.world = world
        self.drafts = drafts
        self.issued: dict[str, Any] = {}
        for label, tenant in (("a", world.a), ("b", world.b)):
            with tenant_context(tenant.pk):
                self.issued[label] = Invoice.objects.get(status=Invoice.Status.ISSUED).pk

    def attacks(self, label: str) -> list[tuple[str, dict[str, str]]]:
        """Build one request per action against the rows of a tenant.

        Args:
            label: Tenant label, a or b.

        Returns:
            Pairs of a URL and the posted data.
        """
        draft = getattr(self.drafts, f"{label}_draft")
        return [
            (f"/invoices/{draft}/issue/", {}),
            (
                f"/invoices/{self.issued[label]}/send/",
                {"key": f"key-{label}", "recipients": "evil@x.test"},
            ),
            (f"/invoices/{self.issued[label]}/credit-note/", {}),
            (
                f"/invoices/{self.issued[label]}/payment/",
                {"amount": "10.00", "value_date": "2026-06-15", "reference": "evil"},
            ),
        ]

    def snapshot(self, label: str = "b") -> tuple[dict[Any, str], int, int]:
        """Describe what the actions change in a tenant.

        Args:
            label: Tenant label, a or b.

        Returns:
            The status of every invoice by key, the number of email requests and the number of
            payments.
        """
        tenant = self.world.a if label == "a" else self.world.b
        with tenant_context(tenant.pk):
            statuses = {row.pk: row.status for row in Invoice.objects.all()}
            return statuses, InvoiceEmail.objects.count(), Payment.objects.count()


@pytest.fixture
def actions(world: World, drafts: Drafts) -> Actions:
    """Prepare the rows of the action tests.

    Args:
        world: Two-tenant world.
        drafts: Drafts of both tenants.

    Returns:
        The prepared rows.
    """
    return Actions(world, drafts)


def test_a_guessed_id_of_another_tenant_is_a_404_for_every_invoice_action(
    world: World, actions: Actions
) -> None:
    """Ann cannot issue, send, credit or pay B's invoices, with or without HTMX.

    Args:
        world: Two-tenant world.
        actions: Rows of both tenants.
    """
    before = actions.snapshot()
    for url, data in actions.attacks("b"):
        assert world.client.post(url, data).status_code == 404, url
        assert world.client.post(url, data, headers=HTMX).status_code == 404, url
    assert actions.snapshot() == before


def test_a_tampered_session_tenant_reaches_no_action(world: World, actions: Actions) -> None:
    """With B in the session, every action sends ann to the picker and changes nothing.

    Args:
        world: Two-tenant world.
        actions: Rows of both tenants.
    """
    session = world.client.session
    session["tenant_id"] = str(world.b.pk)
    session.save()
    before = actions.snapshot()
    for url, data in actions.attacks("b"):
        response = world.client.post(url, data)
        assert response.status_code == 302, url
        assert response.headers["Location"].startswith("/tenants/?next="), url
    assert actions.snapshot() == before


def test_a_superuser_who_is_not_a_member_gets_no_bypass_on_the_actions(
    world: World, actions: Actions
) -> None:
    """A superuser with B in the session cannot change B's invoices.

    Args:
        world: Two-tenant world.
        actions: Rows of both tenants.
    """
    staff = User.objects.create_superuser("root", "root@example.com", "pw")
    world.client.force_login(staff)
    session = world.client.session
    session["tenant_id"] = str(world.b.pk)
    session.save()
    before = actions.snapshot()
    for url, data in actions.attacks("b"):
        assert world.client.post(url, data).status_code == 302, url
    assert actions.snapshot() == before


def test_a_member_of_both_tenants_acts_only_in_the_active_one(
    world: World, actions: Actions
) -> None:
    """A user in A and B reaches B's invoices only once B is active, and then not A's.

    Args:
        world: Two-tenant world.
        actions: Rows of both tenants.
    """
    Membership.objects.create(user=world.ann, tenant=world.b, role=Membership.Role.OWNER)
    before = actions.snapshot()
    for url, data in actions.attacks("b"):
        assert world.client.post(url, data).status_code == 404, url
    assert actions.snapshot() == before
    world.client.post(f"/tenants/{world.b.pk}/select/")
    for url, data in actions.attacks("b"):
        assert world.client.post(url, data).status_code == 302, url
    statuses, emails, paid = actions.snapshot()
    assert statuses[actions.drafts.b_draft] == Invoice.Status.ISSUED
    assert statuses[actions.issued["b"]] == Invoice.Status.PARTIALLY_PAID
    assert (emails, paid, len(statuses)) == (1, 1, 3)
    before_a = actions.snapshot("a")
    for url, data in actions.attacks("a"):
        assert world.client.post(url, data).status_code == 404, url
    assert actions.snapshot("a") == before_a


def test_a_viewer_gets_403_on_every_action(world: World, actions: Actions) -> None:
    """A read-only member of A cannot act on the invoices of A or B.

    Args:
        world: Two-tenant world.
        actions: Rows of both tenants.
    """
    viewer = User.objects.create_user("vera", "vera@example.com", "pw")
    Membership.objects.create(user=viewer, tenant=world.a, role=Membership.Role.VIEWER)
    world.client.force_login(viewer)
    world.client.post(f"/tenants/{world.a.pk}/select/")
    before = {label: actions.snapshot(label) for label in "ab"}
    for label in "ab":
        for url, data in actions.attacks(label):
            assert world.client.post(url, data).status_code == 403, url
            assert world.client.post(url, data, headers=HTMX).status_code == 403, url
    assert {label: actions.snapshot(label) for label in "ab"} == before


def test_an_api_token_does_not_open_the_actions(world: World, actions: Actions) -> None:
    """A token of B posted to the action routes is not a session.

    Args:
        world: Two-tenant world.
        actions: Rows of both tenants.
    """
    with tenant_context(world.b.pk):
        owner = Principal(world.b.pk, frozenset(Permission))
        _, raw = issue_token(owner, "web", [Permission.INVOICES_WRITE])
    before = actions.snapshot()
    for url, data in actions.attacks("b"):
        response = Client().post(url, data, headers={"Authorization": f"Bearer {raw}"})
        assert response.status_code == 302, url
        assert response.headers["Location"].startswith("/accounts/login/"), url
    assert actions.snapshot() == before


def test_the_sends_of_another_tenant_are_never_listed(world: World, actions: Actions) -> None:
    """B's send stays off A's pages and B's invoice page is a 404 for ann.

    Args:
        world: Two-tenant world.
        actions: Rows of both tenants.
    """
    with tenant_context(world.b.pk):
        owner = Principal(world.b.pk, frozenset(Permission))
        invoice = Invoice.objects.get(pk=actions.issued["b"])
        send_invoice(owner, invoice, "b-key", ["secret@b.test"])
    assert world.client.get(f"/invoices/{actions.issued['b']}/").status_code == 404
    page = world.client.get(f"/invoices/{actions.issued['a']}/").content.decode()
    assert "secret@b.test" not in page
    assert "Not sent yet" in page


BANK_FORM = {
    "name": "Hijack",
    "account_identifier": "0000",
    "currency": "USD",
    "date_column": "Date",
    "amount_column": "Amount",
    "description_column": "Memo",
    "date_format": "%m/%d/%Y",
}
STATEMENT = b"Date,Amount,Memo\n01/31/2026,1000.00,Rent\n"


class Bank:
    """The bank rows of each tenant and the requests that try to reach B's.

    Attributes:
        world: Two-tenant world.
        accounts: Primary key of the account of each tenant, by label.
        imports: Primary key of the import of each tenant, by label.
    """

    def __init__(self, world: World) -> None:
        """Create an account with a pending import in each tenant.

        Args:
            world: Two-tenant world.
        """
        self.world = world
        self.accounts: dict[str, Any] = {}
        self.imports: dict[str, Any] = {}
        for label, tenant, name in (("a", world.a, "Alpha Bank"), ("b", world.b, "Secret Bank")):
            with tenant_context(tenant.pk):
                account = BankAccount.objects.create(
                    name=name,
                    account_identifier="1234",
                    date_column="Date",
                    amount_column="Amount",
                    description_column="Memo",
                )
                self.accounts[label] = account.pk
                row = BankStatementImport.objects.create(
                    bank_account=account, file_sha256="a" * 64, mapping={}
                )
                self.imports[label] = row.pk

    def reads(self, label: str) -> list[str]:
        """List the pages that show the rows of a tenant.

        Args:
            label: Tenant label, a or b.

        Returns:
            URL paths to GET.
        """
        return [
            "/bank/",
            f"/bank/{self.accounts[label]}/edit/",
            f"/bank/imports/{self.imports[label]}/",
        ]

    def writes(self, label: str) -> list[tuple[str, dict[str, Any]]]:
        """Build one write request against each account of a tenant, plus the creation form.

        Args:
            label: Tenant label, a or b.

        Returns:
            Pairs of a URL and the posted data.
        """
        return [
            ("/bank/new/", BANK_FORM),
            (f"/bank/{self.accounts[label]}/edit/", {**BANK_FORM, "name": f"Renamed {label}"}),
            (
                f"/bank/{self.accounts[label]}/upload/",
                {"file": SimpleUploadedFile("evil.csv", STATEMENT, "text/csv")},
            ),
        ]

    def snapshot(self, label: str = "b") -> tuple[list[str], int]:
        """Describe what the bank pages change in a tenant.

        Args:
            label: Tenant label, a or b.

        Returns:
            The account names and the number of imports.
        """
        tenant = self.world.a if label == "a" else self.world.b
        with tenant_context(tenant.pk):
            names = sorted(BankAccount.objects.values_list("name", flat=True))
            return names, BankStatementImport.objects.count()


@pytest.fixture
def bank(world: World) -> Bank:
    """Prepare the bank rows of both tenants.

    Args:
        world: Two-tenant world.

    Returns:
        The prepared rows.
    """
    return Bank(world)


def test_the_bank_page_shows_only_the_active_tenants_rows(world: World, bank: Bank) -> None:
    """Ann sees A's account and import and nothing of B's, on the page and in the fragment.

    Args:
        world: Two-tenant world.
        bank: Rows of both tenants.
    """
    body = world.client.get("/bank/").content.decode()
    assert "Alpha Bank" in body
    assert "Secret Bank" not in body
    assert str(bank.imports["b"]) not in body
    fragment = world.client.get(f"/bank/imports/{bank.imports['a']}/", headers=HTMX)
    assert "Alpha Bank" in fragment.content.decode()


def test_a_guessed_id_of_another_tenant_is_a_404_on_every_bank_route(
    world: World, bank: Bank
) -> None:
    """Ann cannot open, edit, upload into or poll B's account or import by its id.

    Her own ids answer, so the 404s come from the tenant scoping and not from a missing route.

    Args:
        world: Two-tenant world.
        bank: Rows of both tenants.
    """
    for url in bank.reads("a")[1:]:
        assert world.client.get(url).status_code == 200, url
    before = bank.snapshot()
    for url in bank.reads("b")[1:]:
        assert world.client.get(url).status_code == 404, url
        assert world.client.get(url, headers=HTMX).status_code == 404, url
    for url, data in bank.writes("b")[1:]:
        assert world.client.post(url, data).status_code == 404, url
        assert world.client.post(url, data, headers=HTMX).status_code == 404, url
    assert bank.snapshot() == before


def test_a_posted_account_or_tenant_never_moves_an_upload_to_b(world: World, bank: Bank) -> None:
    """Posting B's account id or tenant to A's upload URL stores the import in A's account.

    Args:
        world: Two-tenant world.
        bank: Rows of both tenants.
    """
    before = bank.snapshot()
    file = SimpleUploadedFile("s.csv", STATEMENT, "text/csv")
    data = {
        "file": file,
        "bank_account": str(bank.accounts["b"]),
        "tenant": str(world.b.pk),
        "tenant_id": str(world.b.pk),
    }
    assert world.client.post(f"/bank/{bank.accounts['a']}/upload/", data).status_code == 302
    assert bank.snapshot() == before
    with tenant_context(world.a.pk):
        stored = BankStatementImport.objects.exclude(pk=bank.imports["a"]).get()
        assert (stored.bank_account_id, stored.tenant_id) == (bank.accounts["a"], world.a.pk)
    created = {**BANK_FORM, "tenant": str(world.b.pk), "tenant_id": str(world.b.pk)}
    assert world.client.post("/bank/new/", created).status_code == 302
    assert bank.snapshot() == before
    assert bank.snapshot("a")[0] == ["Alpha Bank", "Hijack"]


def test_a_tampered_session_tenant_reaches_no_bank_page(world: World, bank: Bank) -> None:
    """With B in the session, every bank route sends ann to the picker and changes nothing.

    Args:
        world: Two-tenant world.
        bank: Rows of both tenants.
    """
    session = world.client.session
    session["tenant_id"] = str(world.b.pk)
    session.save()
    before = bank.snapshot()
    for url in bank.reads("b"):
        response = world.client.get(url)
        assert response.status_code == 302, url
        assert response.headers["Location"].startswith("/tenants/?next="), url
        assert "Secret Bank" not in response.content.decode()
    for url, data in bank.writes("b"):
        response = world.client.post(url, data)
        assert response.status_code == 302, url
        assert response.headers["Location"].startswith("/tenants/?next="), url
    assert bank.snapshot() == before


def test_a_superuser_who_is_not_a_member_gets_no_bypass_on_the_bank_pages(
    world: World, bank: Bank
) -> None:
    """A superuser with B in the session can neither read nor change B's bank rows.

    Args:
        world: Two-tenant world.
        bank: Rows of both tenants.
    """
    staff = User.objects.create_superuser("root", "root@example.com", "pw")
    world.client.force_login(staff)
    session = world.client.session
    session["tenant_id"] = str(world.b.pk)
    session.save()
    before = bank.snapshot()
    for url in bank.reads("b"):
        assert world.client.get(url).status_code == 302, url
    for url, data in bank.writes("b"):
        assert world.client.post(url, data).status_code == 302, url
    assert bank.snapshot() == before


def test_a_member_of_both_tenants_reaches_only_the_active_ones_bank_rows(
    world: World, bank: Bank
) -> None:
    """A user in A and B reaches B's rows once B is active, and then not A's.

    Args:
        world: Two-tenant world.
        bank: Rows of both tenants.
    """
    Membership.objects.create(user=world.ann, tenant=world.b, role=Membership.Role.OWNER)
    before = bank.snapshot()
    for url in bank.reads("b")[1:]:
        assert world.client.get(url).status_code == 404, url
    for url, data in bank.writes("b")[1:]:
        assert world.client.post(url, data).status_code == 404, url
    assert bank.snapshot() == before
    world.client.post(f"/tenants/{world.b.pk}/select/")
    for url in bank.reads("b"):
        assert world.client.get(url).status_code == 200, url
    for url, data in bank.writes("b"):
        assert world.client.post(url, data).status_code == 302, url
    assert bank.snapshot() == (["Hijack", "Renamed b"], 2)
    before_a = bank.snapshot("a")
    for url in bank.reads("a")[1:]:
        assert world.client.get(url).status_code == 404, url
    for url, data in bank.writes("a")[1:]:
        assert world.client.post(url, data).status_code == 404, url
    assert bank.snapshot("a") == before_a


def test_a_viewer_reads_the_bank_page_and_gets_403_on_every_write(world: World, bank: Bank) -> None:
    """A read-only member of A reads A's rows, and no write works on A's or B's.

    Args:
        world: Two-tenant world.
        bank: Rows of both tenants.
    """
    viewer = User.objects.create_user("vera", "vera@example.com", "pw")
    Membership.objects.create(user=viewer, tenant=world.a, role=Membership.Role.VIEWER)
    world.client.force_login(viewer)
    world.client.post(f"/tenants/{world.a.pk}/select/")
    assert world.client.get("/bank/").status_code == 200
    assert world.client.get(f"/bank/imports/{bank.imports['a']}/").status_code == 200
    assert world.client.get(f"/bank/imports/{bank.imports['b']}/").status_code == 404
    before = {label: bank.snapshot(label) for label in "ab"}
    for label in "ab":
        assert world.client.get(bank.reads(label)[1]).status_code == 403
        for url, data in bank.writes(label):
            assert world.client.post(url, data).status_code == 403, url
            assert world.client.post(url, data, headers=HTMX).status_code == 403, url
    assert {label: bank.snapshot(label) for label in "ab"} == before


def test_an_api_token_does_not_open_the_bank_pages(world: World, bank: Bank) -> None:
    """A token of B sent to the bank routes is not a session.

    Args:
        world: Two-tenant world.
        bank: Rows of both tenants.
    """
    with tenant_context(world.b.pk):
        owner = Principal(world.b.pk, frozenset(Permission))
        _, raw = issue_token(
            owner, "web", [Permission.INVOICES_READ, Permission.RECONCILIATION_WRITE]
        )
    headers = {"Authorization": f"Bearer {raw}"}
    before = bank.snapshot()
    for url in bank.reads("b"):
        response = Client().get(url, headers=headers)
        assert response.status_code == 302, url
        assert response.headers["Location"].startswith("/accounts/login/"), url
    for url, data in bank.writes("b"):
        response = Client().post(url, data, headers=headers)
        assert response.status_code == 302, url
        assert response.headers["Location"].startswith("/accounts/login/"), url
    assert bank.snapshot() == before


START = "/bank/runs/start/"


class Runs:
    """The runs of each tenant and the requests that try to reach B's.

    Attributes:
        world: Two-tenant world.
        runs: Primary key of the completed run of each tenant, by label.
    """

    def __init__(self, world: World) -> None:
        """Create a completed run with a recognizable counter in each tenant.

        Args:
            world: Two-tenant world.
        """
        self.world = world
        self.runs: dict[str, Any] = {}
        for label, tenant, count in (("a", world.a, 7101), ("b", world.b, 4242)):
            with tenant_context(tenant.pk):
                row = ReconciliationRun.objects.create(
                    config={}, status="completed", auto_count=count
                )
                self.runs[label] = row.pk

    def reads(self, label: str) -> list[str]:
        """List the pages that show the runs of a tenant.

        Args:
            label: Tenant label, a or b.

        Returns:
            URL paths to GET.
        """
        return ["/bank/runs/", f"/bank/runs/{self.runs[label]}/"]

    def count(self, label: str = "b") -> int:
        """Count the runs of a tenant.

        Args:
            label: Tenant label, a or b.

        Returns:
            The number of runs.
        """
        tenant = self.world.a if label == "a" else self.world.b
        with tenant_context(tenant.pk):
            return ReconciliationRun.objects.count()


@pytest.fixture
def runs(world: World) -> Runs:
    """Prepare the runs of both tenants.

    Args:
        world: Two-tenant world.

    Returns:
        The prepared rows.
    """
    return Runs(world)


def test_the_runs_page_shows_only_the_active_tenants_runs(world: World, runs: Runs) -> None:
    """Ann sees A's run and nothing of B's, on the list and on the run page.

    Args:
        world: Two-tenant world.
        runs: Runs of both tenants.
    """
    body = world.client.get("/bank/runs/").content.decode()
    assert f"/bank/runs/{runs.runs['a']}/" in body
    assert str(runs.runs["b"]) not in body
    detail = world.client.get(f"/bank/runs/{runs.runs['a']}/").content.decode()
    assert "7101" in detail
    assert "4242" not in detail


def test_a_guessed_run_id_of_another_tenant_is_a_404(world: World, runs: Runs) -> None:
    """Ann cannot open or poll B's run by its id, while her own run answers.

    Args:
        world: Two-tenant world.
        runs: Runs of both tenants.
    """
    assert world.client.get(f"/bank/runs/{runs.runs['a']}/").status_code == 200
    url = f"/bank/runs/{runs.runs['b']}/"
    assert world.client.get(url).status_code == 404
    assert world.client.get(url, headers=HTMX).status_code == 404


def test_starting_a_run_never_touches_b(world: World, runs: Runs) -> None:
    """A run started by ann lands in A, whatever tenant the request names.

    Args:
        world: Two-tenant world.
        runs: Runs of both tenants.
    """
    before = runs.count()
    data = {"tenant": str(world.b.pk), "tenant_id": str(world.b.pk)}
    response = world.client.post(START, data)
    assert response.status_code == 302
    assert runs.count() == before
    assert runs.count("a") == 2
    with tenant_context(world.a.pk):
        started = ReconciliationRun.objects.get(status="pending")
    assert response.headers["Location"] == f"/bank/runs/{started.pk}/"


def test_a_tampered_session_tenant_reaches_no_run_page(world: World, runs: Runs) -> None:
    """With B in the session, every run route sends ann to the picker and starts nothing.

    Args:
        world: Two-tenant world.
        runs: Runs of both tenants.
    """
    session = world.client.session
    session["tenant_id"] = str(world.b.pk)
    session.save()
    before = runs.count()
    for url in runs.reads("b"):
        response = world.client.get(url)
        assert response.status_code == 302, url
        assert response.headers["Location"].startswith("/tenants/?next="), url
        assert "4242" not in response.content.decode()
    response = world.client.post(START)
    assert response.status_code == 302
    assert response.headers["Location"].startswith("/tenants/?next=")
    assert runs.count() == before


def test_a_superuser_who_is_not_a_member_gets_no_bypass_on_the_run_pages(
    world: World, runs: Runs
) -> None:
    """A superuser with B in the session can neither read B's runs nor start one.

    Args:
        world: Two-tenant world.
        runs: Runs of both tenants.
    """
    staff = User.objects.create_superuser("root", "root@example.com", "pw")
    world.client.force_login(staff)
    session = world.client.session
    session["tenant_id"] = str(world.b.pk)
    session.save()
    before = runs.count()
    for url in runs.reads("b"):
        assert world.client.get(url).status_code == 302, url
    assert world.client.post(START).status_code == 302
    assert runs.count() == before


def test_a_member_of_both_tenants_runs_only_in_the_active_one(world: World, runs: Runs) -> None:
    """A user in A and B reads and starts runs in B only once B is active, and then not A's.

    Args:
        world: Two-tenant world.
        runs: Runs of both tenants.
    """
    Membership.objects.create(user=world.ann, tenant=world.b, role=Membership.Role.OWNER)
    assert world.client.get(f"/bank/runs/{runs.runs['b']}/").status_code == 404
    world.client.post(f"/tenants/{world.b.pk}/select/")
    assert world.client.get(f"/bank/runs/{runs.runs['b']}/").status_code == 200
    assert world.client.get(f"/bank/runs/{runs.runs['a']}/").status_code == 404
    before_a = runs.count("a")
    assert world.client.post(START).status_code == 302
    assert runs.count("a") == before_a
    assert runs.count("b") == 3


def test_a_viewer_reads_the_runs_and_gets_403_on_starting_one(world: World, runs: Runs) -> None:
    """A read-only member of A reads A's runs, never B's, and cannot start a run anywhere.

    Args:
        world: Two-tenant world.
        runs: Runs of both tenants.
    """
    viewer = User.objects.create_user("vera", "vera@example.com", "pw")
    Membership.objects.create(user=viewer, tenant=world.a, role=Membership.Role.VIEWER)
    world.client.force_login(viewer)
    world.client.post(f"/tenants/{world.a.pk}/select/")
    assert world.client.get("/bank/runs/").status_code == 200
    assert world.client.get(f"/bank/runs/{runs.runs['a']}/").status_code == 200
    assert world.client.get(f"/bank/runs/{runs.runs['b']}/").status_code == 404
    before = {label: runs.count(label) for label in "ab"}
    assert world.client.post(START).status_code == 403
    assert world.client.post(START, headers=HTMX).status_code == 403
    assert {label: runs.count(label) for label in "ab"} == before


def test_an_api_token_does_not_open_the_run_pages(world: World, runs: Runs) -> None:
    """A token of B sent to the run routes is not a session.

    Args:
        world: Two-tenant world.
        runs: Runs of both tenants.
    """
    with tenant_context(world.b.pk):
        owner = Principal(world.b.pk, frozenset(Permission))
        scopes: list[str] = [Permission.INVOICES_READ, Permission.RECONCILIATION_WRITE]
        _, raw = issue_token(owner, "web", scopes)
    headers = {"Authorization": f"Bearer {raw}"}
    before = runs.count()
    for url in runs.reads("b"):
        response = Client().get(url, headers=headers)
        assert response.status_code == 302, url
        assert response.headers["Location"].startswith("/accounts/login/"), url
    response = Client().post(START, headers=headers)
    assert response.status_code == 302
    assert response.headers["Location"].startswith("/accounts/login/")
    assert runs.count() == before


REVIEW = "/bank/review/"


class Review:
    """The proposals of each tenant and the requests that try to reach B's.

    Attributes:
        world: Two-tenant world.
        proposals: Primary key of the first pending proposal of each tenant, by label.
    """

    def __init__(self, world: World) -> None:
        """Create a pending proposal with a recognizable payer in each tenant.

        Args:
            world: Two-tenant world.
        """
        self.world = world
        self.proposals: dict[str, Any] = {
            "a": self.new("a"),
            "b": self.new("b"),
        }
        self.spare: dict[str, Any] = {"a": self.invoice("a"), "b": self.invoice("b")}

    def invoice(self, label: str) -> Any:
        """Issue an open invoice that no proposal holds, in a tenant.

        Args:
            label: Tenant label, a or b.

        Returns:
            The primary key of the invoice.
        """
        tenant = self.world.a if label == "a" else self.world.b
        with tenant_context(tenant.pk):
            principal = Principal(tenant.pk, frozenset(Permission))
            return issued_invoice(principal, Customer.objects.create(name="Spare"), 5000).pk

    def applied(self, label: str) -> Any:
        """Create a proposal that was accepted, so it can be undone, in a tenant.

        Args:
            label: Tenant label, a or b.

        Returns:
            The primary key of the proposal.
        """
        pk = self.new(label)
        tenant = self.world.a if label == "a" else self.world.b
        with tenant_context(tenant.pk):
            accept_proposal(
                Principal(tenant.pk, frozenset(Permission)), MatchProposal.objects.get(pk=pk)
            )
        return pk

    def new(self, label: str) -> Any:
        """Create one more pending proposal, with its invoice and transaction, in a tenant.

        Args:
            label: Tenant label, a or b.

        Returns:
            The primary key of the proposal.
        """
        tenant = self.world.a if label == "a" else self.world.b
        with tenant_context(tenant.pk):
            principal = Principal(tenant.pk, frozenset(Permission))
            invoice = issued_invoice(principal, Customer.objects.create(name="Payer"), 5000)
            number = MatchProposal.objects.count()
            account = make_account(f"{label}{number}")
            payer = "Alpha Payer" if label == "a" else "Secret Payer"
            tx = make_tx(account, 5000, "Remittance", payer, format(number, "x"))
            return propose("1:1", [tx], [invoice], None, "suggested").pk

    def reads(self, label: str, pk: Any = None) -> list[str]:
        """List the pages that show a proposal of a tenant.

        Args:
            label: Tenant label, a or b.
            pk: Proposal to name, the first one of the tenant by default.

        Returns:
            URL paths to GET: the queue, the proposal and its reassign page.
        """
        key = pk or self.proposals[label]
        return [REVIEW, f"{REVIEW}{key}/", f"{REVIEW}{key}/reassign/"]

    def writes(self, label: str, pk: Any = None) -> list[tuple[str, dict[str, Any]]]:
        """List the actions on a proposal of a tenant.

        Args:
            label: Tenant label, a or b.
            pk: Proposal to name, the first one of the tenant by default.

        Returns:
            Pairs of URL path and posted data: accept, reject, undo and reassign to the spare
            invoice of the tenant.
        """
        key = pk or self.proposals[label]
        return [
            (f"{REVIEW}{key}/accept/", {}),
            (f"{REVIEW}{key}/reject/", {}),
            (f"{REVIEW}{key}/undo/", {}),
            (f"{REVIEW}{key}/reassign/", {"invoices": [str(self.spare[label])]}),
        ]

    def snapshot(self, label: str = "b") -> tuple[Any, ...]:
        """Capture what an action on a proposal could change in a tenant.

        Args:
            label: Tenant label, a or b.

        Returns:
            The states of the proposals, the payment count and the invoice statuses.
        """
        tenant = self.world.a if label == "a" else self.world.b
        with tenant_context(tenant.pk):
            return (
                sorted(MatchProposal.objects.values_list("pk", "state", "kind")),
                Payment.objects.count(),
                sorted(Invoice.objects.values_list("pk", "status")),
            )


@pytest.fixture
def review(world: World) -> Review:
    """Prepare the proposals of both tenants.

    Args:
        world: Two-tenant world.

    Returns:
        The prepared rows.
    """
    return Review(world)


def test_the_queue_shows_only_the_active_tenants_proposals(world: World, review: Review) -> None:
    """Ann sees A's pending proposal and nothing of B's, on the queue and the page.

    Args:
        world: Two-tenant world.
        review: Proposals of both tenants.
    """
    body = world.client.get(REVIEW).content.decode()
    assert "Alpha Payer" in body
    assert "Secret Payer" not in body
    assert str(review.proposals["b"]) not in body
    page = world.client.get(f"{REVIEW}{review.proposals['a']}/").content.decode()
    assert "Alpha Payer" in page
    assert "Secret" not in page


def test_a_guessed_proposal_id_of_another_tenant_is_a_404_on_every_route(
    world: World, review: Review
) -> None:
    """Ann cannot open, accept or reject B's proposal by its id; her own ids answer.

    Her own ids answer first, so the 404s come from the tenant scoping and not from a
    missing route.

    Args:
        world: Two-tenant world.
        review: Proposals of both tenants.
    """
    assert world.client.get(review.reads("a")[1]).status_code == 200
    for action, data in review.writes("a", review.new("a"))[:2]:
        assert world.client.post(action, data).status_code == 302, action
    for action, data in review.writes("a", review.new("a"))[:2]:
        assert world.client.post(action, data, headers=HTMX).status_code == 200, action
    before = review.snapshot()
    assert world.client.get(review.reads("b")[1]).status_code == 404
    for url, data in review.writes("b"):
        assert world.client.post(url, data).status_code == 404, url
        assert world.client.post(url, data, headers=HTMX).status_code == 404, url
    assert review.snapshot() == before


def test_a_posted_tenant_never_moves_a_decision_to_b(world: World, review: Review) -> None:
    """A decision by ann lands in A, whatever tenant or proposal the form names.

    Args:
        world: Two-tenant world.
        review: Proposals of both tenants.
    """
    before = review.snapshot()
    other = {"tenant": str(world.b.pk), "tenant_id": str(world.b.pk), "proposal": "x"}
    url = f"{REVIEW}{review.proposals['a']}/accept/"
    assert world.client.post(url, other).status_code == 302
    assert review.snapshot() == before
    assert review.snapshot("a")[0][0][1] == "applied"


def test_a_tampered_session_tenant_reaches_no_review_page(world: World, review: Review) -> None:
    """With B in the session, every review route sends ann to the picker and decides nothing.

    Args:
        world: Two-tenant world.
        review: Proposals of both tenants.
    """
    session = world.client.session
    session["tenant_id"] = str(world.b.pk)
    session.save()
    before = review.snapshot()
    for url in review.reads("b"):
        response = world.client.get(url)
        assert response.status_code == 302, url
        assert response.headers["Location"].startswith("/tenants/?next="), url
        assert "Secret Payer" not in response.content.decode()
    for url, data in review.writes("b"):
        response = world.client.post(url, data)
        assert response.status_code == 302, url
        assert response.headers["Location"].startswith("/tenants/?next="), url
    assert review.snapshot() == before


def test_a_superuser_who_is_not_a_member_gets_no_bypass_on_the_review_pages(
    world: World, review: Review
) -> None:
    """A superuser with B in the session can neither read B's proposals nor decide them.

    Args:
        world: Two-tenant world.
        review: Proposals of both tenants.
    """
    staff = User.objects.create_superuser("root", "root@example.com", "pw")
    world.client.force_login(staff)
    session = world.client.session
    session["tenant_id"] = str(world.b.pk)
    session.save()
    before = review.snapshot()
    for url in review.reads("b"):
        assert world.client.get(url).status_code == 302, url
    for url, data in review.writes("b"):
        assert world.client.post(url, data).status_code == 302, url
    assert review.snapshot() == before


def test_a_member_of_both_tenants_decides_only_in_the_active_one(
    world: World, review: Review
) -> None:
    """A user in A and B reaches B's proposals only once B is active, and then not A's.

    Args:
        world: Two-tenant world.
        review: Proposals of both tenants.
    """
    Membership.objects.create(user=world.ann, tenant=world.b, role=Membership.Role.OWNER)
    before_b = review.snapshot()
    assert world.client.get(review.reads("b")[1]).status_code == 404
    for url, data in review.writes("b"):
        assert world.client.post(url, data).status_code == 404, url
    assert review.snapshot() == before_b
    world.client.post(f"/tenants/{world.b.pk}/select/")
    before_a = review.snapshot("a")
    assert world.client.get(review.reads("b")[1]).status_code == 200
    assert world.client.get(review.reads("a")[1]).status_code == 404
    for url, data in review.writes("a"):
        assert world.client.post(url, data).status_code == 404, url
    assert review.snapshot("a") == before_a
    assert world.client.post(review.writes("b")[0][0]).status_code == 302
    assert review.snapshot("b") != before_b
    assert review.snapshot("a") == before_a


def test_a_viewer_reads_the_queue_and_gets_403_on_every_decision(
    world: World, review: Review
) -> None:
    """A read-only member of A reads A's proposals, never B's, and decides nothing anywhere.

    Args:
        world: Two-tenant world.
        review: Proposals of both tenants.
    """
    viewer = User.objects.create_user("vera", "vera@example.com", "pw")
    Membership.objects.create(user=viewer, tenant=world.a, role=Membership.Role.VIEWER)
    world.client.force_login(viewer)
    world.client.post(f"/tenants/{world.a.pk}/select/")
    assert world.client.get(REVIEW).status_code == 200
    assert world.client.get(review.reads("a")[1]).status_code == 200
    assert world.client.get(review.reads("b")[1]).status_code == 404
    before = {label: review.snapshot(label) for label in "ab"}
    for label in "ab":
        for url, data in review.writes(label):
            assert world.client.post(url, data).status_code == 403, url
            assert world.client.post(url, data, headers=HTMX).status_code == 403, url
    assert {label: review.snapshot(label) for label in "ab"} == before


def test_an_api_token_does_not_open_the_review_pages(world: World, review: Review) -> None:
    """A token of B sent to the review routes is not a session.

    Args:
        world: Two-tenant world.
        review: Proposals of both tenants.
    """
    with tenant_context(world.b.pk):
        owner = Principal(world.b.pk, frozenset(Permission))
        scopes: list[str] = [
            Permission.INVOICES_READ,
            Permission.INVOICES_WRITE,
            Permission.RECONCILIATION_WRITE,
        ]
        _, raw = issue_token(owner, "web", scopes)
    headers = {"Authorization": f"Bearer {raw}"}
    before = review.snapshot()
    for url in review.reads("b"):
        response = Client().get(url, headers=headers)
        assert response.status_code == 302, url
        assert response.headers["Location"].startswith("/accounts/login/"), url
    for url, data in review.writes("b"):
        response = Client().post(url, data, headers=headers)
        assert response.status_code == 302, url
        assert response.headers["Location"].startswith("/accounts/login/"), url
    assert review.snapshot() == before


def test_own_proposals_answer_on_reassign_and_undo_and_b_is_a_404(
    world: World, review: Review
) -> None:
    """Ann reassigns and undoes in A, and B's ids are a 404 on both routes.

    Her own ids answer first, so the 404s come from the tenant scoping and not from a
    missing route.

    Args:
        world: Two-tenant world.
        review: Proposals of both tenants.
    """
    own = review.proposals["a"]
    assert world.client.get(f"{REVIEW}{own}/reassign/").status_code == 200
    reassign = {"invoices": [str(review.spare["a"])]}
    assert world.client.post(f"{REVIEW}{own}/reassign/", reassign).status_code == 302
    assert world.client.post(f"{REVIEW}{own}/undo/").status_code == 302
    assert review.snapshot("a")[0][0][1] == "undone"
    applied = review.applied("a")
    assert world.client.post(f"{REVIEW}{applied}/undo/", headers=HTMX).status_code == 200
    b_applied = review.applied("b")
    before = review.snapshot()
    b_reassign = {"invoices": [str(review.spare["b"])]}
    urls = [
        (f"{REVIEW}{review.proposals['b']}/reassign/", b_reassign),
        (f"{REVIEW}{review.proposals['b']}/reassign/", reassign),
        (f"{REVIEW}{b_applied}/undo/", {}),
    ]
    assert world.client.get(f"{REVIEW}{review.proposals['b']}/reassign/").status_code == 404
    for url, data in urls:
        assert world.client.post(url, data).status_code == 404, url
        assert world.client.post(url, data, headers=HTMX).status_code == 404, url
    assert review.snapshot() == before


def test_reassign_never_takes_an_invoice_of_another_tenant(world: World, review: Review) -> None:
    """A posted invoice id of the other tenant is an invalid choice, in either direction.

    Args:
        world: Two-tenant world.
        review: Proposals of both tenants.
    """
    before_a, before_b = review.snapshot("a"), review.snapshot("b")
    url = f"{REVIEW}{review.proposals['a']}/reassign/"
    response = world.client.post(url, {"invoices": [str(review.spare["b"])]})
    assert response.status_code == 422
    assert "Select a valid choice" in response.content.decode()
    mixed = {"invoices": [str(review.spare["a"]), str(review.spare["b"])]}
    assert world.client.post(url, mixed).status_code == 422
    assert review.snapshot("a") == before_a and review.snapshot("b") == before_b
    Membership.objects.create(user=world.ann, tenant=world.b, role=Membership.Role.OWNER)
    world.client.post(f"/tenants/{world.b.pk}/select/")
    url_b = f"{REVIEW}{review.proposals['b']}/reassign/"
    response = world.client.post(url_b, {"invoices": [str(review.spare["a"])]})
    assert response.status_code == 422
    assert review.snapshot("a") == before_a and review.snapshot("b") == before_b
    own = world.client.post(url_b, {"invoices": [str(review.spare["b"])]})
    assert own.status_code == 302
    assert review.snapshot("b") != before_b and review.snapshot("a") == before_a


def test_the_reassign_page_offers_only_the_active_tenants_invoices(
    world: World, review: Review
) -> None:
    """Ann's form lists A's open invoice and nothing of B's.

    Args:
        world: Two-tenant world.
        review: Proposals of both tenants.
    """
    body = world.client.get(f"{REVIEW}{review.proposals['a']}/reassign/").content.decode()
    assert str(review.spare["a"]) in body
    assert str(review.spare["b"]) not in body
    assert "Secret" not in body


SETTINGS = "/settings/"
ISSUER_FORM = {
    "legal_name": "Hijack Corp",
    "city": "Dallas",
    "state": "TX",
    "postal_code": "75001",
    "country": "US",
    "default_currency": "USD",
    "timezone": "America/New_York",
}
RATE_FORM = {"name": "Hijack Rate", "rate": "1.50"}
SERIES_FORM = {"kind": "credit_note", "prefix": "HJ-"}


class Company:
    """The settings rows of each tenant and the requests that try to reach B's.

    Attributes:
        world: Two-tenant world.
        rates: Primary key of the tax rate of each tenant, by label.
        series: Primary key of the invoice series of each tenant, by label.
    """

    def __init__(self, world: World) -> None:
        """Create a tax rate in each tenant and find the series its seed invoice created.

        Args:
            world: Two-tenant world.
        """
        self.world = world
        self.rates: dict[str, Any] = {}
        self.series: dict[str, Any] = {}
        for label, tenant, name in (("a", world.a, "Alpha Rate"), ("b", world.b, "Secret Rate")):
            with tenant_context(tenant.pk):
                self.rates[label] = TaxRate.objects.create(name=name, rate_bp=825).pk
                row = InvoiceSeries.objects.get()
                row.prefix = "ALP-" if label == "a" else "SEC-"
                row.save()
                self.series[label] = row.pk

    def pages(self) -> list[str]:
        """List the pages that show the rows of the active tenant, without an id.

        Returns:
            URL paths to GET.
        """
        return [SETTINGS, f"{SETTINGS}tax-rates/", f"{SETTINGS}series/"]

    def reads(self, label: str) -> list[str]:
        """List the pages that open one row of a tenant by its id.

        Args:
            label: Tenant label, a or b.

        Returns:
            URL paths to GET.
        """
        return [
            f"{SETTINGS}tax-rates/{self.rates[label]}/edit/",
            f"{SETTINGS}series/{self.series[label]}/edit/",
        ]

    def writes(self, label: str) -> list[tuple[str, dict[str, Any]]]:
        """Build every write request against a tenant's rows, plus the creation forms.

        Args:
            label: Tenant label, a or b.

        Returns:
            Pairs of a URL and the posted data, with the id-free ones first.
        """
        rate, series = self.rates[label], self.series[label]
        return [
            (SETTINGS, ISSUER_FORM),
            (f"{SETTINGS}tax-rates/new/", RATE_FORM),
            (f"{SETTINGS}series/new/", SERIES_FORM),
            (f"{SETTINGS}tax-rates/{rate}/edit/", {**RATE_FORM, "name": f"Renamed {label}"}),
            (f"{SETTINGS}tax-rates/{rate}/delete/", {}),
            (f"{SETTINGS}series/{series}/edit/", {"kind": "invoice", "prefix": f"R{label}-"}),
            (f"{SETTINGS}series/{series}/delete/", {}),
        ]

    def snapshot(self, label: str = "b") -> tuple[Any, ...]:
        """Describe what the settings pages change in a tenant.

        Args:
            label: Tenant label, a or b.

        Returns:
            The issuer fields, the tax rates and the series.
        """
        tenant = self.world.a if label == "a" else self.world.b
        issuer = Tenant.objects.get(pk=tenant.pk)
        with tenant_context(tenant.pk):
            rates = sorted(TaxRate.objects.values_list("name", "rate_bp"))
            series = sorted(InvoiceSeries.objects.values_list("kind", "prefix", "next_number"))
        return (issuer.name, issuer.legal_name, issuer.city, issuer.default_currency), rates, series


@pytest.fixture
def company(world: World) -> Company:
    """Prepare the settings rows of both tenants.

    Args:
        world: Two-tenant world.

    Returns:
        The prepared rows.
    """
    return Company(world)


def test_the_settings_pages_show_only_the_active_tenants_data(
    world: World, company: Company
) -> None:
    """Ann sees A's details, rate and series on the pages and nothing of B's.

    Args:
        world: Two-tenant world.
        company: Settings of both tenants.
    """
    pages = [world.client.get(url).content.decode() for url in company.pages()]
    assert 'value="Alpha Ltd"' in pages[0]
    assert "Alpha Rate" in pages[1]
    assert "ALP-" in pages[2]
    for body in pages:
        assert "Secret" not in body
        assert "SEC-" not in body


def test_a_guessed_id_of_another_tenant_is_a_404_on_every_settings_route(
    world: World, company: Company
) -> None:
    """Ann cannot open, edit or delete B's rate or series by its id, and nothing of B changes.

    Her own ids answer first, so the 404s come from the tenant scoping and not from a
    missing route.

    Args:
        world: Two-tenant world.
        company: Settings of both tenants.
    """
    for url in company.reads("a"):
        assert world.client.get(url).status_code == 200, url
    own = dict(company.writes("a"))
    assert world.client.post(*list(own.items())[3]).status_code == 302
    assert world.client.post(*list(own.items())[5]).status_code == 302
    before = company.snapshot()
    for url in company.reads("b"):
        assert world.client.get(url).status_code == 404, url
    for url, data in company.writes("b")[3:]:
        assert world.client.post(url, data).status_code == 404, url
        assert world.client.get(url).status_code in (404, 405), url
    assert company.snapshot() == before


def test_a_posted_tenant_never_moves_a_setting_to_b(world: World, company: Company) -> None:
    """Posting B's id as the tenant, the id or the name changes A only.

    Args:
        world: Two-tenant world.
        company: Settings of both tenants.
    """
    before = company.snapshot()
    foreign = {"tenant": str(world.b.pk), "tenant_id": str(world.b.pk), "id": str(world.b.pk)}
    for url, data in company.writes("b")[:3]:
        extra = {"name": "Secret Corp"} if url == SETTINGS else {}
        response = world.client.post(url, {**data, **foreign, **extra})
        assert response.status_code == 302, url
    assert company.snapshot() == before
    after = company.snapshot("a")
    assert after[0] == ("Alpha Ltd", "Hijack Corp", "Dallas", "USD")
    assert after[1] == [("Alpha Rate", 825), ("Hijack Rate", 150)]
    assert ("credit_note", "HJ-", 1) in after[2]


def test_a_tampered_session_tenant_reaches_no_settings_page(world: World, company: Company) -> None:
    """With B in the session, every settings route sends ann to the picker and changes nothing.

    Args:
        world: Two-tenant world.
        company: Settings of both tenants.
    """
    session = world.client.session
    session["tenant_id"] = str(world.b.pk)
    session.save()
    before = company.snapshot()
    for url in [*company.pages(), *company.reads("b")]:
        response = world.client.get(url)
        assert response.status_code == 302, url
        assert response.headers["Location"].startswith("/tenants/?next="), url
        assert "Secret" not in response.content.decode()
    for url, data in company.writes("b"):
        response = world.client.post(url, data)
        assert response.status_code == 302, url
        assert response.headers["Location"].startswith("/tenants/?next="), url
    assert company.snapshot() == before


def test_a_superuser_who_is_not_a_member_gets_no_bypass_on_the_settings(
    world: World, company: Company
) -> None:
    """A superuser with B in the session can neither read nor change B's settings.

    Args:
        world: Two-tenant world.
        company: Settings of both tenants.
    """
    staff = User.objects.create_superuser("root", "root@example.com", "pw")
    world.client.force_login(staff)
    session = world.client.session
    session["tenant_id"] = str(world.b.pk)
    session.save()
    before = company.snapshot()
    for url in [*company.pages(), *company.reads("b")]:
        assert world.client.get(url).status_code == 302, url
    for url, data in company.writes("b"):
        assert world.client.post(url, data).status_code == 302, url
    assert company.snapshot() == before


def test_a_member_of_both_tenants_changes_only_the_active_ones_settings(
    world: World, company: Company
) -> None:
    """A user in A and B reaches B's rows once B is active, and then not A's.

    Args:
        world: Two-tenant world.
        company: Settings of both tenants.
    """
    Membership.objects.create(user=world.ann, tenant=world.b, role=Membership.Role.OWNER)
    before = company.snapshot()
    for url in company.reads("b"):
        assert world.client.get(url).status_code == 404, url
    for url, data in company.writes("b")[3:]:
        assert world.client.post(url, data).status_code == 404, url
    assert company.snapshot() == before
    world.client.post(f"/tenants/{world.b.pk}/select/")
    for url in company.reads("b"):
        assert world.client.get(url).status_code == 200, url
    for url, data in company.writes("b"):
        assert world.client.post(url, data).status_code in (302, 409), url
    assert company.snapshot() != before
    before_a = company.snapshot("a")
    for url in company.reads("a"):
        assert world.client.get(url).status_code == 404, url
    for url, data in company.writes("a")[3:]:
        assert world.client.post(url, data).status_code == 404, url
    assert company.snapshot("a") == before_a


@pytest.mark.parametrize("role", [Membership.Role.VIEWER, Membership.Role.ACCOUNTANT])
def test_a_role_without_settings_manage_reads_and_gets_403_on_every_write(
    world: World, company: Company, role: Membership.Role
) -> None:
    """A viewer or an accountant of A reads A's pages, and no write works on A's or B's rows.

    Args:
        world: Two-tenant world.
        company: Settings of both tenants.
        role: Role without settings:manage.
    """
    member = User.objects.create_user("vera", "vera@example.com", "pw")
    Membership.objects.create(user=member, tenant=world.a, role=role)
    world.client.force_login(member)
    world.client.post(f"/tenants/{world.a.pk}/select/")
    for url in company.pages():
        assert world.client.get(url).status_code == 200, url
    before = {label: company.snapshot(label) for label in "ab"}
    for label in "ab":
        for url in company.reads(label):
            assert world.client.get(url).status_code == 403, url
        for url, data in company.writes(label):
            assert world.client.post(url, data).status_code == 403, url
    assert {label: company.snapshot(label) for label in "ab"} == before


def test_an_api_token_does_not_open_the_settings_pages(world: World, company: Company) -> None:
    """A token of B sent to the settings routes is not a session.

    Args:
        world: Two-tenant world.
        company: Settings of both tenants.
    """
    with tenant_context(world.b.pk):
        owner = Principal(world.b.pk, frozenset(Permission))
        _, raw = issue_token(owner, "web", sorted(TOKEN_SCOPES))
    headers = {"Authorization": f"Bearer {raw}"}
    before = company.snapshot()
    for url in [*company.pages(), *company.reads("b")]:
        response = Client().get(url, headers=headers)
        assert response.status_code == 302, url
        assert response.headers["Location"].startswith("/accounts/login/"), url
    for url, data in company.writes("b"):
        response = Client().post(url, data, headers=headers)
        assert response.status_code == 302, url
        assert response.headers["Location"].startswith("/accounts/login/"), url
    assert company.snapshot() == before


TOKENS = "/settings/tokens/"
TOKEN_FORM = {"name": "Hijack", "scopes": ["invoices:read"]}


class Tokens:
    """The API tokens of each tenant and the requests that try to reach B's.

    Attributes:
        world: Two-tenant world.
        tokens: Primary key of the token of each tenant, by label.
    """

    def __init__(self, world: World) -> None:
        """Issue one token in each tenant.

        Args:
            world: Two-tenant world.
        """
        self.world = world
        self.tokens: dict[str, Any] = {}
        for label, tenant, name in (("a", world.a, "Alpha CI"), ("b", world.b, "Secret CI")):
            with tenant_context(tenant.pk):
                owner = Principal(tenant.pk, frozenset(Permission))
                self.tokens[label] = issue_token(owner, name, [Permission.INVOICES_READ])[0].pk

    def pages(self) -> list[str]:
        """List the pages that need no id.

        Returns:
            URL paths to GET.
        """
        return [TOKENS, f"{TOKENS}new/"]

    def writes(self, label: str) -> list[tuple[str, dict[str, Any]]]:
        """Build every write request against a tenant's tokens, plus the issue form.

        Args:
            label: Tenant label, a or b.

        Returns:
            Pairs of a URL and the posted data, with the id-free one first.
        """
        return [
            (f"{TOKENS}new/", TOKEN_FORM),
            (f"{TOKENS}{self.tokens[label]}/revoke/", {}),
        ]

    def snapshot(self, label: str = "b") -> list[tuple[str, bool, bool]]:
        """Describe the tokens of a tenant.

        Args:
            label: Tenant label, a or b.

        Returns:
            The name, revoked state and introspection flag of each token, sorted.
        """
        tenant = self.world.a if label == "a" else self.world.b
        rows = ApiToken.objects.filter(tenant=tenant)
        return sorted((t.name, t.revoked_at is not None, t.allow_introspection) for t in rows)


@pytest.fixture
def tokens(world: World) -> Tokens:
    """Prepare the tokens of both tenants.

    Args:
        world: Two-tenant world.

    Returns:
        The prepared tokens.
    """
    return Tokens(world)


def test_the_token_page_shows_only_the_active_tenants_tokens(world: World, tokens: Tokens) -> None:
    """Ann sees A's token and nothing of B's.

    Args:
        world: Two-tenant world.
        tokens: Tokens of both tenants.
    """
    body = world.client.get(TOKENS).content.decode()
    assert "Alpha CI" in body
    assert "Secret CI" not in body
    assert f"{TOKENS}{tokens.tokens['b']}/revoke/" not in body


def test_a_guessed_token_id_of_another_tenant_is_a_404_on_revoke(
    world: World, tokens: Tokens
) -> None:
    """Ann cannot revoke B's token by its id, and B's token stays active.

    Her own id answers first, so the 404 comes from the tenant scoping and not from a
    missing route.

    Args:
        world: Two-tenant world.
        tokens: Tokens of both tenants.
    """
    before = tokens.snapshot()
    own_url, _ = tokens.writes("a")[1]
    assert world.client.post(own_url).status_code == 302
    assert tokens.snapshot("a") == [("Alpha CI", True, False)]
    url, data = tokens.writes("b")[1]
    assert world.client.post(url, data).status_code == 404
    assert tokens.snapshot() == before


def test_a_posted_token_or_tenant_never_moves_an_action_to_b(world: World, tokens: Tokens) -> None:
    """Posting B's ids to A's routes revokes and issues in A only.

    Args:
        world: Two-tenant world.
        tokens: Tokens of both tenants.
    """
    before = tokens.snapshot()
    foreign = {
        "tenant": str(world.b.pk),
        "tenant_id": str(world.b.pk),
        "token_id": str(tokens.tokens["b"]),
        "id": str(tokens.tokens["b"]),
    }
    issue = world.client.post(f"{TOKENS}new/", {**TOKEN_FORM, **foreign})
    assert issue.status_code == 200
    revoke = world.client.post(f"{TOKENS}{tokens.tokens['a']}/revoke/", foreign)
    assert revoke.status_code == 302
    assert tokens.snapshot() == before
    assert tokens.snapshot("a") == [("Alpha CI", True, False), ("Hijack", False, False)]


def test_a_tampered_session_tenant_reaches_no_token_page(world: World, tokens: Tokens) -> None:
    """With B in the session, every token route sends ann to the picker and changes nothing.

    Args:
        world: Two-tenant world.
        tokens: Tokens of both tenants.
    """
    session = world.client.session
    session["tenant_id"] = str(world.b.pk)
    session.save()
    before = tokens.snapshot()
    for url in tokens.pages():
        response = world.client.get(url)
        assert response.status_code == 302, url
        assert response.headers["Location"].startswith("/tenants/?next="), url
        assert "Secret" not in response.content.decode()
    for url, data in tokens.writes("b"):
        response = world.client.post(url, data)
        assert response.status_code == 302, url
        assert response.headers["Location"].startswith("/tenants/?next="), url
    assert tokens.snapshot() == before


def test_a_superuser_who_is_not_a_member_gets_no_bypass_on_the_token_pages(
    world: World, tokens: Tokens
) -> None:
    """A superuser with B in the session can neither read nor change B's tokens.

    Args:
        world: Two-tenant world.
        tokens: Tokens of both tenants.
    """
    staff = User.objects.create_superuser("root", "root@example.com", "pw")
    world.client.force_login(staff)
    session = world.client.session
    session["tenant_id"] = str(world.b.pk)
    session.save()
    before = tokens.snapshot()
    for url in tokens.pages():
        assert world.client.get(url).status_code == 302, url
    for url, data in tokens.writes("b"):
        assert world.client.post(url, data).status_code == 302, url
    assert tokens.snapshot() == before


def test_a_member_of_both_tenants_manages_only_the_active_ones_tokens(
    world: World, tokens: Tokens
) -> None:
    """A user in A and B cannot revoke B's token while A is active, and can once B is.

    Args:
        world: Two-tenant world.
        tokens: Tokens of both tenants.
    """
    Membership.objects.create(user=world.ann, tenant=world.b, role=Membership.Role.OWNER)
    before = tokens.snapshot()
    url, data = tokens.writes("b")[1]
    assert world.client.post(url, data).status_code == 404
    assert tokens.snapshot() == before
    world.client.post(f"/tenants/{world.b.pk}/select/")
    assert "Secret CI" in world.client.get(TOKENS).content.decode()
    assert world.client.post(url, data).status_code == 302
    assert tokens.snapshot() == [("Secret CI", True, False)]
    before_a = tokens.snapshot("a")
    own_url, _ = tokens.writes("a")[1]
    assert world.client.post(own_url).status_code == 404
    assert tokens.snapshot("a") == before_a


@pytest.mark.parametrize("role", [Membership.Role.VIEWER, Membership.Role.ACCOUNTANT])
def test_a_role_without_tokens_manage_gets_403_on_every_token_route(
    world: World, tokens: Tokens, role: Membership.Role
) -> None:
    """A viewer or an accountant of A can neither list nor change A's or B's tokens.

    Args:
        world: Two-tenant world.
        tokens: Tokens of both tenants.
        role: Role without tokens:manage.
    """
    member = User.objects.create_user("vera", "vera@example.com", "pw")
    Membership.objects.create(user=member, tenant=world.a, role=role)
    world.client.force_login(member)
    world.client.post(f"/tenants/{world.a.pk}/select/")
    before = {label: tokens.snapshot(label) for label in "ab"}
    for url in tokens.pages():
        assert world.client.get(url).status_code == 403, url
    for label in "ab":
        for url, data in tokens.writes(label):
            assert world.client.post(url, data).status_code == 403, url
    assert {label: tokens.snapshot(label) for label in "ab"} == before


def test_an_api_token_does_not_open_the_token_pages(world: World, tokens: Tokens) -> None:
    """A token of B sent to the token routes is not a session.

    Args:
        world: Two-tenant world.
        tokens: Tokens of both tenants.
    """
    with tenant_context(world.b.pk):
        owner = Principal(world.b.pk, frozenset(Permission))
        _, raw = issue_token(owner, "web", sorted(TOKEN_SCOPES))
    headers = {"Authorization": f"Bearer {raw}"}
    before = tokens.snapshot()
    for url in tokens.pages():
        response = Client().get(url, headers=headers)
        assert response.status_code == 302, url
        assert response.headers["Location"].startswith("/accounts/login/"), url
    for url, data in tokens.writes("b"):
        response = Client().post(url, data, headers=headers)
        assert response.status_code == 302, url
        assert response.headers["Location"].startswith("/accounts/login/"), url
    assert tokens.snapshot() == before


AI_DRAFT = "/ai/draft/"
AI_CONFIRM = "/ai/draft/confirm/"


@pytest.fixture
def model(world: World, monkeypatch: pytest.MonkeyPatch, settings: Any) -> FakeTransport:
    """Put a fake model behind the AI draft page and give it a key.

    Args:
        world: Two-tenant world.
        monkeypatch: Pytest monkeypatch fixture.
        settings: Pytest-django settings fixture.

    Returns:
        The transport; it answers with a draft for the customer Secret Client.
    """
    settings.OPENROUTER_API_KEY = "test-key-not-real"
    draft = {
        "customer_name": "Secret Client",
        "lines": [{"description": "Work", "quantity": "1", "unit_price_minor": 1000}],
    }
    transport = FakeTransport(usage_reply(json.dumps(draft), cost="0.000123"))
    monkeypatch.setattr(
        "web.ai.OpenRouterClient", lambda principal: OpenRouterClient(principal, transport)
    )
    return transport


def test_the_ai_review_never_matches_a_customer_of_b(world: World, model: FakeTransport) -> None:
    """B has a customer named exactly as drafted, and A's review offers no match for it.

    Args:
        world: Two-tenant world.
        model: Transport behind the model client.
    """
    with tenant_context(world.b.pk):
        Customer.objects.create(name="Secret Client")
    response = world.client.post(AI_DRAFT, {"text": "Bill Secret Client"})
    assert response.status_code == 200
    assert "No customer matched" in response.content.decode()


def test_the_ai_call_is_recorded_for_a_only(world: World, model: FakeTransport) -> None:
    """The usage row of the draft belongs to the active tenant.

    Args:
        world: Two-tenant world.
        model: Transport behind the model client.
    """
    world.client.post(AI_DRAFT, {"text": "Bill Secret Client"})
    with tenant_context(world.a.pk):
        assert LLMCall.objects.count() == 1
    with tenant_context(world.b.pk):
        assert LLMCall.objects.count() == 0


def test_a_tampered_session_tenant_reaches_no_ai_page(world: World, model: FakeTransport) -> None:
    """With B in the session, the page sends ann to the picker and nothing is sent.

    Args:
        world: Two-tenant world.
        model: Transport behind the model client.
    """
    session = world.client.session
    session["tenant_id"] = str(world.b.pk)
    session.save()
    for response in (world.client.get(AI_DRAFT), world.client.post(AI_DRAFT, {"text": "Bill"})):
        assert response.status_code == 302
        assert response.headers["Location"].startswith("/tenants/?next=")
    assert model.calls == []
    with tenant_context(world.b.pk):
        assert LLMCall.objects.count() == 0


def test_an_api_token_does_not_open_the_ai_page(world: World, model: FakeTransport) -> None:
    """A token of B sent to the AI route is not a session.

    Args:
        world: Two-tenant world.
        model: Transport behind the model client.
    """
    with tenant_context(world.b.pk):
        owner = Principal(world.b.pk, frozenset(Permission))
        _, raw = issue_token(owner, "web", [Permission.INVOICES_WRITE])
    headers = {"Authorization": f"Bearer {raw}"}
    for response in (
        Client().get(AI_DRAFT, headers=headers),
        Client().post(AI_DRAFT, {"text": "Bill"}, headers=headers),
    ):
        assert response.status_code == 302
        assert response.headers["Location"].startswith("/accounts/login/")
    assert model.calls == []


def invoice_counts(world: World) -> tuple[int, int]:
    """Count the invoices of each tenant.

    Args:
        world: Two-tenant world.

    Returns:
        The counts of tenants A and B.
    """
    counts = []
    for tenant in (world.a, world.b):
        with tenant_context(tenant.pk):
            counts.append(Invoice.objects.count())
    return counts[0], counts[1]


def customer_of(tenant: Tenant) -> Customer:
    """Find the one customer the world created in a tenant.

    Args:
        tenant: Tenant to read.

    Returns:
        The customer.
    """
    with tenant_context(tenant.pk):
        customer: Customer = Customer.objects.get()
    return customer


def test_confirming_with_a_customer_of_b_creates_nothing(
    world: World, model: FakeTransport
) -> None:
    """The id of B's customer is not a choice in A, so the confirm answers 422.

    Args:
        world: Two-tenant world.
        model: Transport behind the model client.
    """
    world.client.post(AI_DRAFT, {"text": "Bill Secret Client"})
    before = invoice_counts(world)
    response = world.client.post(AI_CONFIRM, {"customer": customer_of(world.b).pk})
    assert response.status_code == 422
    assert invoice_counts(world) == before


def test_the_review_offers_only_the_customers_of_a(world: World, model: FakeTransport) -> None:
    """B's customer is not an option of the select, even though its name was drafted.

    Args:
        world: Two-tenant world.
        model: Transport behind the model client.
    """
    with tenant_context(world.b.pk):
        secret = Customer.objects.create(name="Secret Client")
    body = world.client.post(AI_DRAFT, {"text": "Bill Secret Client"}).content.decode()
    assert f'value="{customer_of(world.a).pk}"' in body
    assert f'value="{secret.pk}"' not in body


def test_a_draft_reviewed_in_a_cannot_be_confirmed_in_b(world: World, model: FakeTransport) -> None:
    """After switching to B, the pending draft of A is refused and B gets no invoice.

    Args:
        world: Two-tenant world.
        model: Transport behind the model client.
    """
    Membership.objects.create(user=world.ann, tenant=world.b, role=Membership.Role.OWNER)
    world.client.post(AI_DRAFT, {"text": "Bill Secret Client"})
    world.client.post(f"/tenants/{world.b.pk}/select/")
    before = invoice_counts(world)
    response = world.client.post(AI_CONFIRM, {"customer": customer_of(world.b).pk})
    assert response.status_code == 302
    assert response.headers["Location"] == AI_DRAFT
    assert invoice_counts(world) == before


def test_a_tampered_session_tenant_cannot_confirm_an_ai_draft(
    world: World, model: FakeTransport
) -> None:
    """With B in the session, the confirm sends ann to the picker and creates nothing.

    Args:
        world: Two-tenant world.
        model: Transport behind the model client.
    """
    world.client.post(AI_DRAFT, {"text": "Bill Secret Client"})
    session = world.client.session
    session["tenant_id"] = str(world.b.pk)
    session.save()
    before = invoice_counts(world)
    response = world.client.post(AI_CONFIRM, {"customer": customer_of(world.b).pk})
    assert response.status_code == 302
    assert response.headers["Location"].startswith("/tenants/?next=")
    assert invoice_counts(world) == before


def test_an_api_token_cannot_confirm_an_ai_draft(world: World, model: FakeTransport) -> None:
    """A token of B sent to the confirm route is not a session.

    Args:
        world: Two-tenant world.
        model: Transport behind the model client.
    """
    with tenant_context(world.b.pk):
        owner = Principal(world.b.pk, frozenset(Permission))
        _, raw = issue_token(owner, "web", [Permission.INVOICES_WRITE])
    before = invoice_counts(world)
    response = Client().post(
        AI_CONFIRM,
        {"customer": customer_of(world.b).pk},
        headers={"Authorization": f"Bearer {raw}"},
    )
    assert response.status_code == 302
    assert response.headers["Location"].startswith("/accounts/login/")
    assert invoice_counts(world) == before


def suggestion_catalogues(world: World) -> tuple[Product, TaxRate]:
    """Give each tenant a product and a tax rate with distinctive names.

    Args:
        world: Two-tenant world.

    Returns:
        The product and the tax rate of B.
    """
    rows = []
    for tenant, tag in ((world.a, "Alpha"), (world.b, "Zebra")):
        with tenant_context(tenant.pk):
            product = Product.objects.create(name=f"{tag} widget", unit_price=100)
            rate = TaxRate.objects.create(name=f"{tag} levy", rate_bp=700)
        rows.append((product, rate))
    return rows[1]


def test_a_line_suggestion_never_names_a_product_or_rate_of_b(
    world: World, asker: FakeTransport
) -> None:
    """The model answers with B's ids; the suggestion drops them and shows nothing of B.

    Args:
        world: Two-tenant world.
        asker: Transport behind the model client.
    """
    product_b, rate_b = suggestion_catalogues(world)
    ids = {"product_id": product_b.pk, "tax_rate_ids": [rate_b.pk]}
    asker.responses.append(usage_reply(json.dumps(ids)))
    response = world.client.post(
        "/invoices/lines/0/suggest/", {"line-0-description": "zebra widget"}, headers=HTMX
    )
    body = response.content.decode()
    assert response.status_code == 200
    assert "Zebra" not in body
    assert "apply_suggestion" not in body
    assert len(asker.calls) == 1
    sent = json.dumps(asker.calls[0][2]["messages"])
    assert "Alpha widget" in sent
    assert "Zebra" not in sent


def test_applying_a_suggestion_with_ids_of_b_selects_nothing_of_b(world: World) -> None:
    """An apply post naming B's product and rate leaves the row as typed and shows no B name.

    Args:
        world: Two-tenant world.
    """
    product_b, rate_b = suggestion_catalogues(world)
    data = payload(
        customer_of(world.a), line(0, description="zebra widget", quantity="1", price="5")
    )
    data["apply_suggestion"] = f"0:{product_b.pk}:{rate_b.pk}"
    before = invoice_counts(world)
    response = world.client.post("/invoices/new/", data, headers=HTMX)
    body = response.content.decode()
    assert response.status_code == 200
    assert "Zebra" not in body
    assert f'name="line-0-tax_rates" value="{rate_b.pk}"' not in body
    assert invoice_counts(world) == before


AI_ASK = "/ai/ask/"


@pytest.fixture
def asker(world: World, monkeypatch: pytest.MonkeyPatch, settings: Any) -> FakeTransport:
    """Put a fake model with no queued answers behind the question page and give it a key.

    Args:
        world: Two-tenant world.
        monkeypatch: Pytest monkeypatch fixture.
        settings: Pytest-django settings fixture.

    Returns:
        The transport; tests queue its answers.
    """
    settings.OPENROUTER_API_KEY = "test-key-not-real"
    transport = FakeTransport()
    monkeypatch.setattr(
        "web.ai.OpenRouterClient", lambda principal: OpenRouterClient(principal, transport)
    )
    return transport


def reference_of(tenant: Tenant, cents: int) -> Invoice:
    """Find the invoice the world issued in a tenant.

    Args:
        tenant: Tenant to read.
        cents: Total of the invoice.

    Returns:
        The invoice.
    """
    with tenant_context(tenant.pk):
        invoice: Invoice = Invoice.objects.get(total=cents)
    return invoice


def test_an_answer_links_only_the_invoices_of_a(world: World, asker: FakeTransport) -> None:
    """A cited reference that only B has stays plain text, and no link points at B's rows.

    Args:
        world: Two-tenant world.
        asker: Transport behind the model client.
    """
    with tenant_context(world.b.pk):
        owner = Principal(world.b.pk, frozenset(Permission))
        only_b = issued_invoice(owner, Customer.objects.get(), 5000)
    a_invoice = reference_of(world.a, A_CENTS)
    asker.responses.append(usage_reply(f"See [{a_invoice.reference}, {only_b.reference}]."))
    body = world.client.post(AI_ASK, {"question": "What did I bill?"}).content.decode()
    assert f'href="/invoices/{a_invoice.pk}/"' in body
    assert f">{only_b.reference}</a>" not in body
    assert only_b.reference in body
    assert str(only_b.pk) not in body
    assert str(reference_of(world.b, B_CENTS).pk) not in body


def test_the_tools_behind_an_answer_read_only_the_rows_of_a(
    world: World, asker: FakeTransport
) -> None:
    """The model's search runs for A: its result holds A's total and never B's.

    Args:
        world: Two-tenant world.
        asker: Transport behind the model client.
    """
    asker.responses += [
        reply(content=None, tool_calls=[call("search_invoices", "{}")]),
        reply(content="One invoice."),
    ]
    response = world.client.post(AI_ASK, {"question": "List my invoices"})
    assert response.status_code == 200
    result = tool_result(asker)["content"]
    assert str(A_CENTS) in result
    assert str(B_CENTS) not in result
    assert "Secret Corp" not in result


def test_the_ask_call_is_recorded_for_a_only(world: World, asker: FakeTransport) -> None:
    """The usage row of the answer belongs to the active tenant.

    Args:
        world: Two-tenant world.
        asker: Transport behind the model client.
    """
    asker.responses.append(usage_reply("Nothing."))
    world.client.post(AI_ASK, {"question": "Anything?"})
    with tenant_context(world.a.pk):
        assert LLMCall.objects.count() == 1
    with tenant_context(world.b.pk):
        assert LLMCall.objects.count() == 0


def test_a_tampered_session_tenant_reaches_no_ask_page(world: World, asker: FakeTransport) -> None:
    """With B in the session, the page sends ann to the picker and nothing is sent.

    Args:
        world: Two-tenant world.
        asker: Transport behind the model client.
    """
    session = world.client.session
    session["tenant_id"] = str(world.b.pk)
    session.save()
    for response in (world.client.get(AI_ASK), world.client.post(AI_ASK, {"question": "Hi"})):
        assert response.status_code == 302
        assert response.headers["Location"].startswith("/tenants/?next=")
    assert asker.calls == []


def test_an_api_token_does_not_open_the_ask_page(world: World, asker: FakeTransport) -> None:
    """A token of B sent to the question route is not a session.

    Args:
        world: Two-tenant world.
        asker: Transport behind the model client.
    """
    with tenant_context(world.b.pk):
        owner = Principal(world.b.pk, frozenset(Permission))
        _, raw = issue_token(owner, "web", [Permission.INVOICES_READ])
    headers = {"Authorization": f"Bearer {raw}"}
    for response in (
        Client().get(AI_ASK, headers=headers),
        Client().post(AI_ASK, {"question": "Hi"}, headers=headers),
    ):
        assert response.status_code == 302
        assert response.headers["Location"].startswith("/accounts/login/")
    assert asker.calls == []


REMINDER_FORM = {"subject": "Hi", "body": "Pay", "recipients": "x@a.test"}


@pytest.fixture
def overdue_b(world: World, monkeypatch: pytest.MonkeyPatch) -> tuple[Invoice, Reminder]:
    """Give B an overdue invoice with a draft reminder, and move the service clock ahead.

    Args:
        world: Two-tenant world.
        monkeypatch: Pytest monkeypatch fixture.

    Returns:
        The invoice and the draft reminder of B.
    """
    bob = User.objects.get(username="bob")
    with tenant_context(world.b.pk):
        owner = Principal(world.b.pk, frozenset(Permission), user_id=bob.pk)
        customer = Customer.objects.create(name="Secret Client", emails=["secret@b.test"])
        invoice = due_invoice(owner, customer, B_CENTS, 3)
        reminder = Reminder.objects.create(
            invoice=invoice, tone="firm", subject="Secret subject", body="Secret body"
        )
    ahead = timezone.now() + timedelta(days=10)
    monkeypatch.setattr("billing.services.timezone.now", lambda: ahead)
    return invoice, reminder


def reminder_state(world: World) -> tuple[int, int, int, int, int]:
    """Count what a reminder flow could create or change, so a test can compare before and after.

    Args:
        world: Two-tenant world.

    Returns:
        The reminders, the unsent reminders, the delivery requests and the audit events of B,
        and the model usage rows of both tenants.
    """
    calls = 0
    for tenant in (world.a, world.b):
        with tenant_context(tenant.pk):
            calls += LLMCall.objects.count()
    with tenant_context(world.b.pk):
        return (
            Reminder.objects.count(),
            Reminder.objects.filter(email=None).count(),
            InvoiceEmail.objects.count(),
            AuditEvent.objects.count(),
            calls,
        )


def test_a_member_of_a_cannot_draft_a_reminder_for_an_invoice_of_b(
    world: World, model: FakeTransport, overdue_b: tuple[Invoice, Reminder]
) -> None:
    """Even an overdue invoice of B is absent for ann: no page, no model call, no draft.

    Args:
        world: Two-tenant world.
        model: Transport behind the model client.
        overdue_b: Overdue invoice and reminder of B.
    """
    invoice, _ = overdue_b
    before = reminder_state(world)
    url = f"/ai/reminders/new/{invoice.pk}/"
    for response in (world.client.get(url), world.client.post(url)):
        assert response.status_code == 404
        assert "Secret" not in response.content.decode()
    assert model.calls == []
    assert reminder_state(world) == before


def test_a_member_of_a_cannot_open_or_send_a_reminder_of_b(
    world: World, enqueued_email: MagicMock, overdue_b: tuple[Invoice, Reminder]
) -> None:
    """The review page is absent, a post changes nothing, and nothing is sent or enqueued.

    Args:
        world: Two-tenant world.
        enqueued_email: Mock standing in for the email task delay.
        overdue_b: Overdue invoice and reminder of B.
    """
    _, reminder = overdue_b
    before = reminder_state(world)
    url = f"/ai/reminders/{reminder.pk}/"
    for response in (world.client.get(url), world.client.post(url, REMINDER_FORM)):
        assert response.status_code == 404
        assert "Secret" not in response.content.decode()
    assert reminder_state(world) == before
    with tenant_context(world.b.pk):
        stored = Reminder.objects.get(pk=reminder.pk)
    assert (stored.subject, stored.body, stored.email) == ("Secret subject", "Secret body", None)
    enqueued_email.assert_not_called()


def test_a_tampered_session_tenant_reaches_no_reminder_page(
    world: World, model: FakeTransport, overdue_b: tuple[Invoice, Reminder]
) -> None:
    """With B in the session, both pages send ann to the picker and nothing happens.

    Args:
        world: Two-tenant world.
        model: Transport behind the model client.
        overdue_b: Overdue invoice and reminder of B.
    """
    invoice, reminder = overdue_b
    session = world.client.session
    session["tenant_id"] = str(world.b.pk)
    session.save()
    before = reminder_state(world)
    for url in (f"/ai/reminders/new/{invoice.pk}/", f"/ai/reminders/{reminder.pk}/"):
        for response in (world.client.get(url), world.client.post(url, REMINDER_FORM)):
            assert response.status_code == 302
            assert response.headers["Location"].startswith("/tenants/?next=")
    assert model.calls == []
    assert reminder_state(world) == before


def test_an_api_token_does_not_open_the_reminder_pages(
    world: World, model: FakeTransport, overdue_b: tuple[Invoice, Reminder]
) -> None:
    """A token of B sent to the reminder routes is not a session.

    Args:
        world: Two-tenant world.
        model: Transport behind the model client.
        overdue_b: Overdue invoice and reminder of B.
    """
    invoice, reminder = overdue_b
    with tenant_context(world.b.pk):
        owner = Principal(world.b.pk, frozenset(Permission))
        _, raw = issue_token(owner, "web", [Permission.INVOICES_WRITE])
    headers = {"Authorization": f"Bearer {raw}"}
    before = reminder_state(world)
    for url in (f"/ai/reminders/new/{invoice.pk}/", f"/ai/reminders/{reminder.pk}/"):
        for response in (
            Client().get(url, headers=headers),
            Client().post(url, REMINDER_FORM, headers=headers),
        ):
            assert response.status_code == 302
            assert response.headers["Location"].startswith("/accounts/login/")
    assert model.calls == []
    assert reminder_state(world) == before


def test_a_member_of_a_cannot_explain_a_match_of_b(
    world: World, review: Review, asker: FakeTransport
) -> None:
    """B's ambiguous proposal is absent for ann: a 404, no model call, no audit event.

    Her own ambiguous proposal is explained first, so the 404 comes from the tenant scoping and
    not from a missing route or a missing key.

    Args:
        world: Two-tenant world.
        review: Proposals of both tenants.
        asker: Transport behind the model client.
    """
    for label, tenant in (("a", world.a), ("b", world.b)):
        with tenant_context(tenant.pk):
            MatchProposal.objects.filter(pk=review.proposals[label]).update(
                engine_status="ambiguous"
            )
    asker.responses.append(usage_reply(json.dumps({"text": "Check it."}), cost="0.000123"))
    own = world.client.post(f"{REVIEW}{review.proposals['a']}/explain/", headers=HTMX)
    assert own.status_code == 200
    assert len(asker.calls) == 1
    before = review.snapshot()
    url = f"{REVIEW}{review.proposals['b']}/explain/"
    for response in (world.client.post(url), world.client.post(url, headers=HTMX)):
        assert response.status_code == 404
        assert "Secret" not in response.content.decode()
    assert len(asker.calls) == 1
    assert review.snapshot() == before
    with tenant_context(world.b.pk):
        assert not AuditEvent.objects.filter(action="reconciliation.proposal_explained").exists()
